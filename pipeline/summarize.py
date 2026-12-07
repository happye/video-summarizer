from summarizers.map_reduce import map_reduce_summary
from summarizers.timeline_summary import timeline_summary
from summarizers.outline_summary import outline_summary
from summarizers.blueprint_summary import blueprint_summary
from utils.ai_logger import get_cache_logger
import json
import os

def generate_summary(chunks, llm_provider, mode, detail_level, bullet_count,
                     blueprint=None, reference_text=None):
    """Generate summary based on selected mode

    mode:
      auto      —— 蓝图驱动的摘要（推荐，章节结构由 LLM 根据视频类型生成）
      outline   —— 传统大纲（提供蓝图时使用蓝图的人设与维度）
      timeline  —— 时间线
      mapreduce —— 分块 map-reduce

    reference_text: 字幕文本，仅用于自检核对（不参与正文生成）
    """
    print(f"Generating summary using {mode} mode...")

    if mode == "auto":
        if blueprint:
            summary = blueprint_summary(
                chunks, blueprint, llm_provider, detail_level, bullet_count,
                reference_text=reference_text,
            )
        else:
            print("[WARN] 无蓝图（缺少分类结果），回退到 mapreduce 模式")
            summary = map_reduce_summary(chunks, llm_provider, detail_level, bullet_count)
    elif mode == "mapreduce":
        summary = map_reduce_summary(chunks, llm_provider, detail_level, bullet_count)
    elif mode == "timeline":
        summary = timeline_summary(chunks, llm_provider, detail_level, bullet_count)
    elif mode == "outline":
        summary = outline_summary(chunks, llm_provider, detail_level, bullet_count, blueprint=blueprint)
    else:
        raise ValueError(f"Unsupported summarization mode: {mode}")

    # Output session cache summary
    get_cache_logger().log_summary()

    # Import PARTIAL_SUMMARY_PATH after setting paths
    from config import PARTIAL_SUMMARY_PATH
    print(f"PARTIAL_SUMMARY_PATH: {PARTIAL_SUMMARY_PATH}")

    # Ensure the directory exists
    partial_summary_dir = os.path.dirname(PARTIAL_SUMMARY_PATH)
    if not os.path.exists(partial_summary_dir):
        os.makedirs(partial_summary_dir, exist_ok=True)
        print(f"Created directory: {partial_summary_dir}")

    # Save partial summary (for debugging/restart)
    record = {"summary": summary, "mode": mode}
    if blueprint:
        record["blueprint"] = {
            "slug": blueprint.get("slug"),
            "genre": blueprint.get("genre"),
            "hash": blueprint.get("hash"),
            "sections": [s.get("title") for s in blueprint.get("sections") or []],
        }
    with open(PARTIAL_SUMMARY_PATH, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)

    print("Summary generation completed successfully!")
    return summary
