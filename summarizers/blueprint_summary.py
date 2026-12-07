"""蓝图驱动的摘要生成。

两条路径：
1. 单次全量（转录能一次装进上下文时）—— 一次调用写完所有章节。
   短/中视频走这里：章节之间不会重复，且只需一次请求。
2. 分节检索式（转录超长时）—— 先把分块路由到章节，每节只读相关片段再生成。
   长视频走这里：避免"把全文塞进长上下文"带来的位置偏置和细节丢失。

两条路径都会做一次完整性自检，只对有具体问题的部分修订一轮。
"""

import json

from config import BLUEPRINT_SELF_CHECK
from llm.adapter import LLMAdapter
from llm.structured import get_client, generate_json
from pipeline.blueprint import assign_chunks_to_sections, section_token_budget

# detail_level(1-5) → 单节目标字数
DETAIL_TARGET_CHARS = {1: 300, 2: 600, 3: 1000, 4: 1500, 5: 2500}

PREPROCESSING_RULES = {
    "dialogue_to_narration": (
        "本视频是对白/剧情类内容：先把人物对白改写为第三人称叙述，再提炼情节与人物变化，"
        "不要逐句罗列台词。"
    ),
    "code_and_command_extraction": (
        "本视频是技术类内容：涉及命令、代码、参数、配置、接口名时必须原样保留，"
        "不要概括成模糊描述。"
    ),
}

COMMON_RULES = """- 关键观点必须引用视频原话，用「」标注，然后用自己的话解释其含义和重要性
- 遇到专业术语或复杂概念，用大白话解释，让外行也能看懂
- 保留具体数字、名称等细节，不要笼统化
- 直接改正转录文本中的错别字，不要标注
- 只基于下方转录文本，不要添加外部知识，不要推测
- 不要输出「[片段 n]」这类片段编号标记
- 各章节之间绝对不要重复：同一个案例、结论或论证只出现在最相关的那一节"""

ALL_SECTIONS_PROMPT = """{persona}

请为一段「{genre}」视频撰写完整的分析报告。

【章节结构（必须严格按此顺序输出，每节用 `## 标题` 开头）】
{sections_block}

【整体分析维度】
{dimensions}

【写作要求】
{writing_rules}
{common_rules}
- 每节篇幅约 {target_chars} 字
{preprocessing_rule}
【转录文本】
{text}

请直接输出报告正文，从第一个章节标题开始，不要写开场白或总结性引言："""

SECTION_PROMPT = """{persona}

你正在为一段「{genre}」视频撰写分析报告的其中一节。

【本节标题】{title}
【本节要回答】{focus}

【报告的其他章节（这些内容由别人负责，你不要重复）】
{other_sections}

【整体分析维度】
{dimensions}

【写作要求】
{writing_rules}
{common_rules}
- 本节篇幅约 {target_chars} 字，至少展开 {points} 个要点
{preprocessing_rule}
【相关转录片段】
{text}

请直接输出本节正文，不要重复标题，不要写开场白："""

SELF_CHECK_PROMPT = """你是一名严格的内容审校员。下面是一份视频分析报告，以及用于核对的原文。

{reference_block}【ASR 转录原文】
{transcript}

【报告】
{report}

【检查项】
1. 是否有章节明显遗漏了原文中的重要内容
2. 是否有与原文矛盾的臆造内容
3. 是否有章节过于空泛、缺少具体细节
4. 是否有多个章节重复讲述同一个案例或结论
5. 是否有表述被写反：重点核对含「不/没/未/并非」的否定词、因果方向（因为A所以B）、数字与百分比是否与原文一致

只输出一个 JSON 对象：
- issues：确实存在的问题。没有则为空数组。核对后确认无误的内容不要列出，
  不要把「与原文一致」当成问题。
- uncertain：报告中涉及否定词、数字、百分比、因果方向的关键表述里，你**无法确认**
  与原文一致的那些（原文本身可能就有识别错误）。逐条写出原表述。没有则为空数组。

{{"issues": [{{"section": 0, "problem": "具体问题描述"}}], "uncertain": ["需要人工核对的表述"]}}"""

REFERENCE_BLOCK = """【字幕文本（权威对照）】
字幕是人工或平台生成文本，比 ASR 转录可靠。**当字幕与 ASR 转录冲突时，以字幕为准**，
并把冲突之处列入 issues。
{reference}

"""

UNCERTAIN_SECTION = """## 待人工核对

以下表述涉及否定词、数字或因果方向，自动核对无法确认与原文一致，请对照原视频核实：

{items}"""

REVISION_PROMPT = """你是一名严格的内容编辑。下面是一份视频分析报告，以及审校发现的问题。
请在原报告基础上修正这些问题。

【原报告】
{report}

【需要修正的问题】
{problems}

【要求】
- 只修正上述问题，其余内容保持不变
- 保留全部章节，章节顺序和标题不变，不要删减任何章节
- 输出完整的修正版报告，从第一个章节标题开始"""


