"""硬字幕 OCR 提取。

用途：很多视频的字幕是烧录在画面里的（硬字幕），yt-dlp 拿不到文本轨。
本模块抽帧 → 只裁底部字幕带 → 帧间变化检测 → 只对变化的帧做 OCR → 拼成字幕文本。

关键设计：
- 帧通过管道流式处理，**不落盘**，所以不会占用磁盘空间
- 字幕通常 2-5 秒才变一次，变化检测能把 OCR 次数降到抽帧数的 1/5~1/15
- OCR 只用于"核对"，不替换 ASR 转录正文，避免 OCR 错误污染正文
"""

import subprocess
from difflib import SequenceMatcher

import numpy as np

from config import OCR_FPS, OCR_CROP_RATIO, OCR_MIN_LINES, OCR_SCORE_THRESHOLD

_ocr_engine = None

# 判定"字幕区域发生变化"的阈值：灰度差超过 30 的像素占比
_PIXEL_DIFF = 30
_CHANGED_RATIO = 0.004


def _get_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        print("[OCR] 加载 RapidOCR 模型...")
        # det_limit_type='max' 避免把细长的字幕带放大到 736，实测快 3 倍
        _ocr_engine = RapidOCR(det_limit_side_len=736, det_limit_type="max")
    return _ocr_engine


def _probe_size(video_path):
    """读取视频宽高"""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0", video_path,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    out, _ = proc.communicate()
    text = out.decode("utf-8", errors="ignore").strip()
    if not text:
        return None
    parts = text.splitlines()[0].split(",")
    try:
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None


def _changed(a, b):
    """两帧字幕带是否发生明显变化

    注意：实测该检测在真实视频上几乎每帧都触发（字幕带内有场景运动），
    因此默认对每个采样帧都做 OCR，成本可预测：帧数 × 约 0.9s（CPU）。
    """
    diff = np.abs(a.astype(np.int16) - b.astype(np.int16))
    return float(np.mean(diff > _PIXEL_DIFF)) > _CHANGED_RATIO


def _ocr_frame(ocr, gray):
    """对单帧灰度图做 OCR，返回 (文本, 平均置信度)"""
    img = np.stack([gray] * 3, axis=-1)
    result, _ = ocr(img)
    if not result:
        return "", 0.0

    parts = []
    scores = []
    for item in result:
        if len(item) < 3:
            continue
        _, text, score = item[0], item[1], item[2]
        try:
            score = float(score)
        except (TypeError, ValueError):
            continue
        if score < OCR_SCORE_THRESHOLD:
            continue
        text = str(text).strip()
        if text:
            parts.append(text)
            scores.append(score)
    if not parts:
        return "", 0.0
    return "".join(parts), sum(scores) / len(scores)


def _similar(a, b):
    """两行文本是否近似（用于过滤字幕淡入淡出时的乱码帧）"""
    if not a or not b:
        return False
    return SequenceMatcher(None, a, b).ratio() > 0.6


def extract_subtitle_text(video_path, max_chars=None):
    """提取硬字幕文本；没有检测到字幕返回 None

    max_chars: 返回文本的最大字符数（None 表示不限制）
    """
    size = _probe_size(video_path)
    if not size:
        print("[OCR] 无法读取视频尺寸，跳过")
        return None

    width, height = size
    crop_h = int(height * OCR_CROP_RATIO)
    crop_y = height - crop_h
    frame_bytes = width * crop_h

    vf = f"fps={OCR_FPS},crop={width}:{crop_h}:0:{crop_y},format=gray"
    cmd = ["ffmpeg", "-v", "error", "-i", video_path, "-vf", vf,
           "-f", "rawvideo", "-pix_fmt", "gray", "-"]

    print(f"[OCR] 抽帧 {OCR_FPS}fps，字幕带 {width}x{crop_h}（画面底部 {int(OCR_CROP_RATIO * 100)}%）")
    # stderr 丢弃：Windows 上 ffmpeg 的 stderr 管道写满会死锁
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    ocr = _get_ocr()
    lines = []
    prev = None
    frames = 0
    ocr_calls = 0

    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            frames += 1
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(crop_h, width)

            if prev is not None and not _changed(prev, frame):
                prev = frame
                continue
            prev = frame

            ocr_calls += 1
            text, score = _ocr_frame(ocr, frame)
            if not text:
                continue
            # 淡入淡出帧会 OCR 出近似乱码，与上一行近似时保留置信度更高的版本
            if lines and _similar(lines[-1][0], text):
                if score > lines[-1][1]:
                    lines[-1] = (text, score)
                continue
            lines.append((text, score))
    finally:
        proc.stdout.close()
        proc.wait()

    print(f"[OCR] 抽帧 {frames} 帧，实际 OCR {ocr_calls} 次，得到 {len(lines)} 行字幕")

    if len(lines) < OCR_MIN_LINES:
        print(f"[OCR] 字幕行数不足（<{OCR_MIN_LINES}），判定为无硬字幕")
        return None

    text = "\n".join(t for t, _ in lines)
    if max_chars:
        text = text[:max_chars]
    return text
