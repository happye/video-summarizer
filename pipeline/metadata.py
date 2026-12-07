"""视频元数据与字幕采集（不下载视频）。

用途：
1. fetch_metadata  —— 标题/简介/标签/分区/时长，供转录前分类使用
2. fetch_subtitle_text —— 字幕文本，**只用于提取术语候选**，不替代 ASR 转录

关于字幕的定位（重要）：
B 站字幕覆盖率不高，且很多是 AI 生成、含错别字。所以字幕不作为正文来源，
只作为"术语候选池"喂给分类器，由 LLM 结合标题/简介归一化后写入 glossary，
再通过 ASR 的 context 参数影响转录。这样字幕的错别字不会污染正文。
"""

import glob
import json
import os
import re
import shutil
import subprocess

_SUB_EXTENSIONS = (".srt", ".vtt", ".ass", ".ssa", ".txt")
_TIMESTAMP_RE = re.compile(r"\d{1,2}:\d{2}:\d{2}[.,]\d{1,3}|\d{1,2}:\d{2}[.,]\d{1,3}")
_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]*\}")
_INDEX_RE = re.compile(r"^\d+$")


def _base_args():
    """yt-dlp 基础参数（与 download.py 保持一致：本地 exe + deno + cookies）"""
    root = os.getcwd()
    exe = os.path.join(root, "yt-dlp", "dist", "yt-dlp.exe")
    deno = os.path.join(root, "yt-dlp", "dist", "deno.exe")
    cookies = os.path.join(root, "yt-dlp", "cookies.txt")

    if not os.path.exists(exe):
        raise FileNotFoundError(f"yt-dlp executable not found at {exe}")

    args = [exe, "--no-playlist"]
    if os.path.exists(deno):
        args.extend(["--js-runtimes", f"deno:{deno}", "--remote-components", "ejs:github"])
    if os.path.exists(cookies):
        args.extend(["--cookies", cookies])
    return args


def fetch_metadata(url):
    """获取视频元数据，失败返回空 dict（不阻断主流程）"""
    url = url.strip().strip('`').strip('"').strip("'").strip()
    print(f"[META] 获取元数据: {url}")

    args = _base_args() + ["--dump-json", "--skip-download", url]
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
        )
    except Exception as e:
        print(f"[META] 元数据获取失败: {e}")
        return {}

    if proc.returncode != 0 and not proc.stdout.strip():
        print(f"[META] yt-dlp 返回码 {proc.returncode}: {proc.stderr[:300]}")
        return {}

    info = None
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                info = json.loads(line)
                break
            except ValueError:
                continue

    if not info:
        print("[META] 未解析到 JSON 元数据")
        return {}

    metadata = {
        "title": info.get("title") or "",
        "description": (info.get("description") or "")[:3000],
        "tags": info.get("tags") or [],
        "categories": info.get("categories") or [],
        "duration": info.get("duration"),
        "uploader": info.get("uploader") or info.get("channel") or "",
        "webpage_url": info.get("webpage_url") or url,
        "subtitles": sorted((info.get("subtitles") or {}).keys()),
        "automatic_captions": sorted((info.get("automatic_captions") or {}).keys()),
    }
    print(f"[META] 标题: {metadata['title']}")
    print(f"[META] 时长: {metadata['duration']}s | 标签: {len(metadata['tags'])} | "
          f"字幕轨: {len(metadata['subtitles'])} | 自动字幕: {len(metadata['automatic_captions'])}")
    return metadata


def fetch_subtitle_text(url, max_chars=4000):
    """下载字幕并转成纯文本，仅用于术语提取；没有字幕返回 None"""
    url = url.strip().strip('`').strip('"').strip("'").strip()
    tmp_dir = os.path.join("temp", "subs")
    os.makedirs(tmp_dir, exist_ok=True)

    args = _base_args() + [
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs", "all",
        "-o", os.path.join(tmp_dir, "%(id)s.%(ext)s"),
        url,
    ]

    try:
        print("[SUBS] 尝试获取字幕（仅用于术语提取）...")
        subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    except Exception as e:
        print(f"[SUBS] 字幕获取失败: {e}")
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None

    text = None
    try:
        files = [f for f in glob.glob(os.path.join(tmp_dir, "*")) if f.lower().endswith(_SUB_EXTENSIONS)]
        if not files:
            print("[SUBS] 该视频没有可用字幕")
            return None

        # 优先非自动字幕
        files.sort(key=lambda f: ("auto" in os.path.basename(f).lower(), len(f)))
        for path in files:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
            cleaned = _strip_subtitle(raw)
            if cleaned.strip():
                text = cleaned[:max_chars]
                print(f"[SUBS] 使用字幕文件: {os.path.basename(path)} ({len(cleaned)} 字符)")
                break
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return text


def _strip_subtitle(raw):
    """把 SRT/VTT/ASS 转成去重后的纯文本"""
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.upper().startswith("WEBVTT"):
            continue
        if "-->" in line or _TIMESTAMP_RE.fullmatch(line):
            continue
        if _INDEX_RE.fullmatch(line):
            continue
        if line.startswith("Dialogue:"):
            # ASS: 取最后一个逗号后的文本
            line = line.split(",", 9)[-1]
        line = _TAG_RE.sub("", line).strip()
        if not line:
            continue
        if lines and lines[-1] == line:
            continue
        lines.append(line)

    return "\n".join(lines)
