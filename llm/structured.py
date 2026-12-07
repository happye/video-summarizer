"""结构化 JSON 输出：统一的 client 构造 + JSON 提取 + 校验重试。

分类器、蓝图生成、章节路由都依赖"让 LLM 稳定吐 JSON"。
这里集中处理三件事：
1. 按 provider 构造 client（DeepSeek 做结构化任务时关闭思考模式，避免输出 token 被思考吃掉）
2. 从可能带 markdown 代码块/前后缀的文本里提取 JSON
3. 解析失败或缺字段时带错误反馈重试
"""

import json
import re

from llm.adapter import LLMAdapter
from llm.kimi_client import KimiClient
from llm.deepseek_client import DeepSeekClient

_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)\s*```", re.S)


def extract_json(text):
    """从模型输出中提取 JSON 对象，失败返回 None"""
    if not text:
        return None

    text = text.strip()

    fence = _FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()

    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except (ValueError, TypeError):
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except (ValueError, TypeError):
            pass

    return None


def get_client(provider, json_mode=False):
    """返回支持多轮会话的 client；ollama 无 client，返回 None（走 adapter）

    json_mode=True 时同时关闭 DeepSeek 的思考模式：思考会吃掉输出预算，
    导致 content 为空。普通生成任务保留 provider 默认行为。
    """
    if provider == "kimi":
        client = KimiClient()
    elif provider == "deepseek":
        client = DeepSeekClient()
        if json_mode:
            client.thinking_enabled = False
    elif provider == "ollama":
        return None
    else:
        raise ValueError(f"Unsupported LLM provider: {provider}")

    return client


def generate_json(prompt, provider, required_keys=None, max_attempts=3):
    """跨 provider 的 JSON 生成入口"""
    client = get_client(provider, json_mode=True)
    if client is not None:
        return client.generate_json(prompt, required_keys, max_attempts)

    adapter = LLMAdapter(provider)
    if "json" not in prompt.lower():
        prompt = prompt + "\n\n请只输出一个 JSON 对象。"

    last_error = None
    current = prompt
    for attempt in range(max_attempts):
        obj = extract_json(adapter.generate(current))
        if obj is None:
            last_error = "输出无法解析为 JSON 对象"
        else:
            missing = [k for k in (required_keys or []) if k not in obj]
            if not missing:
                return obj
            last_error = f"缺少字段: {missing}"

        print(f"[JSON] 第 {attempt + 1}/{max_attempts} 次失败: {last_error}")
        current = (
            prompt
            + f"\n\n上一次输出有问题：{last_error}。"
            + f"请严格只输出一个 JSON 对象，必须包含字段: {required_keys or []}"
        )

    raise ValueError(f"JSON 生成失败: {last_error}")
