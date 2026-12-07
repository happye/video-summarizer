"""视频类型识别（AI 分类，不使用硬编码规则）。

两段式：
1. classify_video       —— 转录前，基于 yt-dlp 元数据（标题/简介/标签/分区/时长）
                           产出类型 + 术语表 + 预处理策略。术语表会注入 ASR 的
                           context 参数，直接提升转录准确率。
2. review_classification —— 转录后，用正文头尾复核（仅在置信度低时触发），
                           防止标题党导致误判。

类型是开放标签：不预置枚举，新增视频类型不需要改代码。
"""

import json

from llm.structured import generate_json

# 预处理策略枚举：决定摘要阶段是否需要特殊处理
PREPROCESSING = {
    "none": "无需特殊预处理",
    "dialogue_to_narration": "叙事类内容：把对白改写为第三人称叙述，再提炼情节",
    "code_and_command_extraction": "技术类内容：识别并保留命令、代码、参数、配置等实现细节",
}

CLASSIFY_PROMPT = """你是一名视频内容分类专家。请根据以下信息判断这个视频属于什么类型，
并给出该类型需要的专业术语表。

【视频信息】
标题：{title}
时长：{duration} 秒
UP主/频道：{uploader}
平台分区：{categories}
标签：{tags}
简介（截断）：
{description}
{subtitle_block}
【已有分析蓝图】
{profile_block}

【要求】
1. genre 用中文描述类型，要具体到能区分总结方式，例如"AI Agent 开发教程""动画剧情解说""健身动作教学"，
   不要用"其他""综合"这类笼统词。
2. slug 是该类型的稳定标识：英文小写 + 连字符，如 ai-agent-tutorial、anime-plot。
   同一类型必须给出相同的 slug。
3. glossary 列出该视频会出现、且语音识别容易识别错的专业术语（人名、框架名、缩写、专有名词），
   10-30 个。字幕文本只作为术语候选参考，字幕本身可能有错别字，需要你结合标题和简介归一化。
4. preprocessing 从以下枚举中选一个：{preprocessing_options}
5. matched_profile：如果【已有分析蓝图】里有语义上属于同一类型的蓝图，填它的 slug；否则填 null。
6. confidence 用 0-1 表示判断把握。

只输出一个 JSON 对象，字段如下：
{{
  "slug": "...",
  "genre": "...",
  "subgenre": "...",
  "confidence": 0.0,
  "reason": "一句话依据",
  "glossary": ["..."],
  "preprocessing": "none|dialogue_to_narration|code_and_command_extraction",
  "matched_profile": null
}}"""

REVIEW_PROMPT = """你是一名视频内容分类专家。之前仅根据标题和简介做了初步分类，现在有了转录正文，请复核。

【初步分类】
{current}

【转录正文开头】
{head}

【转录正文结尾】
{tail}

【要求】
1. 如果初步分类准确，保持 slug 和 genre 不变，confidence 上调。
2. 如果不准确，修正 slug / genre / subgenre / preprocessing，并补充正文里出现但之前遗漏的术语。
3. glossary 合并原有术语与新发现术语，去重。
4. matched_profile 保持原值，除非分类被修正。

只输出一个 JSON 对象，字段与初步分类相同：
{{
  "slug": "...",
  "genre": "...",
  "subgenre": "...",
  "confidence": 0.0,
  "reason": "一句话依据",
  "glossary": ["..."],
  "preprocessing": "none|dialogue_to_narration|code_and_command_extraction",
  "matched_profile": null
}}"""

REQUIRED_KEYS = ["slug", "genre", "confidence", "glossary", "preprocessing"]


def _format_profiles(profiles):
    if not profiles:
        return "（暂无）"
    lines = []
    for p in profiles:
        locked = " [已锁定]" if p.get("locked") else ""
        lines.append(f"- {p['slug']}：{p['genre']} —— {p.get('description', '')}{locked}")
    return "\n".join(lines)


