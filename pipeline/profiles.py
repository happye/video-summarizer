"""分析蓝图（profile）的落盘与复用。

设计依据：LLM 每次重新生成结构会产生漂移（taxonomy churn），
持久化复用可显著降低同类型视频之间的结构差异。
因此蓝图一旦生成就写进 profiles/，后续同类视频直接复用。
人工可以编辑蓝图并把 locked 设为 true，锁定后不再被自动覆盖。
"""

import hashlib
import json
import os

from config import PROFILES_DIR


def profiles_dir():
    os.makedirs(PROFILES_DIR, exist_ok=True)
    return PROFILES_DIR


def _path(slug):
    return os.path.join(profiles_dir(), f"{slug}.json")


def list_profiles():
    """返回已有蓝图的摘要列表，供分类器判断能否复用"""
    result = []
    for name in sorted(os.listdir(profiles_dir())):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(profiles_dir(), name), "r", encoding="utf-8") as f:
                bp = json.load(f)
        except (ValueError, OSError):
            continue
        result.append({
            "slug": bp.get("slug") or name[:-5],
            "genre": bp.get("genre", ""),
            "description": bp.get("description", ""),
            "locked": bool(bp.get("locked")),
        })
    return result


def load_profile(slug):
    if not slug:
        return None
    path = _path(slug)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_profile(blueprint):
    blueprint["hash"] = blueprint_hash(blueprint)
    path = _path(blueprint["slug"])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(blueprint, f, ensure_ascii=False, indent=2)
    return path


def blueprint_hash(blueprint):
    """结构哈希：用于判断蓝图是否被人工改动过"""
    core = {
        "persona": blueprint.get("persona"),
        "dimensions": blueprint.get("dimensions"),
        "sections": blueprint.get("sections"),
        "writing_rules": blueprint.get("writing_rules"),
    }
    payload = json.dumps(core, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]
