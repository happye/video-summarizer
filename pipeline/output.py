import os

def write_output(summary, mode, meta=None):
    """Write summary to Markdown file

    meta 可选，包含 title / url / genre / slug / llm 等信息，写入文档头部
    """
    print("Writing output to Markdown file...")

    # Import OUTPUT_PATH after setting paths
    from config import OUTPUT_PATH
    print(f"OUTPUT_PATH: {OUTPUT_PATH}")

    # Ensure the directory exists
    output_dir = os.path.dirname(OUTPUT_PATH)
    if not os.path.exists(output_dir):
        os.makedirs(output_dir, exist_ok=True)
        print(f"Created directory: {output_dir}")

    meta = meta or {}
    title = meta.get("title") or "Video Summary"

    header_lines = [f"# {title}", ""]
    info = []
    if meta.get("url"):
        info.append(f"- 来源：{meta['url']}")
    if meta.get("genre"):
        info.append(f"- 类型：{meta['genre']}")
    if meta.get("slug"):
        info.append(f"- 分析蓝图：`{meta['slug']}`")
    if meta.get("llm"):
        info.append(f"- 模型：{meta['llm']}")
    info.append(f"- 摘要模式：{mode}")
    header_lines.extend(info)
    header_lines.append("")

    markdown_content = "\n".join(header_lines) + summary + "\n"

    # Write to file
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        f.write(markdown_content)

    print(f"Output written to {OUTPUT_PATH} successfully!")
