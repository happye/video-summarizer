"""分析蓝图生成与章节路由。

蓝图 = 针对某一类视频的"人设 + 分析维度 + 章节结构 + 写作规则"。
由 LLM 根据类型和正文节选动态生成，落盘到 profiles/ 后同类视频复用，
因此新增视频类型不需要改代码。

章节路由 = 把分块后的转录文本分配给各个章节，让每一节只读相关片段，
避免"一次性把全文塞进长上下文"带来的位置偏置和细节丢失。
"""

import json
from datetime import datetime

from config import BLUEPRINT_SECTIONS_RANGE, SECTION_CONTEXT_RATIO
from llm.structured import generate_json
from pipeline.profiles import load_profile, save_profile, blueprint_hash

BLUEPRINT_PROMPT = """你是一名内容分析框架设计专家。请为下面这个视频设计一份分析蓝图。

【视频类型】
{genre}（{subgenre}）
预处理策略：{preprocessing}
术语表：{glossary}

【正文节选】
开头：
{head}

结尾：
{tail}

【要求】
1. persona：一句话专家人设。必须从视频内容推导，贴合该类型，不要空洞吹捧，
   不要写与内容无关的头衔。
2. dimensions：3-6 个分析维度，是这一类内容最值得追问的问题。
3. sections：{sections_range} 个章节，每节有 title 和 focus。
   结构必须体现该类型的核心价值，不要套用其他领域的模板：
   - 知识/教程类：背景与问题、核心原理、具体做法、工具与实现、边界与踩坑、可执行清单
   - 叙事/剧情类：世界观设定、主线剧情、人物弧光、关键转折、主题表达
   - 其他类型自行判断该类型最需要什么结构
4. writing_rules：3-5 条写作要求，针对该类型（例如教程类要求保留命令与参数，
   剧情类要求按时间顺序并区分人物）。
5. 所有内容基于正文节选，不要臆造视频里没有的章节。

只输出一个 JSON 对象：
{{
  "persona": "...",
  "dimensions": ["..."],
  "sections": [{{"title": "...", "focus": "..."}}],
  "writing_rules": ["..."]
}}"""

ROUTE_PROMPT = """你是一名文本检索专家。下面是一份视频转录的分块预览，以及一份分析蓝图的章节列表。
请为每个章节分配它最需要参考的分块编号。

【章节】
{sections}

【分块预览】
{chunks}

【要求】
1. 每个章节分配 1-6 个分块，按编号升序。
2. 同一分块可以分配给多个章节。
3. 章节之间要覆盖全部内容，避免某一大段内容没有任何章节负责。
4. 只输出一个 JSON 对象，key 是章节序号（从 0 开始），value 是分块编号数组：
{{"assignment": {{"0": [0, 1], "1": [2]}}}}"""


