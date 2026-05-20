"""
生成最终的 Excel 索引：output/index.xlsx
- 只含两列：标题、发布时间（YYYY-MM-DD HH:MM）
- 按发布时间倒序
- 标题列加超链接指向本地 PDF
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import OUTPUT_DIR, PDF_DIR, STATE_DIR, article_dir_name  # noqa: E402

ARTICLES_PATH = STATE_DIR / "articles.jsonl"
FINAL_XLSX = OUTPUT_DIR / "index.xlsx"


def main() -> None:
    if not ARTICLES_PATH.exists():
        raise FileNotFoundError(f"找不到 {ARTICLES_PATH}")

    articles = [json.loads(l) for l in ARTICLES_PATH.open(encoding="utf-8")]
    articles.sort(key=lambda a: a["create_time"], reverse=True)

    rows = []
    pdf_paths = []
    for a in articles:
        title = a.get("title", "")
        ts = a.get("create_time", 0)
        time_str = dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
        rows.append({"标题": title, "发布时间": time_str})
        pdf_file = PDF_DIR / f"{article_dir_name(a)}.pdf"
        pdf_paths.append(pdf_file if pdf_file.exists() else None)

    df = pd.DataFrame(rows)

    with pd.ExcelWriter(FINAL_XLSX, engine="xlsxwriter") as writer:
        df.to_excel(writer, sheet_name="文章索引", index=False)
        wb = writer.book
        ws = writer.sheets["文章索引"]

        header_fmt = wb.add_format(
            {"bold": True, "bg_color": "#D9E1F2", "align": "left", "valign": "vcenter"}
        )
        ws.set_row(0, 22, header_fmt)
        # 重写表头让格式生效
        for col_idx, name in enumerate(df.columns):
            ws.write(0, col_idx, name, header_fmt)

        ws.set_column("A:A", 60)
        ws.set_column("B:B", 18)
        ws.freeze_panes(1, 0)

        link_fmt = wb.add_format({"color": "blue", "underline": 1})
        for i, (title, pdf_path) in enumerate(zip(df["标题"], pdf_paths)):
            if pdf_path:
                try:
                    rel = pdf_path.resolve().relative_to(OUTPUT_DIR.resolve())
                    ws.write_url(i + 1, 0, f"external:{rel}", link_fmt, title)
                except Exception:
                    pass

    print(f"[OK] 已生成 {FINAL_XLSX}（{len(rows)} 篇，2025-06-01 之后倒序排列）")


if __name__ == "__main__":
    main()
