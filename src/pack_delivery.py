"""Package exported standalone HTMLs, PDFs, and a UTF-8-BOM catalog CSV into verified ZIP archives."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from export_standalone import load_articles, slim_html  # noqa: E402
    from utils import OUTPUT_DIR  # noqa: E402
except Exception:
    _ROOT = Path(__file__).resolve().parent.parent
    OUTPUT_DIR = _ROOT / "output"
    from export_standalone import load_articles, slim_html  # type: ignore  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def build_catalog_csv(
    csv_path: Path,
    report_items: dict[str, Any],
    manifest_path: Path | None,
) -> Path:
    """Write a UTF-8-BOM CSV index covering all manifest/report entries."""
    rows_source: list[dict[str, str]]
    if manifest_path and manifest_path.exists():
        rows_source = load_articles(manifest_path, None)
    else:
        rows_source = [
            {
                "publish_date": str(v.get("publish_date", "")),
                "raw_date": "",
                "title": str(v.get("title", "")),
                "link": link,
            }
            for link, v in report_items.items()
        ]

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["序号", "发布日期", "标题", "导出状态", "PDF文件名", "HTML文件名", "原文链接", "备注"])
        for idx, art in enumerate(rows_source, start=1):
            link = art["link"].strip()
            rec = report_items.get(link, {})
            status = rec.get("status", "pending")
            if status == "ok":
                cn_status = "已导出"
                pdf_name = Path(rec.get("pdf_path", "")).name
                html_name = Path(rec.get("html_path", "")).name
                remark = ""
            elif status == "deleted":
                cn_status = "原链接已删除/失效"
                pdf_name = ""
                html_name = ""
                remark = "原推文已被发布者删除或临时链接已过期"
            else:
                cn_status = str(status)
                pdf_name = ""
                html_name = ""
                remark = str(rec.get("error", ""))

            writer.writerow([
                idx,
                art.get("publish_date", ""),
                art.get("title", ""),
                cn_status,
                pdf_name,
                html_name,
                link,
                remark,
            ])

    return csv_path


def verify_zip(zpath: Path, expected_count: int) -> None:
    """Verify ZIP integrity via CRC testzip() and exact member count."""
    with zipfile.ZipFile(zpath, "r") as zf:
        bad = zf.testzip()
        names = zf.namelist()
        if bad is not None:
            raise RuntimeError(f"Corrupt ZIP member {bad} in {zpath}")
        if len(names) != expected_count:
            raise RuntimeError(f"Expected {expected_count} members in {zpath}, got {len(names)}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Package exported standalone HTMLs and PDFs into verified ZIP archives with a catalog CSV."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=OUTPUT_DIR / "standalone",
        help="Standalone exporter output directory containing html/, pdf/, and export_report.json.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional JSON/JSONL/TXT manifest to preserve full article ordering and deleted entries in the CSV.",
    )
    parser.add_argument(
        "--dest-dir",
        type=Path,
        default=None,
        help="Destination folder for generated CSV and ZIP files (default: <out-dir>/delivery).",
    )
    parser.add_argument("--prefix", type=str, default="wemp_archive", help="Filename prefix for CSV and ZIP outputs.")
    parser.add_argument(
        "--no-slim",
        action="store_true",
        help="Skip linear-time lossless HTML slimming when writing HTML files into the ZIP.",
    )
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    dest_dir = (args.dest_dir or (out_dir / "delivery")).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    report_path = out_dir / "export_report.json"
    report_items: dict[str, Any] = {}
    if report_path.exists():
        report_items = json.loads(report_path.read_text(encoding="utf-8")).get("items", {})

    pdf_files = sorted((out_dir / "pdf").glob("*.pdf"))
    html_files = sorted((out_dir / "html").glob("*.html"))
    if not pdf_files and not html_files:
        print(f"No PDF or HTML files found under {out_dir}", file=sys.stderr, flush=True)
        return 1

    csv_path = build_catalog_csv(dest_dir / f"{args.prefix}_catalog.csv", report_items, args.manifest)
    print(f"Catalog CSV: {csv_path} ({csv_path.stat().st_size} bytes)", flush=True)

    if pdf_files:
        pdf_zip = dest_dir / f"{args.prefix}_pdf.zip"
        print(f"Building {pdf_zip.name} ({len(pdf_files)} PDFs)...", flush=True)
        with zipfile.ZipFile(pdf_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            zf.write(csv_path, arcname=csv_path.name)
            for p in pdf_files:
                zf.write(p, arcname=f"pdf/{p.name}")
        verify_zip(pdf_zip, len(pdf_files) + 1)
        print(f"Verified {pdf_zip.name}: {pdf_zip.stat().st_size / 1024 / 1024:.2f} MB", flush=True)

    if html_files:
        html_zip = dest_dir / f"{args.prefix}_html.zip"
        print(f"Building {html_zip.name} ({len(html_files)} HTMLs)...", flush=True)
        with zipfile.ZipFile(html_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            zf.write(csv_path, arcname=csv_path.name)
            for idx, h in enumerate(html_files, start=1):
                content = h.read_text(encoding="utf-8")
                if not args.no_slim:
                    content = slim_html(content)
                zf.writestr(f"html/{h.name}", content.encode("utf-8"))
                if idx % 50 == 0 or idx == len(html_files):
                    print(f"  HTML zipped: {idx}/{len(html_files)}", flush=True)
        verify_zip(html_zip, len(html_files) + 1)
        print(f"Verified {html_zip.name}: {html_zip.stat().st_size / 1024 / 1024:.2f} MB", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