def _normalize(result):
    """兜底校验 LLM 输出，防止非法值流入下游"""
    if result.get("preprocessing") not in PREPROCESSING:
        result["preprocessing"] = "none"
    glossary = result.get("glossary") or []
    if isinstance(glossary, str):
        glossary = [glossary]
    result["glossary"] = [str(t).strip() for t in glossary if str(t).strip()][:40]
    try:
        result["confidence"] = float(result.get("confidence", 0.5))
    except (TypeError, ValueError):
        result["confidence"] = 0.5
    result.setdefault("subgenre", "")
    result.setdefault("reason", "")
    result.setdefault("matched_profile", None)
    return result


def classify_video(metadata, llm_provider, subtitle_text=None, profiles=None):
    """转录前分类。metadata 为空时返回 None（无法分类）"""
    if not metadata or not metadata.get("title"):
        print("[CLASSIFY] 无元数据，跳过分类")
        return None

    subtitle_block = ""
    if subtitle_text:
        subtitle_block = f"\n【字幕文本（仅作术语参考，可能有错别字）】\n{subtitle_text}\n"

    prompt = CLASSIFY_PROMPT.format(
        title=metadata.get("title", ""),
        duration=metadata.get("duration") or "未知",
        uploader=metadata.get("uploader", ""),
        categories="、".join(metadata.get("categories") or []) or "未知",
        tags="、".join((metadata.get("tags") or [])[:30]) or "无",
        description=(metadata.get("description") or "（无）")[:1500],
        subtitle_block=subtitle_block,
        profile_block=_format_profiles(profiles or []),
        preprocessing_options=json.dumps(PREPROCESSING, ensure_ascii=False),
    )

    print("[CLASSIFY] 转录前分类中...")
    result = generate_json(prompt, llm_provider, REQUIRED_KEYS)
    result = _normalize(result)

    print(f"[CLASSIFY] 类型: {result['genre']} (slug={result['slug']}, "
          f"置信度={result['confidence']:.2f})")
    print(f"[CLASSIFY] 依据: {result['reason']}")
    print(f"[CLASSIFY] 术语表({len(result['glossary'])}): {', '.join(result['glossary'][:15])}")
    print(f"[CLASSIFY] 预处理: {result['preprocessing']} | 匹配已有蓝图: {result['matched_profile']}")
    return result


def classify_from_transcript(transcript_text, llm_provider, profiles=None):
    """本地视频没有元数据时，用转录正文开头做分类"""
    text = (transcript_text or "").strip()
    if len(text) < 200:
        print("[CLASSIFY] 正文过短，无法分类")
        return None

    print("[CLASSIFY] 无元数据，改用转录正文分类")
    metadata = {
        "title": "（本地视频，标题未知）",
        "description": text[:1500],
        "tags": [],
        "categories": [],
        "duration": None,
        "uploader": "",
    }
    return classify_video(metadata, llm_provider, None, profiles)


def review_classification(transcript_text, classification, llm_provider):
    """转录后复核，修正误判并补充术语"""
    if not classification:
        return None

    text = transcript_text or ""
    if len(text) < 200:
        print("[CLASSIFY] 正文过短，跳过复核")
        return classification

    prompt = REVIEW_PROMPT.format(
        current=json.dumps(classification, ensure_ascii=False, indent=2),
        head=text[:2000],
        tail=text[-1000:],
    )

    print("[CLASSIFY] 转录后复核中...")
    result = generate_json(prompt, llm_provider, REQUIRED_KEYS)
    result = _normalize(result)

    # 复核不应丢掉原有信息：术语取并集，匹配到的蓝图沿用原值
    merged = list(dict.fromkeys((classification.get("glossary") or []) + result["glossary"]))
    result["glossary"] = merged[:40]
    if not result.get("matched_profile"):
        result["matched_profile"] = classification.get("matched_profile")

    changed = result["slug"] != classification["slug"]
    print(f"[CLASSIFY] 复核结果: {result['genre']} (slug={result['slug']}, "
          f"置信度={result['confidence']:.2f}){' [已修正]' if changed else ' [维持原判]'}")
    return result


def build_asr_context(classification):
    """把术语表转成 ASR 的 context 提示"""
    if not classification:
        return ""
    glossary = classification.get("glossary") or []
    if not glossary:
        return ""
    return (
        "本视频主题：" + classification.get("genre", "") + "。"
        "以下专有名词在音频中可能出现，请按此写法输出，不要识别成同音字："
        + "、".join(glossary)
    )