def estimate_tokens(text):
    chinese_chars = sum(1 for char in text if '\u4e00' <= char <= '\u9fff')
    total_words = len(text.split())
    english_words = max(0, total_words - chinese_chars)
    return max(1, int(chinese_chars / 1.5 + english_words / 0.25))


def _generate(client, adapter, prompt, retries=1):
    """生成正文；模型返回空 content 时重试（思考模式可能把内容全放进 reasoning）"""
    for attempt in range(retries + 1):
        if client is not None:
            text = client.generate(prompt, reset_context=True)
        else:
            text = adapter.generate(prompt)
        if text and text.strip():
            return text
        print(f"[SECTION] 第 {attempt + 1} 次返回空内容，重试...")
    return ""


def _collect(chunks, indexes, budget_tokens):
    """按编号拼接分块，超出预算时截断"""
    parts = []
    used = 0
    for idx in indexes:
        chunk = chunks[idx]
        tokens = estimate_tokens(chunk)
        if used + tokens > budget_tokens:
            remaining = budget_tokens - used
            if remaining > 500:
                parts.append(chunk[:int(len(chunk) * remaining / tokens)])
            break
        parts.append(f"[片段 {idx}] {chunk}")
        used += tokens
    return "\n".join(parts)


def _common_blocks(blueprint):
    rules = "\n".join(f"- {r}" for r in blueprint.get("writing_rules") or [])
    dimensions = "\n".join(f"- {d}" for d in blueprint.get("dimensions") or [])
    preprocessing = PREPROCESSING_RULES.get(blueprint.get("preprocessing", "none"), "")
    if preprocessing:
        preprocessing = f"- {preprocessing}\n"
    return rules or "- （无）", dimensions or "- （无）", preprocessing


def _all_sections_prompt(blueprint, text, detail_level):
    rules, dimensions, preprocessing = _common_blocks(blueprint)
    sections_block = "\n".join(
        f"{i + 1}. ## {s['title']} —— {s.get('focus', '')}"
        for i, s in enumerate(blueprint["sections"])
    )
    return ALL_SECTIONS_PROMPT.format(
        persona=blueprint.get("persona", "你是一名资深的内容分析专家。"),
        genre=blueprint.get("genre", ""),
        sections_block=sections_block,
        dimensions=dimensions,
        writing_rules=rules,
        common_rules=COMMON_RULES,
        target_chars=DETAIL_TARGET_CHARS.get(detail_level, 600),
        preprocessing_rule=preprocessing,
        text=text,
    )


def _section_prompt(blueprint, index, text, detail_level, points, problem=None):
    rules, dimensions, preprocessing = _common_blocks(blueprint)
    sections = blueprint["sections"]
    others = "\n".join(
        f"- {s['title']}：{s.get('focus', '')}"
        for i, s in enumerate(sections) if i != index
    ) or "- （无）"
    extra = ""
    if problem:
        extra = f"\n【上一版存在的问题（必须修正）】\n{problem}\n"
    return SECTION_PROMPT.format(
        persona=blueprint.get("persona", "你是一名资深的内容分析专家。"),
        genre=blueprint.get("genre", ""),
        title=sections[index]["title"],
        focus=sections[index].get("focus", ""),
        other_sections=others,
        dimensions=dimensions,
        writing_rules=rules,
        common_rules=COMMON_RULES,
        target_chars=DETAIL_TARGET_CHARS.get(detail_level, 600),
        points=points,
        preprocessing_rule=preprocessing,
        text=text,
    ) + extra


def _self_check(report, transcript, llm_provider, budget, reference_text=None):
    """对照原文（和字幕）检查遗漏、臆造与重复

    返回 (issues, uncertain)：issues 为 {章节序号: 问题描述}，uncertain 为待人工核对列表
    """
    reference_block = ""
    if reference_text:
        reference_block = REFERENCE_BLOCK.format(reference=reference_text)

    prompt = SELF_CHECK_PROMPT.format(
        reference_block=reference_block,
        report=report,
        transcript=transcript[:budget * 2],
    )
    try:
        print("[CHECK] 完整性自检中...")
        result = generate_json(prompt, llm_provider, ["issues", "uncertain"])
    except Exception as e:
        print(f"[CHECK] 自检失败（{e}），跳过修订")
        return {}, []

    issues = {}
    for item in result.get("issues") or []:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("section"))
        except (TypeError, ValueError):
            continue
        problem = str(item.get("problem", "")).strip()
        if problem:
            issues[idx] = problem

    uncertain = [str(u).strip() for u in (result.get("uncertain") or []) if str(u).strip()]

    if issues:
        print(f"[CHECK] 发现 {len(issues)} 个问题: {issues}")
    else:
        print("[CHECK] 未发现问题")
    if uncertain:
        print(f"[CHECK] {len(uncertain)} 条待人工核对")

    return issues, uncertain