def build_blueprint(classification, transcript_text, llm_provider, regen=False):
    """生成或复用分析蓝图。返回蓝图 dict；classification 为空时返回 None"""
    if not classification:
        print("[BLUEPRINT] 无分类结果，跳过蓝图生成")
        return None

    slug = classification["slug"]
    matched = classification.get("matched_profile")

    for candidate in (matched, slug):
        existing = load_profile(candidate)
        if not existing:
            continue
        if existing.get("locked"):
            # 人工锁定：即使 --regen-blueprint 也不覆盖
            print(f"[BLUEPRINT] 蓝图已锁定，跳过重新生成: {existing.get('slug')}")
            return existing
        if not regen:
            print(f"[BLUEPRINT] 复用已有蓝图: {existing.get('slug')} | {existing.get('genre')}")
            return existing

    text = transcript_text or ""
    prompt = BLUEPRINT_PROMPT.format(
        genre=classification.get("genre", ""),
        subgenre=classification.get("subgenre", "") or "无",
        preprocessing=classification.get("preprocessing", "none"),
        glossary="、".join(classification.get("glossary") or []) or "无",
        head=text[:2500] or "（无正文）",
        tail=text[-1200:] or "（无正文）",
        sections_range=f"{BLUEPRINT_SECTIONS_RANGE[0]}-{BLUEPRINT_SECTIONS_RANGE[1]}",
    )

    print("[BLUEPRINT] 生成新蓝图...")
    generated = generate_json(
        prompt, llm_provider, ["persona", "dimensions", "sections", "writing_rules"]
    )

    sections = generated.get("sections") or []
    if not sections:
        raise ValueError("蓝图生成失败：sections 为空")

    blueprint = {
        "slug": slug,
        "genre": classification.get("genre", ""),
        "subgenre": classification.get("subgenre", ""),
        "description": classification.get("reason", ""),
        "persona": generated.get("persona", ""),
        "dimensions": generated.get("dimensions") or [],
        "sections": [
            {"title": s.get("title", f"章节 {i + 1}"), "focus": s.get("focus", "")}
            for i, s in enumerate(sections)
        ],
        "writing_rules": generated.get("writing_rules") or [],
        "glossary": classification.get("glossary") or [],
        "preprocessing": classification.get("preprocessing", "none"),
        "locked": False,
        "created": datetime.now().isoformat(timespec="seconds"),
    }
    blueprint["hash"] = blueprint_hash(blueprint)

    path = save_profile(blueprint)
    print(f"[BLUEPRINT] 蓝图已保存: {path}")
    print(f"[BLUEPRINT] 人设: {blueprint['persona']}")
    print(f"[BLUEPRINT] 章节: {' / '.join(s['title'] for s in blueprint['sections'])}")
    return blueprint


def assign_chunks_to_sections(blueprint, chunks, llm_provider):
    """返回 {章节序号: [分块序号]}，LLM 分配失败时退回词面匹配"""
    sections = blueprint.get("sections") or []
    if not sections or not chunks:
        return {}

    previews = []
    for i, chunk in enumerate(chunks):
        preview = chunk[:160].replace("\n", " ")
        previews.append(f"[{i}] {preview}")

    prompt = ROUTE_PROMPT.format(
        sections=json.dumps(
            [{"index": i, "title": s["title"], "focus": s.get("focus", "")}
             for i, s in enumerate(sections)],
            ensure_ascii=False,
            indent=2,
        ),
        chunks="\n".join(previews),
    )

    assignment = {}
    try:
        print(f"[ROUTE] 为 {len(sections)} 个章节分配 {len(chunks)} 个分块...")
        result = generate_json(prompt, llm_provider, ["assignment"])
        raw = result.get("assignment") or {}
        for key, value in raw.items():
            try:
                idx = int(key)
            except (TypeError, ValueError):
                continue
            if not 0 <= idx < len(sections) or not isinstance(value, list):
                continue
            valid = sorted({int(v) for v in value if isinstance(v, (int, float))
                            and 0 <= int(v) < len(chunks)})
            if valid:
                assignment[idx] = valid
    except Exception as e:
        print(f"[ROUTE] LLM 路由失败（{e}），退回词面匹配")

    for i, section in enumerate(sections):
        if not assignment.get(i):
            assignment[i] = _lexical_fallback(section, chunks)

    for i in sorted(assignment):
        print(f"[ROUTE] 章节 {i}「{sections[i]['title']}」← 分块 {assignment[i]}")

    return assignment


def _lexical_fallback(section, chunks, top_k=3):
    """词面重叠打分：章节标题/关注点里的字符在分块中出现的次数"""
    query = (section.get("title", "") + " " + section.get("focus", "")).strip()
    grams = {query[i:i + 2] for i in range(len(query) - 1)} or {query}
    scores = []
    for i, chunk in enumerate(chunks):
        scores.append((sum(chunk.count(g) for g in grams), i))
    scores.sort(reverse=True)
    picked = sorted(i for _, i in scores[:top_k])
    return picked or [0]


def section_token_budget(llm_provider):
    """单章节可用的转录 token 预算"""
    if llm_provider == "deepseek":
        max_context = 378000
    elif llm_provider == "kimi":
        max_context = 194000
    else:
        max_context = 122000
    return int(max_context * SECTION_CONTEXT_RATIO)
