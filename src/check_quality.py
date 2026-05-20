"""质检：扫描所有文章，找出反爬验证页 / 缺失 / 异常产物。

可靠信号（验证页特征）：
  - PDF 缺失或 < 40KB（验证页 PDF 约 29KB）
  - HTML 的 images/ 文件夹为空（验证页无正文图片）
  - HTML 全文含验证页标记
最终对每个嫌疑再做一次全文读取确认。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import HTML_DIR, PDF_DIR, STATE_DIR, article_dir_name  # noqa: E402

MARKERS = ["环境异常", "完成验证后即可继续访问", "去验证"]
ARTICLES_PATH = STATE_DIR / "articles.jsonl"
PDF_MIN = 40_000


def is_verify_html(html: Path) -> bool:
    try:
        txt = html.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return False
    return any(m in txt for m in MARKERS)


def main() -> None:
    articles = [json.loads(l) for l in ARTICLES_PATH.open(encoding="utf-8")]
    bad = []  # (article, reason)

    for art in articles:
        dir_name = article_dir_name(art)
        html = HTML_DIR / dir_name / "index.html"
        img_dir = HTML_DIR / dir_name / "images"
        pdf = PDF_DIR / f"{dir_name}.pdf"

        reasons = []
        if not html.exists():
            reasons.append("缺HTML")
        if not pdf.exists():
            reasons.append("缺PDF")
        elif pdf.stat().st_size < PDF_MIN:
            reasons.append(f"PDF小({pdf.stat().st_size//1024}KB)")

        img_count = len(list(img_dir.glob("*"))) if img_dir.exists() else 0
        if img_count == 0:
            reasons.append("0图片")

        # 嫌疑则全文确认验证页
        if reasons and html.exists() and is_verify_html(html):
            reasons.append("验证页确认")

        if reasons:
            bad.append((art, reasons))

    print(f"总文章: {len(articles)}")
    print(f"有问题: {len(bad)}")
    for art, reasons in bad:
        print(f"  [{','.join(reasons)}] {art['create_time_str']} | {art['title'][:40]}")

    bad_urls = sorted({a["content_url"] for a, _ in bad})
    out = STATE_DIR / "need_redo.json"
    out.write_text(json.dumps(bad_urls, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n需重抓 {len(bad_urls)} 篇 → {out}")


if __name__ == "__main__":
    main()