def _append_uncertain(report, uncertain):
    if not uncertain:
        return report
    items = "\n".join(f"- {u}" for u in uncertain)
    return f"{report.rstrip()}\n\n{UNCERTAIN_SECTION.format(items=items)}"


def _problem_text(issues):
    return "\n".join(f"- 第 {i + 1} 节：{p}" for i, p in sorted(issues.items()))


def _revise_report(client, adapter, report, issues):
    """在原报告基础上修正问题；修订版明显变短时丢弃（避免把报告改残）"""
    prompt = REVISION_PROMPT.format(report=report, problems=_problem_text(issues))
    revised = _generate(client, adapter, prompt)
    if not revised or not revised.strip():
        print("[SECTION] 修订版为空，保留原报告")
        return report
    if len(revised.strip()) < len(report.strip()) * 0.7:
        print(f"[SECTION] 修订版过短（{len(revised)} < {int(len(report) * 0.7)}），保留原报告")
        return report
    return revised.strip()


def blueprint_summary(chunks, blueprint, llm_provider, detail_level, bullet_count,
                      reference_text=None):
    """按蓝图生成摘要，返回 Markdown 正文

    reference_text: 字幕文本（硬字幕 OCR 或字幕轨），仅用于自检核对
    """
    sections = blueprint.get("sections") or []
    if not sections:
        raise ValueError("蓝图没有章节")

    client = get_client(llm_provider)
    adapter = LLMAdapter(llm_provider) if client is None else None
    if client is not None and hasattr(client, "thinking_enabled"):
        # 长篇生成时思考模式会把内容全部写进 reasoning，导致 content 为空
        client.thinking_enabled = False
    budget = section_token_budget(llm_provider)
    points = max(3, min(8, bullet_count // max(1, len(sections)) + 2))
    full_text = "\n".join(chunks)
    total_tokens = estimate_tokens(full_text)

    # ---- 路径 1：单次全量 ----
    if total_tokens <= budget:
        print(f"[SECTION] 转录 {total_tokens} tokens 可一次装入上下文，"
              f"使用单次全量生成（{len(sections)} 节一次写完）")
        report = _generate(
            client, adapter, _all_sections_prompt(blueprint, full_text, detail_level)
        ) or ""

        if BLUEPRINT_SELF_CHECK:
            issues, uncertain = _self_check(
                report, full_text, llm_provider, budget, reference_text
            )
            if issues:
                print("[SECTION] 按自检结果修订一轮")
                report = _revise_report(client, adapter, report, issues)
            report = _append_uncertain(report, uncertain)

        if not report.strip():
            raise ValueError("摘要生成失败：模型返回空内容")

        return report.strip()

    # ---- 路径 2：分节检索式 ----
    print(f"[SECTION] 转录 {total_tokens} tokens 超过单次预算 {budget}，使用分节检索式生成")
    assignment = assign_chunks_to_sections(blueprint, chunks, llm_provider)

    contents = []
    for i, section in enumerate(sections):
        text = _collect(chunks, assignment.get(i, [0]), budget)
        print(f"[SECTION] 生成第 {i + 1}/{len(sections)} 节「{section['title']}」"
              f"（{len(text)} 字符）")
        prompt = _section_prompt(blueprint, i, text, detail_level, points)
        contents.append(_generate(client, adapter, prompt) or "")

    if BLUEPRINT_SELF_CHECK:
        report = "\n\n".join(
            f"## {s['title']}\n\n{c.strip()}" for s, c in zip(sections, contents)
        )
        issues, uncertain = _self_check(
            report, full_text, llm_provider, budget, reference_text
        )
        # 只修订一轮：无差别反复反思会造成漂移和负收益
        for idx, problem in issues.items():
            if not 0 <= idx < len(contents):
                continue
            print(f"[SECTION] 修订第 {idx + 1} 节「{sections[idx]['title']}」")
            text = _collect(chunks, assignment.get(idx, [0]), budget)
            prompt = _section_prompt(
                blueprint, idx, text, detail_level, points, problem=problem
            )
            revised = _generate(client, adapter, prompt)
            if revised and revised.strip():
                contents[idx] = revised

    parts = []
    for section, content in zip(sections, contents):
        parts.append(f"## {section['title']}\n\n{content.strip()}")
    report = "\n\n".join(parts)
    if BLUEPRINT_SELF_CHECK:
        report = _append_uncertain(report, uncertain)
    if not report.strip():
        raise ValueError("摘要生成失败：模型返回空内容")
    return report
