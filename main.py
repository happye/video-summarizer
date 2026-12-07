import argparse
import os
import glob
import shutil
from config import MODEL_PROVIDER, SUMMARY_STYLE, set_paths

VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.webm', '.avi', '.mov', '.flv', '.wmv', '.ts', '.mp3', '.wav', '.m4a', '.flac'}

class ProcessArgs:
    llm = "kimi"
    mode = "outline"
    detail_level = 2
    bullet_count = 10
    force = False
    download_only = False
    no_correct = False
    profile = None
    regen_blueprint = False
    url = None
    file = None
    local = None

def find_video_in_dir(directory):
    for ext in sorted(VIDEO_EXTENSIONS):
        matches = glob.glob(os.path.join(directory, f"*{ext}"))
        if matches:
            matches.sort(key=os.path.getmtime, reverse=True)
            return matches[0]
    return None

def process_video(video_path, video_name, args, metadata=None):
    from config import VIDEO_PATH, TRANSCRIPT_PATH, OUTPUT_PATH, CLASSIFY_CONFIDENCE_THRESHOLD, OCR_ENABLED
    from pipeline.transcribe import transcribe_video
    from pipeline.correct import correct_transcript
    from pipeline.chunker import chunk_transcript
    from pipeline.summarize import generate_summary
    from pipeline.output import write_output
    from pipeline.classify import (
        classify_video, classify_from_transcript, review_classification, build_asr_context,
    )
    from pipeline.blueprint import build_blueprint
    from pipeline.profiles import list_profiles, load_profile
    from utils.transcript_loader import load_transcript
    import json

    if os.path.exists(OUTPUT_PATH):
        print(f"Summary already exists: {OUTPUT_PATH}")
        print("Skipping. Use --force to reprocess.")
        return

    work_dir = os.path.dirname(OUTPUT_PATH)
    classification_path = os.path.join(work_dir, "classification.json")

    def _save_classification(data):
        with open(classification_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    # ---- 1. 类型识别（转录前，基于元数据）----
    classification = None
    forced_profile = getattr(args, "profile", None)
    if forced_profile:
        bp = load_profile(forced_profile)
        if not bp:
            print(f"指定的蓝图不存在: {forced_profile}")
            return
        classification = {
            "slug": bp.get("slug", forced_profile),
            "genre": bp.get("genre", ""),
            "subgenre": bp.get("subgenre", ""),
            "confidence": 1.0,
            "reason": "用户指定蓝图",
            "glossary": bp.get("glossary") or [],
            "preprocessing": bp.get("preprocessing", "none"),
            "matched_profile": bp.get("slug", forced_profile),
        }
        print(f"[CLASSIFY] 使用指定蓝图: {forced_profile}")
    elif os.path.exists(classification_path) and not getattr(args, "force", False):
        with open(classification_path, "r", encoding="utf-8") as f:
            classification = json.load(f)
        print(f"[CLASSIFY] 复用已有分类: {classification.get('genre')} "
              f"(slug={classification.get('slug')})")
    elif metadata:
        try:
            classification = classify_video(
                metadata,
                args.llm,
                metadata.get("_subtitle_text"),
                list_profiles(),
            )
            if classification:
                _save_classification(classification)
        except Exception as e:
            print(f"[CLASSIFY] 分类失败（{e}），继续主流程（摘要将回退到通用模式）")
            classification = None

    # ---- 2. 转录（术语表注入 ASR context）----
    if not os.path.exists(TRANSCRIPT_PATH):
        transcript_path = transcribe_video(video_path, context=build_asr_context(classification))
    else:
        print(f"Transcript already exists: {TRANSCRIPT_PATH}, skipping transcription...")
        transcript_path = TRANSCRIPT_PATH

    # ---- 2.5 硬字幕 OCR（仅用于核对 ASR，不替换正文）----
    reference_text = None
    subtitle_ocr_path = os.path.join(work_dir, "subtitle_ocr.txt")
    if OCR_ENABLED or getattr(args, "ocr", False):
        if os.path.exists(subtitle_ocr_path):
            with open(subtitle_ocr_path, "r", encoding="utf-8") as f:
                reference_text = f.read().strip() or None
            print(f"[OCR] 复用已有字幕文本: {len(reference_text or '')} 字符")
        else:
            try:
                from pipeline.ocr_subs import extract_subtitle_text
                reference_text = extract_subtitle_text(video_path)
                if reference_text:
                    with open(subtitle_ocr_path, "w", encoding="utf-8") as f:
                        f.write(reference_text)
            except Exception as e:
                print(f"[OCR] 字幕提取失败（{e}），跳过核对增强")

    # ---- 3. 分类复核 / 本地视频兜底分类 ----
    if not forced_profile:
        if classification is None:
            try:
                classification = classify_from_transcript(
                    load_transcript(transcript_path), args.llm, list_profiles()
                )
                if classification:
                    _save_classification(classification)
            except Exception as e:
                print(f"[CLASSIFY] 兜底分类失败（{e}），继续主流程")
        elif (not classification.get("reviewed")
              and classification.get("confidence", 1.0) < CLASSIFY_CONFIDENCE_THRESHOLD):
            try:
                classification = review_classification(
                    load_transcript(transcript_path), classification, args.llm
                )
                classification["reviewed"] = True
                _save_classification(classification)
            except Exception as e:
                print(f"[CLASSIFY] 复核失败（{e}），沿用原分类")

    # ---- 4. 纠错（术语表驱动）----
    if not getattr(args, 'no_correct', False):
        try:
            corrected_path = correct_transcript(
                transcript_path,
                llm_provider=args.llm,
                glossary=(classification or {}).get("glossary"),
            )
            transcript_path = corrected_path
        except Exception as e:
            print(f"[CORRECT] Correction failed: {e}, using original transcript")
    else:
        print("[CORRECT] Skipping correction (--no-correct)")

    # ---- 5. 分块 ----
    chunks = chunk_transcript(transcript_path)

    # ---- 6. 分析蓝图 ----
    try:
        blueprint = build_blueprint(
            classification,
            load_transcript(transcript_path),
            args.llm,
            regen=getattr(args, "regen_blueprint", False),
        )
    except Exception as e:
        print(f"[BLUEPRINT] 蓝图生成失败（{e}），摘要回退到通用模式")
        blueprint = None

    # ---- 7. 摘要 ----
    summary = generate_summary(
        chunks, args.llm, args.mode, args.detail_level, args.bullet_count,
        blueprint=blueprint, reference_text=reference_text,
    )

    meta = {
        "title": (metadata or {}).get("title") or video_name,
        "url": (metadata or {}).get("webpage_url") or getattr(args, "url", None),
        "genre": (blueprint or {}).get("genre"),
        "slug": (blueprint or {}).get("slug"),
        "llm": args.llm,
    }
    write_output(summary, args.mode, meta)

def handle_command(input_str, llm, mode, detail_level, bullet_count, force=False, profile=None):
    """处理单条命令，返回是否继续"""
    input_str = input_str.strip()
    # 去除用户可能输入的反引号包裹（Markdown 习惯）
    if input_str.startswith('`') and input_str.endswith('`') and len(input_str) > 2:
        input_str = input_str[1:-1].strip()
    if not input_str:
        return True

    parts = input_str.split(maxsplit=1)
    cmd = parts[0].lower()
    raw_cmd = parts[0]  # 保留原始大小写，URL/路径不能小写
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("exit", "quit", "q"):
        print("Bye!")
        return False

    if cmd == "help":
        print("""
可用命令：
  url <视频链接>       从URL下载并处理视频
  download <视频链接>  仅下载视频，不转录和总结
  local <目录路径>     处理本地视频目录
  file <文件路径>      处理本地视频文件
  llm <ollama|kimi|deepseek>  切换LLM模型
  mode <auto|outline|timeline|mapreduce>  切换摘要模式
  profile              列出已有分析蓝图
  profile <slug|auto>  强制使用某个蓝图 / 恢复自动分类
  force                切换强制重处理模式
  help                 显示帮助
  exit / quit / q      退出程序
""")
        return True

    if cmd == "llm":
        if arg in ("ollama", "kimi", "deepseek"):
            llm = arg
            print(f"LLM 切换为: {llm}")
        else:
            print(f"无效的LLM: {arg}，可选: ollama, kimi, deepseek")
        return True

    if cmd == "mode":
        if arg in ("auto", "outline", "timeline", "mapreduce"):
            mode = arg
            print(f"摘要模式切换为: {mode}")
        else:
            print(f"无效的模式: {arg}，可选: auto, outline, timeline, mapreduce")
        return True

    if cmd == "profile":
        from pipeline.profiles import list_profiles, load_profile
        if not arg:
            profiles = list_profiles()
            if not profiles:
                print("暂无分析蓝图（首次处理视频时会自动生成）")
            else:
                print("已有分析蓝图：")
                for p in profiles:
                    locked = " [已锁定]" if p.get("locked") else ""
                    print(f"  {p['slug']}: {p['genre']}{locked}")
            print(f"当前设置: {profile or 'auto（自动分类）'}")
        elif arg.lower() == "auto":
            print("已恢复自动分类（下次处理时生效）")
        elif load_profile(arg):
            print(f"已强制使用蓝图: {arg}（下次处理时生效）")
        else:
            print(f"蓝图不存在: {arg}，输入 profile 查看列表")
        return True

    if cmd == "force":
        force = not force
        print(f"强制重处理模式: {'开启' if force else '关闭'}")
        return True

    args = ProcessArgs()
    args.llm = llm
    args.mode = mode
    args.detail_level = detail_level
    args.bullet_count = bullet_count
    args.force = force
    args.download_only = False
    args.profile = profile
    args.regen_blueprint = False

    try:
        if cmd == "download":
            if not arg:
                print("错误: 请提供视频URL")
                return True
            args.url = arg
            args.file = None
            args.local = None
            args.download_only = True
            _process_url(args)

        elif cmd == "url":
            if not arg:
                print("错误: 请提供视频URL")
                return True
            args.url = arg
            args.file = None
            args.local = None
            _process_url(args)

        elif cmd == "local":
            if not arg:
                print("错误: 请提供本地目录路径")
                return True
            args.url = None
            args.file = None
            args.local = arg
            _process_local(args)

        elif cmd == "file":
            if not arg:
                print("错误: 请提供视频文件路径")
                return True
            args.url = None
            args.file = arg
            args.local = None
            _process_file(args)

        else:
            # 自动判断：使用原始大小写，URL/路径不能小写
            if arg:
                full = f"{raw_cmd} {arg}"
            else:
                full = raw_cmd

            if full.startswith("http://") or full.startswith("https://"):
                args.url = full
                args.file = None
                args.local = None
                _process_url(args)
            elif os.path.isdir(full):
                args.url = None
                args.file = None
                args.local = full
                _process_local(args)
            elif os.path.isfile(full):
                args.url = None
                args.file = full
                args.local = None
                _process_file(args)
            else:
                print(f"未知命令或路径: {full}")
                print("输入 help 查看可用命令")
    except Exception as e:
        print(f"\n处理出错: {e}")
        print("可以继续输入下一条命令")

    return True

def _process_url(args):
    from pipeline.download import download_video
    from pipeline.metadata import fetch_metadata, fetch_subtitle_text

    metadata = {}
    if not getattr(args, "download_only", False):
        try:
            metadata = fetch_metadata(args.url)
            if metadata:
                metadata["_subtitle_text"] = fetch_subtitle_text(args.url)
        except Exception as e:
            print(f"[META] 元数据采集失败（不阻断主流程）: {e}")

    temp_video_path, video_name, video_ext = download_video(args.url)

    print(f"Setting paths for video: {video_name}")
    video_dir = set_paths(video_name, video_ext)
    print(f"Video directory: {video_dir}")

    from config import VIDEO_PATH, OUTPUT_PATH
    print(f"VIDEO_PATH: {VIDEO_PATH}")

    if not args.force and os.path.exists(VIDEO_PATH):
        if getattr(args, 'download_only', False):
            print(f"Video already exists: {VIDEO_PATH}")
            print("[DOWNLOAD-ONLY] Skipping download. Use --force to re-download.")
            return
        if os.path.exists(OUTPUT_PATH):
            print(f"Video already processed: {VIDEO_PATH}")
            print(f"Summary already exists: {OUTPUT_PATH}")
            print("Skipping. Use --force to reprocess.")
            return

    print(f"Moving temp video from {temp_video_path} to {VIDEO_PATH}")
    os.makedirs(video_dir, exist_ok=True)
    shutil.move(temp_video_path, VIDEO_PATH)
    video_path = VIDEO_PATH
    print(f"Video moved to: {VIDEO_PATH}")

    if getattr(args, 'download_only', False):
        print(f"[DOWNLOAD-ONLY] Video downloaded to: {VIDEO_PATH}")
        print("[DOWNLOAD-ONLY] Skipping transcription and summarization")
    else:
        process_video(video_path, video_name, args, metadata=metadata)

    if os.path.exists("temp"):
        temp_files = glob.glob("temp/*")
        for temp_file in temp_files:
            try:
                os.remove(temp_file)
            except:
                pass
        try:
            os.rmdir("temp")
        except:
            pass
        print("Temp directory cleaned up")

def _process_local(args):
    local_dir = os.path.abspath(args.local)
    if not os.path.isdir(local_dir):
        print(f"Error: {local_dir} is not a valid directory")
        return

    video_name = os.path.basename(local_dir.rstrip(os.sep))
    video_file = find_video_in_dir(local_dir)

    if not video_file:
        print(f"Error: No video/audio file found in {local_dir}")
        print(f"Supported formats: {', '.join(sorted(VIDEO_EXTENSIONS))}")
        return

    print(f"[LOCAL] Directory: {local_dir}")
    print(f"[LOCAL] Video found: {video_file}")
    print(f"[LOCAL] Video name: {video_name}")

    video_dir = set_paths(video_name)

    import config
    config.VIDEO_PATH = video_file
    config.TRANSCRIPT_PATH = os.path.join(local_dir, "transcript.json")
    config.CHUNKS_PATH = os.path.join(local_dir, "chunks.json")
    config.PARTIAL_SUMMARY_PATH = os.path.join(local_dir, "partial_summary.json")
    config.OUTPUT_PATH = os.path.join(local_dir, "summary.md")

    print(f"[LOCAL] Output paths:")
    print(f"  VIDEO_PATH: {config.VIDEO_PATH}")
    print(f"  TRANSCRIPT_PATH: {config.TRANSCRIPT_PATH}")
    print(f"  OUTPUT_PATH: {config.OUTPUT_PATH}")

    if not args.force and os.path.exists(config.OUTPUT_PATH):
        print(f"Summary already exists: {config.OUTPUT_PATH}")
        print("Skipping. Use --force to reprocess.")
        return

    process_video(video_file, video_name, args)

def _process_file(args):
    video_path = args.file
    video_name = os.path.basename(video_path).split('.')[0]

    print(f"Setting paths for video: {video_name}")
    video_dir = set_paths(video_name)
    print(f"Video directory: {video_dir}")

    from config import VIDEO_PATH, OUTPUT_PATH
    print(f"VIDEO_PATH: {VIDEO_PATH}")

    if not args.force and os.path.exists(VIDEO_PATH) and os.path.exists(OUTPUT_PATH):
        print(f"Video already processed: {VIDEO_PATH}")
        print(f"Summary already exists: {OUTPUT_PATH}")
        print("Skipping. Use --force to reprocess.")
        return

    src_abs = os.path.abspath(video_path)
    dst_abs = os.path.abspath(VIDEO_PATH)
    if os.path.normcase(os.path.normpath(src_abs)) == os.path.normcase(os.path.normpath(dst_abs)):
        print(f"Video is already at target location: {VIDEO_PATH}")
    else:
        print(f"Copying local video from {video_path} to {VIDEO_PATH}")
        os.makedirs(video_dir, exist_ok=True)
        try:
            shutil.copy2(video_path, VIDEO_PATH)
            print(f"Video copied to: {VIDEO_PATH}")
        except Exception as e:
            print(f"Error copying video: {e}")
            print(f"Trying with absolute paths:")
            print(f"  Source: {src_abs}")
            print(f"  Destination: {dst_abs}")
            shutil.copy2(src_abs, dst_abs)
            print(f"Video copied to: {dst_abs}")

    process_video(VIDEO_PATH, video_name, args)

def local_loop_mode(llm, mode, detail_level, bullet_count, force=False):
    """本地视频循环模式：接收视频路径，处理完等待下一次输入"""
    print(f"\n{'='*50}")
    print(f"  本地视频循环处理模式")
    print(f"  LLM: {llm} | 模式: {mode} | 强制重处理: {'开' if force else '关'}")
    print(f"  输入视频文件或目录路径即可处理")
    print(f"  输入 llm/mode/force 切换设置，help 查看帮助，exit 退出")
    print(f"{'='*50}\n")

    while True:
        try:
            user_input = input("[视频路径] ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            break

        if not user_input:
            continue

        raw_input = user_input

        user_input = user_input.strip()
        if len(user_input) >= 2 and (
            (user_input.startswith('"') and user_input.endswith('"')) or
            (user_input.startswith("'") and user_input.endswith("'"))
        ):
            user_input = user_input[1:-1]
        user_input = user_input.strip('`')

        if user_input.lower() in ("exit", "quit", "q"):
            print("Bye!")
            break

        if user_input.lower() == "help":
            print("""
可用命令：
  <视频文件路径>       直接输入视频文件路径即可处理
  <目录路径>           输入包含视频的目录路径
  llm <ollama|kimi|deepseek>  切换LLM模型
  mode <auto|outline|timeline|mapreduce>  切换摘要模式
  force                切换强制重处理模式
  help                 显示帮助
  exit / quit / q      退出程序
""")
            continue

        parts = user_input.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "llm" and arg in ("ollama", "kimi", "deepseek"):
            llm = arg
            print(f"LLM 切换为: {llm}")
            continue

        if cmd == "mode" and arg in ("auto", "outline", "timeline", "mapreduce"):
            mode = arg
            print(f"摘要模式切换为: {mode}")
            continue

        if cmd == "mode" and arg:
            print(f"无效的模式: {arg}，可选: auto, outline, timeline, mapreduce")
            continue

        if cmd == "force" and not arg:
            force = not force
            print(f"强制重处理模式: {'开启' if force else '关闭'}")
            continue

        video_path = os.path.normpath(user_input)
        if not os.path.exists(video_path):
            print(f"路径不存在: {video_path}")
            continue

        args = ProcessArgs()
        args.llm = llm
        args.mode = mode
        args.detail_level = detail_level
        args.bullet_count = bullet_count
        args.force = force
        args.download_only = False
        args.no_correct = False

        try:
            if os.path.isdir(video_path):
                args.url = None
                args.file = None
                args.local = video_path
                print(f"\n--- 处理目录: {video_path} ---")
                _process_local(args)
            elif os.path.isfile(video_path):
                ext = os.path.splitext(video_path)[1].lower()
                if ext in VIDEO_EXTENSIONS:
                    args.url = None
                    args.file = video_path
                    args.local = None
                    print(f"\n--- 处理文件: {video_path} ---")
                    _process_file(args)
                else:
                    print(f"不支持的文件格式: {ext}")
                    print(f"支持格式: {', '.join(sorted(VIDEO_EXTENSIONS))}")
            else:
                print(f"路径既不是文件也不是目录: {video_path}")
        except Exception as e:
            print(f"\n处理出错: {e}")
            print("可以继续输入下一个视频路径")

        print(f"\n{'─'*40}")
        print(f"处理完成，等待下一个视频路径...")
        print(f"{'─'*40}\n")

def interactive_mode(llm, mode, detail_level, bullet_count, force=False):
    """交互式循环模式"""
    print(f"\n{'='*50}")
    print(f"  Video Summarizer 交互模式")
    print(f"  LLM: {llm} | 模式: {mode} | 强制重处理: {'开' if force else '关'}")
    print(f"  输入 help 查看命令，exit 退出")
    print(f"{'='*50}\n")

    profile = None

    while True:
        try:
            user_input = input(">>> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            break

        if not user_input:
            continue

        result = handle_command(user_input, llm, mode, detail_level, bullet_count, force, profile)
        if not result:
            break

        # 从命令中获取可能更新的 llm/mode/force/profile 状态
        parts = user_input.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd == "llm" and arg in ("ollama", "kimi", "deepseek"):
            llm = arg
        elif cmd == "mode" and arg in ("auto", "outline", "timeline", "mapreduce"):
            mode = arg
        elif cmd == "force" and not arg:
            force = not force
        elif cmd == "profile" and arg:
            from pipeline.profiles import load_profile
            if arg.lower() == "auto":
                profile = None
            elif load_profile(arg):
                profile = arg

def main():
    parser = argparse.ArgumentParser(description="Video Summarizer")
    parser.add_argument("--url", type=str, help="Video URL")
    parser.add_argument("--file", type=str, help="Local video file path")
    parser.add_argument("--local", type=str, help="Local video directory path")
    parser.add_argument("--llm", type=str, choices=["ollama", "kimi", "deepseek"], default=MODEL_PROVIDER, help="LLM provider")
    parser.add_argument("--mode", type=str, choices=["auto", "outline", "timeline", "mapreduce"], default=SUMMARY_STYLE, help="Summarization mode")
    parser.add_argument("--profile", type=str, help="强制使用指定分析蓝图（profiles/<slug>.json），跳过自动分类")
    parser.add_argument("--regen-blueprint", action="store_true", help="忽略已有蓝图缓存，重新生成")
    parser.add_argument("--ocr", action="store_true", help="对硬字幕做 OCR，用于核对 ASR 转录（CPU 约 0.9s/帧）")
    parser.add_argument("--detail-level", type=int, default=2, help="Summary detail level (1-5)")
    parser.add_argument("--bullet-count", type=int, default=10, help="Number of bullet points")
    parser.add_argument("--force", action="store_true", help="Force reprocess even if output exists")
    parser.add_argument("--no-correct", action="store_true", help="Skip transcript correction step")
    parser.add_argument("--download-only", action="store_true", help="Only download video, skip transcription and summarization")
    parser.add_argument("--interactive", "-i", action="store_true", help="Interactive mode (keep running after processing)")
    parser.add_argument("--local-loop", action="store_true", help="Local video loop mode (continuously process local video paths)")

    args = parser.parse_args()

    has_input = args.url or args.file or args.local

    if args.local_loop:
        local_loop_mode(args.llm, args.mode, args.detail_level, args.bullet_count, args.force)
        return

    if args.interactive or not has_input:
        interactive_mode(args.llm, args.mode, args.detail_level, args.bullet_count, args.force)
        return

    # 单次命令模式（兼容原有行为）
    single_args = ProcessArgs()
    single_args.llm = args.llm
    single_args.mode = args.mode
    single_args.detail_level = args.detail_level
    single_args.bullet_count = args.bullet_count
    single_args.force = args.force
    single_args.download_only = args.download_only
    single_args.profile = args.profile
    single_args.regen_blueprint = args.regen_blueprint
    single_args.ocr = args.ocr

    if args.local:
        single_args.url = None
        single_args.file = None
        single_args.local = args.local
        _process_local(single_args)
    elif args.url:
        single_args.url = args.url
        single_args.file = None
        single_args.local = None
        _process_url(single_args)
    elif args.file:
        single_args.url = None
        single_args.file = args.file
        single_args.local = None
        _process_file(single_args)

if __name__ == "__main__":
    main()
