"""把自备的可选中文字的规则 PDF 按物理页存到本机，供批量查条和可选 OCR 共用。"""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "data" / "rules.json"
DEMO = ROOT / "examples" / "practice.txt"


def is_reference_page(text):
    """依据多条点线页码或修订摘要标题识别辅助页。只作排序提示，不排除命中。"""
    return ("修订摘要" in text[:100] or
            len(re.findall(r"[.．…]{4,}\s*(?:[0-9]+|[IVX]+)", text)) >= 3)


def clean_page(text):
    """合并被排版拆开的中文词，保留标题、数字和段落边界，避免 1 和 2 拼成 12。"""
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def read_pages(demo=False, raw=False):
    """练习材料只在显式选择时使用，防止缺少正式索引时无提示地查到练习内容。"""
    if demo:
        return {1: DEMO.read_text(encoding="utf-8")}
    if not INDEX.is_file():
        raise SystemExit("尚未导入规则。把规则 PDF 拖到「开始.cmd」，或运行 python rulebook.py 规则.pdf。")
    try:
        pages = json.loads(INDEX.read_text(encoding="utf-8"))["pages"]
        if not isinstance(pages, list) or not pages or not all(isinstance(s, str) for s in pages):
            raise ValueError
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise SystemExit("规则索引不可读，请重新导入 PDF。") from exc
    return {i: page if raw else clean_page(page) for i, page in enumerate(pages, 1)}


def import_book(source, target=INDEX):
    """先解析完整本书，成功后再原子替换索引。保留空页，确保 PDF 页码始终对得上。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise SystemExit("缺少 pypdf。请用「开始.cmd」导入，或在当前环境运行 python -m pip install -r requirements.txt。")
    if source.suffix.lower() != ".pdf" or not source.is_file():
        raise ValueError("请选择存在的 PDF 文件。")
    reader = PdfReader(source)
    pages = []
    for page in reader.pages:
        raw = page.extract_text() or ""
        # 部分公式字体只有半个 UTF-16 代理字符，明确标出缺字，避免写盘失败或误读。
        pages.append(re.sub(r"[\ud800-\udfff]", "�", raw).strip())
    if not any(len(p.strip()) > 20 for p in pages):
        raise ValueError("未提取到可检索正文，请换用可选中文字的 PDF。")
    stamp = hashlib.sha256(source.read_bytes()).hexdigest()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"sha256": stamp, "pages": pages}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return len(pages), stamp, sum("�" in p for p in pages)


def main():
    """命令行导入入口。只输出页数和校验信息，不把原始 PDF 路径写入索引。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path, help="本地规则 PDF 文件")
    args = parser.parse_args()
    try:
        count, sha, incomplete = import_book(args.pdf)
    except Exception as exc:
        raise SystemExit(f"导入失败，未更新索引。{exc}") from exc
    print(f"导入完成，共 {count} 页，SHA-256 前 12 位 {sha[:12]}。")
    if count != 229:
        print("已按实际页数索引。章节标签适用于特定规则版式，请以原文为准。")
    if incomplete:
        print(f"{incomplete} 页存在无法提取的字符，公式、图表和上下标请以原 PDF 为准。")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
