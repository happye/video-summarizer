from llm.adapter import LLMAdapter
from llm.kimi_client import KimiClient
from llm.deepseek_client import DeepSeekClient
import time
from datetime import datetime
import os
import json

def estimate_tokens(text):
    chinese_chars = sum(1 for char in text if '\u4e00' <= char <= '\u9fff')
    total_words = len(text.split())
    english_words = max(0, total_words - chinese_chars)
    return max(1, int(chinese_chars / 1.5 + english_words / 0.25))


def _role(blueprint):
    """人设：优先用蓝图的，否则用通用人设"""
    if blueprint and blueprint.get("persona"):
        return blueprint["persona"]
    return "你是一名资深的视频内容分析专家，擅长把复杂概念用大白话讲清楚"


def _genre(blueprint):
    if blueprint and blueprint.get("genre"):
        return blueprint["genre"]
    return "未分类"


def _focus_block(blueprint):
    """分析要点：优先用蓝图的维度，否则用通用要点"""
    if blueprint and blueprint.get("dimensions"):
        return "\n".join(f"{i + 1}. {d}" for i, d in enumerate(blueprint["dimensions"]))
    return (
        "1. 核心主题与关键论点\n"
        "2. 重要数据、事实与具体细节\n"
        "3. 论证逻辑与因果关系\n"
        "4. 结论、转折点与可执行要点"
    )


def _glossary_block(blueprint):
    glossary = (blueprint or {}).get("glossary") or []
    if not glossary:
        return ""
    return (
        "\n专有名词请严格按以下写法输出："
        + "、".join(glossary)
        + "\n"
    )


def outline_summary(chunks, llm_provider, detail_level, bullet_count, blueprint=None):
    overall_start = time.time()
    print(f"[PERF] Starting outline summary generation at {datetime.now().isoformat()}")
    print(f"[PERF] Total chunks to process: {len(chunks)}")

    if llm_provider == "kimi":
        client = KimiClient()
        max_context_tokens = 194000
    elif llm_provider == "deepseek":
        client = DeepSeekClient()
        max_context_tokens = 378000
    else:
        client = None
        adapter = LLMAdapter(llm_provider)
        max_context_tokens = 122000

    all_text = "\n".join(chunks)
    total_tokens = estimate_tokens(all_text)
    print(f"[PERF] Total transcript tokens: {total_tokens}")
    print(f"[PERF] Model max context: {max_context_tokens} tokens")

    if total_tokens <= max_context_tokens * 0.8:
        print(f"[PERF] Transcript fits in context window, processing in ONE request!")

        prompt = f"""{_role(blueprint)}

请为以下「{_genre(blueprint)}」视频的转录文本创建一个结构化的分析大纲。

大纲要求：
1. 遵循严格的层次结构，使用编号系统（如：I. 主章节, A. 子章节, 1. 小节）
2. 每个章节和子章节都要有明确的主题
3. 内容要全面覆盖视频的主要内容
4. 分析要由浅入深，从基础概念到深入分析
5. 不仅要列出信息，还要解释其意义和影响
6. 逻辑要清晰，各部分之间要有合理的关联
7. 语言要专业、准确、自然
{_glossary_block(blueprint)}
费曼学习法要求（必须遵守）：
- 遇到专业术语或复杂概念时，必须用大白话解释，就像教一个完全不懂的朋友一样
- 关键观点要引用视频原话，然后用自己的话解释原话的含义和重要性
- 对抽象概念要举具体的例子或打比方，让人一看就懂

分析要点：
{_focus_block(blueprint)}

不要添加外部知识，不要进行推测，所有内容都必须基于转录文本。

转录文本：
{all_text}

请生成一个高质量的分析大纲，语言自然流畅，直接改正错别字："""

        if client:
            summary = client.generate(prompt, reset_context=True)
        else:
            summary = adapter.generate(prompt)

        overall_duration = time.time() - overall_start
        print(f"\n[PERF] ========== Performance Summary ==========")
        print(f"[PERF] Total processing time: {overall_duration:.2f}s")
        print(f"[PERF] Number of chunks: {len(chunks)} (processed in 1 request)")
        if client:
            print(client.get_performance_summary())
        print(f"[PERF] ===========================================\n")

        return summary

    print(f"[PERF] Transcript too long for single request, using batch processing...")

    if client:
        client.generate(
            f"{_role(blueprint)} 我将为你提供「{_genre(blueprint)}」视频的转录文本分段，"
            "希望你生成一份全面、深入、有条理的分析报告。"
            "遇到专业术语必须通俗解释，关键观点必须引用原话并展开说明，"
            "抽象概念必须举例子或打比方。请直接改正转录文本中的错别字，不要标注。",
            reset_context=True,
        )

    batch_limit = int(max_context_tokens * 0.7)
    batches = []
    current_batch = []
    current_batch_tokens = 0

    for chunk in chunks:
        chunk_tokens = estimate_tokens(chunk)
        if current_batch_tokens + chunk_tokens > batch_limit and current_batch:
            batches.append("\n".join(current_batch))
            current_batch = [chunk]
            current_batch_tokens = chunk_tokens
        else:
            current_batch.append(chunk)
            current_batch_tokens += chunk_tokens

    if current_batch:
        batches.append("\n".join(current_batch))

    print(f"[PERF] Merged {len(chunks)} chunks into {len(batches)} batches")

    partial_summaries = []
    batch_times = []

    for i, batch in enumerate(batches):
        batch_start = time.time()
        print(f"[PERF] Processing batch {i+1}/{len(batches)}...")

        batch_prompt = f"""{_role(blueprint)}

请仔细分析以下「{_genre(blueprint)}」视频的转录文本片段，然后以自然、专业的语气生成一个简洁但全面的分析总结。

注意：
- 遇到专业术语必须用大白话解释
- 关键观点要引用原话并解释其含义
- 抽象概念要举例子或打比方
{_glossary_block(blueprint)}
分析要点：
{_focus_block(blueprint)}

转录文本片段：
{batch}

请提供一个结构清晰、信息准确的分析总结，语言自然流畅："""

        if client:
            partial_summary = client.generate(batch_prompt)
        else:
            partial_summary = adapter.generate(batch_prompt)

        partial_summaries.append(partial_summary)

        batch_duration = time.time() - batch_start
        batch_times.append(batch_duration)
        print(f"[PERF] Batch {i+1} completed in {batch_duration:.2f}s")

        if i < len(batches) - 1:
            avg_time = sum(batch_times) / len(batch_times)
            wait_time = min(max(avg_time * 0.1, 1), 5)
            print(f"[PERF] Average batch time: {avg_time:.2f}s, waiting {wait_time:.2f}s before next batch...")
            time.sleep(wait_time)

    combined_summaries = "\n".join(partial_summaries)

    try:
        from config import PARTIAL_SUMMARY_PATH
        partial_summary_dir = os.path.dirname(PARTIAL_SUMMARY_PATH)
        if not os.path.exists(partial_summary_dir):
            os.makedirs(partial_summary_dir, exist_ok=True)
        with open(PARTIAL_SUMMARY_PATH, "w", encoding="utf-8") as f:
            json.dump({"partial_summaries": partial_summaries, "combined": combined_summaries}, f, ensure_ascii=False, indent=2)
        print(f"[PERF] Partial summaries saved to {PARTIAL_SUMMARY_PATH}")
    except Exception as e:
        print(f"[PERF] Warning: Failed to save partial summaries: {e}")

    final_prompt = f"""{_role(blueprint)}

基于你已经处理过的所有局部摘要，为我创建一个结构化的分析大纲。

大纲要求：
1. 遵循严格的层次结构，使用编号系统（如：I. 主章节, A. 子章节, 1. 小节）
2. 每个章节和子章节都要有明确的主题
3. 内容要全面覆盖视频的主要内容
4. 分析要由浅入深，从基础概念到深入分析
5. 不仅要列出信息，还要解释其意义和影响
6. 逻辑要清晰，各部分之间要有合理的关联
7. 语言要专业、准确、自然

费曼学习法要求（必须遵守）：
- 遇到专业术语或复杂概念时，必须用大白话解释，就像教一个完全不懂的朋友一样
- 关键观点要引用视频原话，然后用自己的话解释原话的含义和重要性
- 对抽象概念要举具体的例子或打比方，让人一看就懂

分析层次：
- 基础层：主题、背景、基本概念（专业术语必须附通俗解释）
- 分析层：逻辑、策略、关键论据（关键观点必须引用原话并展开说明）
- 深度层：结论、趋势、可执行要点（抽象判断必须举例说明）

不要添加外部知识，不要进行推测，所有内容都必须基于转录文本。

请生成一个高质量的分析大纲，语言自然流畅，直接改正错别字："""

    try:
        if client:
            summary = client.generate(final_prompt)
        else:
            summary = adapter.generate(final_prompt)
    except Exception as e:
        print(f"\n[PERF] ERROR: Final summary generation failed: {e}")
        print("[PERF] Returning combined partial summaries as fallback...")
        summary = f"# 分析大纲（部分生成）\n\n> 注意：最终整合阶段出错，以下为各片段分析的汇总\n\n{combined_summaries}"

    overall_duration = time.time() - overall_start
    print(f"\n[PERF] ========== Performance Summary ==========")
    print(f"[PERF] Total processing time: {overall_duration:.2f}s")
    print(f"[PERF] Original chunks: {len(chunks)}, Batches: {len(batches)}")

    if batch_times:
        avg_batch_time = sum(batch_times) / len(batch_times)
        print(f"[PERF] Average batch processing time: {avg_batch_time:.2f}s")
        print(f"[PERF] Fastest batch: {min(batch_times):.2f}s")
        print(f"[PERF] Slowest batch: {max(batch_times):.2f}s")

    if client:
        print(client.get_performance_summary())

    print(f"[PERF] ===========================================\n")

    return summary