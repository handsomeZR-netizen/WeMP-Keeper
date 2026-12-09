"""Standalone single-file HTML + A4 PDF exporter for WeChat Official Account articles.

Supports WeMP-Keeper's ``state/articles.jsonl``, JSON manifests, TXT/TSV link lists,
or a single ``--url``. Forces light mode, Base64-inlines all stylesheets and images
with optional linear-time lossless HTML slimming, and supports ``--headed`` persistent
browser mode so users can manually complete WeChat verification gates when needed.
"""

from __future__ import annotations

import argparse
import base64
import json
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright
from requests.adapters import HTTPAdapter

try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from utils import OUTPUT_DIR, STATE_DIR  # noqa: E402
except Exception:
    _ROOT = Path(__file__).resolve().parent.parent
    STATE_DIR = _ROOT / "state"
    OUTPUT_DIR = _ROOT / "output"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

CHINA_TZ = timezone(timedelta(hours=8))
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)
SHARED_CACHE_MAX_BYTES = 256 * 1024

BOT_CHECK_KEYWORDS = ("环境异常", "完成验证")
DELETED_KEYWORDS = (
    "该内容已被发布者删除",
    "此内容因违规无法查看",
    "此内容发送失败无法查看",
)

CLUTTER_SELECTORS = [
    "#js_pc_qr_code",
    ".qr_code_pc_outer",
    "#js_article_bottom_bar",
    "#js_cmt_area",
    "#content_bottom_area",
    "#js_bottom_ad_area",
    "#js_top_ad_area",
    ".rich_media_tool",
    "#js_tags",
    "#js_pc_weapp_code",
    ".pc_qr_code_area",
    ".wx_follow_context",
    "#js_bar_bottom",
    ".bottom_bar_area",
    ".rich_media_area_extra",
    "#js_like_toast",
    "#js_reward_area",
    "#js_sponsor_ad_area",
    "#js_miniprogram_card_area",
]

PRINT_CSS = """
:root {
  color-scheme: light only !important;
}
@page {
  size: A4;
  margin: 14mm 12mm;
}
* {
  -webkit-print-color-adjust: exact !important;
  print-color-adjust: exact !important;
}
@media screen {
  html, body {
    background-color: #f7f7f7 !important;
    color: #222222;
  }
  #js_article, .rich_media_area_primary_inner {
    max-width: 720px !important;
    margin: 0 auto !important;
    background: #ffffff !important;
  }
}
@media print {
  html, body {
    background: #ffffff !important;
    color: #222222;
    overflow: visible !important;
    height: auto !important;
  }
  #js_article,
  .rich_media_area_primary,
  .rich_media_area_primary_inner,
  .rich_media_wrp {
    max-width: 100% !important;
    width: 100% !important;
    margin: 0 !important;
    padding-left: 0 !important;
    padding-right: 0 !important;
    overflow: visible !important;
    background: #ffffff !important;
  }
}
img, svg {
  max-width: 100% !important;
}
img {
  height: auto !important;
}
img, figure, pre, blockquote, tr {
  break-inside: avoid;
  page-break-inside: avoid;
}
"""

_DATA_IMG_URL_RE = re.compile(r'url\(\s*["\']?data:image/[^)]*\)', re.IGNORECASE)
_PRELOAD_LINK_RE = re.compile(
    r'<link\b[^>\n]{0,1000}\brel=["\'](?:preload|modulepreload|prefetch|dns-prefetch)["\'][^>\n]{0,1000}>',
    re.IGNORECASE,
)


class BotCheckError(RuntimeError):
    """Raised immediately when WeChat presents an anti-bot challenge in headless mode."""


def normalize_url(url: str) -> str:
    """Normalize protocol-relative or http WeChat CDN URLs."""
    u = url.strip()
    if u.startswith("//"):
        u = "https:" + u
    if u.startswith(("http://mmbiz.", "http://wx.qlogo.cn", "http://res.wx.qq.com")):
        u = "https://" + u[len("http://"):]
    return u


def sanitize_title(title: str, max_len: int = 60) -> str:
    """Clean a title into a safe cross-platform filename stem segment."""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(". ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(". ")
    return cleaned or "untitled"


def extract_date_from_text(text: str) -> str:
    """Extract YYYY-MM-DD from publish time text if present."""
    if not text:
        return ""
    m = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def slim_html(html_text: str) -> str:
    """Linear-time lossless HTML slimming (no regex backtracking).

    Removes dead preload/prefetch ``<link>`` tags in ``<head>`` and unused
    ``data:image/*`` UI icon URIs inside ``<style data-inlined-href=...>`` blocks,
    preserving all article images, inline ``style`` backgrounds, and layout rules.
    """
    head_end = html_text.find("</head>")
    if head_end != -1:
        text = _PRELOAD_LINK_RE.sub("", html_text[:head_end]) + html_text[head_end:]
    else:
        text = html_text

    out_parts: list[str] = []
    pos = 0
    marker = "data-inlined-href="
    n = len(text)
    while pos < n:
        idx = text.find("<style", pos)
        if idx == -1:
            out_parts.append(text[pos:])
            break
        gt = text.find(">", idx)
        if gt == -1:
            out_parts.append(text[pos:])
            break
        tag_open = text[idx : gt + 1]
        if marker not in tag_open:
            out_parts.append(text[pos : gt + 1])
            pos = gt + 1
            continue
        close_idx = text.find("</style>", gt + 1)
        if close_idx == -1:
            out_parts.append(text[pos:])
            break
        out_parts.append(text[pos : gt + 1])
        css_body = text[gt + 1 : close_idx]
        if "data:image/" in css_body:
            css_body = _DATA_IMG_URL_RE.sub("none", css_body)
        out_parts.append(css_body)
        out_parts.append("</style>")
        pos = close_idx + len("</style>")

    return "".join(out_parts)


def infer_mime_type(content_type: str, data: bytes, url: str) -> str:
    """Infer a reliable image MIME type from headers, magic bytes, or URL."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/") and ct != "image/":
        return ct
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.lstrip()[:64].lower().startswith((b"<svg", b"<?xml")):
        return "image/svg+xml"
    lower_url = url.lower()
    if "wx_fmt=png" in lower_url or ".png" in lower_url:
        return "image/png"
    if "wx_fmt=gif" in lower_url or ".gif" in lower_url:
        return "image/gif"
    if "wx_fmt=webp" in lower_url or ".webp" in lower_url:
        return "image/webp"
    if "wx_fmt=svg" in lower_url or ".svg" in lower_url:
        return "image/svg+xml"
    return "image/jpeg"


def _item_to_article(item: dict[str, Any]) -> dict[str, str] | None:
    link = str(item.get("link") or item.get("content_url") or "").strip()
    if not link:
        return None
    pub_date = str(item.get("publish_date") or "").strip()
    if not pub_date and item.get("create_time"):
        try:
            pub_date = datetime.fromtimestamp(int(item["create_time"]), CHINA_TZ).strftime("%Y-%m-%d")
        except Exception:
            pub_date = ""
    return {
        "publish_date": pub_date,
        "raw_date": str(item.get("raw_date") or "").strip(),
        "title": str(item.get("title") or "").strip(),
        "link": link,
    }


def load_articles(input_path: Path | None, single_url: str | None) -> list[dict[str, str]]:
    """Load target articles from --url, a JSON/JSONL manifest, or a TXT/TSV link list."""
    if single_url:
        return [{"publish_date": "", "raw_date": "", "title": "", "link": single_url.strip()}]

    assert input_path is not None
    raw = input_path.read_text(encoding="utf-8")
    suffix = input_path.suffix.lower()

    if suffix == ".jsonl":
        articles: list[dict[str, str]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            art = _item_to_article(json.loads(line))
            if art:
                articles.append(art)
        return articles

    if suffix == ".json":
        data = json.loads(raw)
        items = data["articles"] if isinstance(data, dict) else data
        articles = []
        for item in items:
            art = _item_to_article(item)
            if art:
                articles.append(art)
        return articles

    articles = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 3:
            raw_date, title, link = parts[0].strip(), parts[1].strip(), parts[2].strip()
            articles.append(
                {
                    "publish_date": extract_date_from_text(raw_date),
                    "raw_date": raw_date,
                    "title": title,
                    "link": link,
                }
            )
        else:
            m = re.search(r"https?://mp\.weixin\.qq\.com/s\S+", line)
            link = m.group(0) if m else line
            articles.append({"publish_date": "", "raw_date": "", "title": "", "link": link})
    return articles


def load_report(report_path: Path) -> dict[str, Any]:
    """Load existing export_report.json or initialize a new one."""
    if report_path.exists():
        return json.loads(report_path.read_text(encoding="utf-8"))
    return {"updated_at": "", "summary": {}, "items": {}}


def save_report(report_path: Path, report: dict[str, Any]) -> None:
    """Persist export_report.json atomically with updated summary counts."""
    items = report.get("items", {})
    counts = {"ok": 0, "deleted": 0, "failed": 0, "total_recorded": len(items)}
    for entry in items.values():
        status = entry.get("status")
        if status in ("ok", "deleted", "failed"):
            counts[status] += 1
    report["updated_at"] = datetime.now(CHINA_TZ).isoformat(timespec="seconds")
    report["summary"] = counts
    tmp_path = report_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(report_path)


def allocate_stem(base_stem: str, link: str, report_items: dict[str, Any], out_dir: Path) -> str:
    """Allocate a unique filename stem, preserving existing stem for the same link."""
    existing = report_items.get(link)
    if existing and existing.get("stem"):
        return str(existing["stem"])

    used_stems = {
        str(v["stem"])
        for k, v in report_items.items()
        if k != link and v.get("stem")
    }
    candidate = base_stem
    idx = 2
    while (
        candidate in used_stems
        or (out_dir / "html" / f"{candidate}.html").exists()
        or (out_dir / "pdf" / f"{candidate}.pdf").exists()
    ):
        candidate = f"{base_stem}_{idx}"
        idx += 1
    return candidate


def build_http_session() -> requests.Session:
    """Create a reusable HTTP session with pooled connections for stylesheets and images."""
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    sess.mount("http://", adapter)
    sess.mount("https://", adapter)
    sess.headers.update(
        {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://mp.weixin.qq.com/",
        }
    )
    return sess


def get_cached_asset(
    norm_url: str,
    shared_cache: dict[str, tuple[str, bytes] | None],
    article_cache: dict[str, tuple[str, bytes] | None],
    cache_lock: threading.Lock,
) -> tuple[bool, tuple[str, bytes] | None]:
    """Check article_cache then shared_cache for a normalized URL."""
    with cache_lock:
        if norm_url in article_cache:
            return True, article_cache[norm_url]
        if norm_url in shared_cache:
            return True, shared_cache[norm_url]
    return False, None


def fetch_url_bytes(
    url: str,
    shared_cache: dict[str, tuple[str, bytes] | None],
    article_cache: dict[str, tuple[str, bytes] | None],
    cache_lock: threading.Lock,
    session: requests.Session,
) -> tuple[str, bytes] | None:
    """Download URL bytes via pooled requests.Session using shared + per-article caches."""
    norm = normalize_url(url)
    hit, cached = get_cached_asset(norm, shared_cache, article_cache, cache_lock)
    if hit:
        return cached

    result: tuple[str, bytes] | None = None
    try:
        resp = session.get(norm, timeout=8)
        if resp.ok:
            result = (resp.headers.get("content-type", ""), resp.content)
    except Exception:
        result = None

    with cache_lock:
        if result is None:
            shared_cache[norm] = None
        elif "res.wx.qq.com" in norm or len(result[1]) <= SHARED_CACHE_MAX_BYTES:
            shared_cache[norm] = result
        else:
            article_cache[norm] = result
    return result


def fetch_many_bytes(
    urls: list[str],
    shared_cache: dict[str, tuple[str, bytes] | None],
    article_cache: dict[str, tuple[str, bytes] | None],
    cache_lock: threading.Lock,
    session: requests.Session,
    max_workers: int = 10,
) -> None:
    """Fetch uncached normalized URLs concurrently in a bounded thread pool."""
    unique_norms: list[str] = []
    seen: set[str] = set()
    for raw_u in urls:
        norm = normalize_url(raw_u)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        hit, _ = get_cached_asset(norm, shared_cache, article_cache, cache_lock)
        if not hit:
            unique_norms.append(norm)
    if not unique_norms:
        return

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(fetch_url_bytes, norm, shared_cache, article_cache, cache_lock, session): norm
            for norm in unique_norms
        }
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception:
                pass


def inline_stylesheets(
    page: Page,
    shared_cache: dict[str, tuple[str, bytes] | None],
    article_cache: dict[str, tuple[str, bytes] | None],
    cache_lock: threading.Lock,
    session: requests.Session,
) -> None:
    """Replace external <link rel='stylesheet'> tags with inline <style> blocks."""
    links = page.evaluate(
        """() => Array.from(document.querySelectorAll('link[rel~="stylesheet"][href]')).map(el => ({
            href: el.href
        }))"""
    )
    if not links:
        return

    fetch_many_bytes([item["href"] for item in links], shared_cache, article_cache, cache_lock, session)

    replacements: list[dict[str, str]] = []
    url_pattern = re.compile(r'url\(\s*([\'"]?)([^)\'"]+)\1\s*\)', re.IGNORECASE)
    for item in links:
        href = item["href"]
        fetched = fetch_url_bytes(href, shared_cache, article_cache, cache_lock, session)
        if not fetched:
            continue
        _, raw_bytes = fetched
        css_text = raw_bytes.decode("utf-8", errors="replace")

        def _absolutize(match: re.Match[str]) -> str:
            raw_u = match.group(2).strip()
            if raw_u.startswith(("data:", "http://", "https://", "#")):
                return match.group(0)
            return f'url("{urljoin(href, raw_u)}")'

        css_text = url_pattern.sub(_absolutize, css_text)
        replacements.append({"href": href, "css": css_text})

    if replacements:
        page.evaluate(
            """(items) => {
                const map = new Map(items.map(i => [i.href, i.css]));
                document.querySelectorAll('link[rel~="stylesheet"][href]').forEach(el => {
                    const css = map.get(el.href);
                    if (css !== undefined) {
                        const style = document.createElement('style');
                        style.setAttribute('data-inlined-href', el.href);
                        style.textContent = css;
                        el.replaceWith(style);
                    }
                });
            }""",
            replacements,
        )


def collect_and_inline_images(
    page: Page,
    shared_cache: dict[str, tuple[str, bytes] | None],
    article_cache: dict[str, tuple[str, bytes] | None],
    cache_lock: threading.Lock,
    session: requests.Session,
) -> dict[str, int]:
    """Collect all external image URLs across imgs, inline styles, SVGs, and <style> blocks and inline as Base64."""
    raw_urls: list[str] = page.evaluate(
        """() => {
            const urls = new Set();
            const urlRe = /url\\(\\s*['"]?((?:https?:)?\\/\\/[^)'"\\s]+)['"]?\\s*\\)/gi;

            document.querySelectorAll('img').forEach(img => {
                for (const attr of ['src', 'data-src', 'data-original']) {
                    const v = img.getAttribute(attr);
                    if (v && /^(https?:)?\\/\\//i.test(v)) urls.add(v);
                }
            });

            document.querySelectorAll('[style]').forEach(el => {
                const st = el.getAttribute('style') || '';
                let m;
                urlRe.lastIndex = 0;
                while ((m = urlRe.exec(st)) !== null) {
                    urls.add(m[1]);
                }
            });

            document.querySelectorAll('svg image').forEach(el => {
                const h1 = el.getAttribute('href') || el.getAttributeNS('http://www.w3.org/1999/xlink', 'href');
                if (h1 && /^(https?:)?\\/\\//i.test(h1)) urls.add(h1);
            });

            const imgLikeRe = /(mmbiz\\.qpic\\.cn|mmbiz\\.qlogo\\.cn|wx\\.qlogo\\.cn|res\\.wx\\.qq\\.com|\\.(png|jpe?g|gif|webp|svg)(\\?|$)|wx_fmt=)/i;
            document.querySelectorAll('style').forEach(stEl => {
                const txt = stEl.textContent || '';
                let m;
                urlRe.lastIndex = 0;
                while ((m = urlRe.exec(txt)) !== null) {
                    if (imgLikeRe.test(m[1])) urls.add(m[1]);
                }
            });

            return Array.from(urls);
        }"""
    )

    fetch_many_bytes(raw_urls, shared_cache, article_cache, cache_lock, session)

    data_uri_map: dict[str, str] = {}
    failed_count = 0
    for raw_u in raw_urls:
        norm = normalize_url(raw_u)
        _, fetched = get_cached_asset(norm, shared_cache, article_cache, cache_lock)
        if not fetched:
            failed_count += 1
            continue
        ct, data = fetched
        mime = infer_mime_type(ct, data, raw_u)
        b64 = base64.b64encode(data).decode("ascii")
        data_uri = f"data:{mime};base64,{b64}"
        data_uri_map[raw_u] = data_uri
        data_uri_map[norm] = data_uri

    if data_uri_map:
        page.evaluate(
            """(uriMap) => {
                const lookup = (u) => {
                    if (!u) return null;
                    if (uriMap[u]) return uriMap[u];
                    if (u.startsWith('//') && uriMap['https:' + u]) return uriMap['https:' + u];
                    if (u.startsWith('http://') && uriMap['https://' + u.slice(7)]) return uriMap['https://' + u.slice(7)];
                    return null;
                };
                const urlRe = /url\\(\\s*(['"]?)((?:https?:)?\\/\\/[^)'"\\s]+)\\1\\s*\\)/gi;
                const replaceCssUrls = (txt) => txt.replace(urlRe, (full, q, u) => {
                    const dataUri = lookup(u);
                    return dataUri ? `url("${dataUri}")` : full;
                });

                document.querySelectorAll('img').forEach(img => {
                    const candidate = img.getAttribute('src') || img.getAttribute('data-src') || img.getAttribute('data-original');
                    const dataUri = lookup(candidate);
                    if (dataUri) {
                        img.setAttribute('src', dataUri);
                    }
                    img.removeAttribute('data-src');
                    img.removeAttribute('data-original');
                    img.removeAttribute('loading');
                });

                document.querySelectorAll('[style]').forEach(el => {
                    const st = el.getAttribute('style');
                    if (st && st.includes('url(')) {
                        el.setAttribute('style', replaceCssUrls(st));
                    }
                });

                document.querySelectorAll('svg image').forEach(el => {
                    const h = el.getAttribute('href');
                    const dh = lookup(h);
                    if (dh) el.setAttribute('href', dh);
                    const xh = el.getAttributeNS('http://www.w3.org/1999/xlink', 'href');
                    const dxh = lookup(xh);
                    if (dxh) el.setAttributeNS('http://www.w3.org/1999/xlink', 'href', dxh);
                });

                document.querySelectorAll('style').forEach(stEl => {
                    if (stEl.textContent && stEl.textContent.includes('url(')) {
                        stEl.textContent = replaceCssUrls(stEl.textContent);
                    }
                });
            }""",
            data_uri_map,
        )

    return {"total_urls": len(raw_urls), "inlined": len({normalize_url(k) for k in data_uri_map}), "failed": failed_count}


def is_bot_check_page(page: Page, body_text: str) -> bool:
    """Return True if WeChat is currently showing an anti-bot verification gate."""
    return (
        "wappoc_appmsgcaptcha" in page.url
        or all(k in body_text for k in BOT_CHECK_KEYWORDS)
        or "当前环境异常" in body_text
    )


def render_pdf_from_html_offline(pdf_context: BrowserContext, html_path: Path, pdf_path: Path) -> None:
    """Render standard A4 PDF offline from the saved self-contained HTML using headless Chromium."""
    pdf_page = pdf_context.new_page()
    try:
        pdf_page.goto(html_path.as_uri(), wait_until="domcontentloaded", timeout=90000)
        pdf_page.wait_for_timeout(500)
        pdf_page.pdf(
            path=str(pdf_path),
            format="A4",
            print_background=True,
            margin={"top": "14mm", "bottom": "14mm", "left": "12mm", "right": "12mm"},
            prefer_css_page_size=True,
        )
    finally:
        pdf_page.close()


def export_one_article(
    page: Page,
    pdf_context: BrowserContext | None,
    headed: bool,
    do_slim: bool,
    session: requests.Session,
    shared_cache: dict[str, tuple[str, bytes] | None],
    cache_lock: threading.Lock,
    article: dict[str, str],
    out_dir: Path,
    report: dict[str, Any],
    report_path: Path,
) -> dict[str, Any]:
    """Render one article in forced light mode, inline all assets, and save HTML + A4 PDF."""
    link = article["link"]
    article_cache: dict[str, tuple[str, bytes] | None] = {}

    page.goto(link, wait_until="domcontentloaded", timeout=30000)
    try:
        page.wait_for_selector("#img-content, #js_content, #js_image_content", timeout=5000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(500)

    def _read_body_text() -> str:
        try:
            return page.inner_text("body")[:4000]
        except Exception:
            return ""

    body_text = _read_body_text()
    while is_bot_check_page(page, body_text):
        if not headed:
            raise BotCheckError(f"WeChat anti-bot check triggered at {link}")
        print(
            "WAITING_FOR_USER_VERIFICATION: 微信弹出验证，请在打开的浏览器窗口中手动完成验证，完成后按 Enter 继续...",
            flush=True,
        )
        line = sys.stdin.readline()
        if not line:
            raise BotCheckError(f"Stdin closed while waiting for user verification at {link}")
        page.wait_for_timeout(500)
        body_text = _read_body_text()
        if is_bot_check_page(page, body_text):
            page.goto(link, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_selector("#img-content, #js_content, #js_image_content", timeout=5000)
            except PlaywrightTimeoutError:
                pass
            page.wait_for_timeout(500)
            body_text = _read_body_text()

    if any(k in body_text for k in DELETED_KEYWORDS):
        title = article.get("title") or "deleted_article"
        pub_date = article.get("publish_date") or "unknown-date"
        entry = {
            "status": "deleted",
            "title": title,
            "publish_date": pub_date,
            "link": link,
            "error": "Article deleted or unavailable",
        }
        report["items"][link] = entry
        save_report(report_path, report)
        return entry

    # Reveal #js_content and promote lazy-loaded images
    page.evaluate(
        """(fallbackDate) => {
            const jsContent = document.getElementById('js_content');
            if (jsContent) {
                jsContent.style.visibility = 'visible';
                jsContent.style.opacity = '1';
            }
            const imgContent = document.getElementById('js_image_content');
            if (imgContent) {
                imgContent.style.visibility = 'visible';
                imgContent.style.opacity = '1';
            }
            const pubEl = document.getElementById('publish_time');
            if (pubEl && !pubEl.textContent.trim() && fallbackDate) {
                pubEl.textContent = fallbackDate;
            }
            document.querySelectorAll('img').forEach(img => {
                let src = img.getAttribute('data-src') || img.getAttribute('data-original') || img.getAttribute('src') || '';
                if (src.startsWith('//')) src = 'https:' + src;
                if (src.startsWith('http://mmbiz.') || src.startsWith('http://wx.qlogo.cn')) {
                    src = 'https://' + src.slice(7);
                }
                if (src) img.setAttribute('src', src);
                img.removeAttribute('loading');
            });
        }""",
        article.get("publish_date") or article.get("raw_date") or "",
    )

    total_height = page.evaluate("() => document.body.scrollHeight")
    pos = 0
    while pos < total_height:
        pos += 1000
        page.evaluate(f"() => window.scrollTo(0, {pos})")
        page.wait_for_timeout(50)
        total_height = page.evaluate("() => document.body.scrollHeight")
    page.evaluate("() => window.scrollTo(0, 0)")

    try:
        page.wait_for_function(
            """() => Array.from(document.querySelectorAll('img'))
                .filter(img => {
                    const s = img.getAttribute('src') || '';
                    return s.startsWith('http://') || s.startsWith('https://');
                })
                .every(img => img.complete)""",
            timeout=4000,
        )
    except PlaywrightTimeoutError:
        pass

    meta = page.evaluate(
        """() => {
            const t = document.getElementById('activity-name');
            const p = document.getElementById('publish_time');
            return {
                title: t ? t.textContent.trim() : document.title.trim(),
                publishTime: p ? p.textContent.trim() : ''
            };
        }"""
    )

    title = article.get("title") or meta.get("title") or "untitled"
    pub_date = article.get("publish_date") or extract_date_from_text(meta.get("publishTime", "")) or "unknown-date"
    base_stem = f"{pub_date}_{sanitize_title(title)}"
    stem = allocate_stem(base_stem, link, report["items"], out_dir)

    inline_stylesheets(page, shared_cache, article_cache, cache_lock, session)
    img_stats = collect_and_inline_images(page, shared_cache, article_cache, cache_lock, session)

    page.evaluate(
        """({ clutterSelectors, printCss }) => {
            for (const sel of clutterSelectors) {
                document.querySelectorAll(sel).forEach(el => el.remove());
            }
            document.querySelectorAll('script, noscript').forEach(el => el.remove());

            let metaCs = document.querySelector('meta[name="color-scheme"]');
            if (!metaCs) {
                metaCs = document.createElement('meta');
                metaCs.setAttribute('name', 'color-scheme');
                document.head.appendChild(metaCs);
            }
            metaCs.setAttribute('content', 'light only');

            const style = document.createElement('style');
            style.id = 'wx-export-print-style';
            style.textContent = printCss;
            document.head.appendChild(style);
        }""",
        {"clutterSelectors": CLUTTER_SELECTORS, "printCss": PRINT_CSS},
    )
    page.wait_for_timeout(150)

    html_path = out_dir / "html" / f"{stem}.html"
    pdf_path = out_dir / "pdf" / f"{stem}.pdf"
    html_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.parent.mkdir(parents=True, exist_ok=True)

    html_content = "<!DOCTYPE html>\n" + page.content()
    if do_slim:
        html_content = slim_html(html_content)
    html_path.write_text(html_content, encoding="utf-8")

    if headed and pdf_context is not None:
        render_pdf_from_html_offline(pdf_context, html_path, pdf_path)
    else:
        page.pdf(
            path=str(pdf_path),
            format="A4",
            print_background=True,
            margin={"top": "14mm", "bottom": "14mm", "left": "12mm", "right": "12mm"},
            prefer_css_page_size=True,
        )

    entry = {
        "status": "ok",
        "stem": stem,
        "title": title,
        "publish_date": pub_date,
        "link": link,
        "html_path": str(html_path),
        "pdf_path": str(pdf_path),
        "images": img_stats,
    }
    report["items"][link] = entry
    save_report(report_path, report)
    return entry


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export WeChat Official Account articles to self-contained single-file HTML and A4 PDF."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=STATE_DIR / "articles.jsonl",
        help="Path to JSONL (WeMP-Keeper), JSON manifest, or TXT/TSV link list.",
    )
    parser.add_argument("--url", type=str, default=None, help="Export a single WeChat article URL directly.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=OUTPUT_DIR / "standalone",
        help="Output directory (creates html/, pdf/, export_report.json).",
    )
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of articles to process in this run.")
    parser.add_argument("--force", action="store_true", help="Re-export even if already marked ok in export_report.json.")
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Use a visible persistent browser window so cookies persist and verification can be completed manually.",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help="Browser profile directory for --headed mode (default: state/browser_profile).",
    )
    parser.add_argument(
        "--no-slim",
        action="store_true",
        help="Keep dead preload links and unused WeChat UI sprite data URIs inside inlined stylesheets.",
    )
    parser.add_argument("--delay-min", type=float, default=3.0, help="Minimum delay (seconds) between articles.")
    parser.add_argument("--delay-max", type=float, default=6.0, help="Maximum delay (seconds) between articles.")
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "export_report.json"
    report = load_report(report_path)

    articles = load_articles(args.input if not args.url else None, args.url)
    if not articles:
        print("No articles found to export.", flush=True)
        return 1

    pending: list[dict[str, str]] = []
    for art in articles:
        existing = report["items"].get(art["link"])
        if not args.force and existing:
            if existing.get("status") == "deleted":
                continue
            if (
                existing.get("status") == "ok"
                and Path(existing.get("html_path", "")).exists()
                and Path(existing.get("pdf_path", "")).exists()
            ):
                continue
        pending.append(art)

    if args.limit is not None:
        pending = pending[: args.limit]

    print(f"Loaded {len(articles)} total articles; {len(pending)} queued for export.", flush=True)
    if not pending:
        save_report(report_path, report)
        print("Nothing to do (all queued articles already exported).", flush=True)
        return 0

    session = build_http_session()
    shared_cache: dict[str, tuple[str, bytes] | None] = {}
    cache_lock = threading.Lock()

    with sync_playwright() as p:
        browser = None
        pdf_browser = None
        pdf_context = None

        if args.headed:
            profile_dir = (args.profile_dir or (STATE_DIR / "browser_profile")).resolve()
            profile_dir.mkdir(parents=True, exist_ok=True)
            context = p.chromium.launch_persistent_context(
                str(profile_dir),
                headless=False,
                viewport={"width": 1280, "height": 900},
                device_scale_factor=2,
                color_scheme="light",
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                user_agent=DEFAULT_UA,
            )
            pdf_browser = p.chromium.launch(headless=True)
            pdf_context = pdf_browser.new_context(
                viewport={"width": 1280, "height": 900},
                device_scale_factor=2,
                color_scheme="light",
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
            pdf_context.route(
                "**/*",
                lambda route: route.abort()
                if route.request.url.startswith(("http://", "https://"))
                else route.continue_(),
            )
            shared_page = context.pages[0] if context.pages else context.new_page()
        else:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                device_scale_factor=2,
                color_scheme="light",
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                user_agent=DEFAULT_UA,
            )
            shared_page = None

        try:
            for idx, art in enumerate(pending, start=1):
                print(
                    f"[{idx}/{len(pending)}] Exporting: {art.get('publish_date', '')} {art.get('title') or art['link']}",
                    flush=True,
                )
                page = shared_page if args.headed else context.new_page()
                try:
                    res = export_one_article(
                        page,
                        pdf_context,
                        args.headed,
                        not args.no_slim,
                        session,
                        shared_cache,
                        cache_lock,
                        art,
                        out_dir,
                        report,
                        report_path,
                    )
                    print(
                        f"  -> {res['status']}: {res.get('stem', art['link'])} (images={res.get('images', {})})",
                        flush=True,
                    )
                except BotCheckError as exc:
                    print(f"STOPPED: {exc}", file=sys.stderr, flush=True)
                    save_report(report_path, report)
                    return 2
                except Exception as exc:
                    err_entry = {
                        "status": "failed",
                        "title": art.get("title", ""),
                        "publish_date": art.get("publish_date", ""),
                        "link": art["link"],
                        "error": str(exc),
                    }
                    report["items"][art["link"]] = err_entry
                    save_report(report_path, report)
                    print(f"  -> failed: {exc}", file=sys.stderr, flush=True)
                finally:
                    if not args.headed:
                        page.close()

                if idx < len(pending):
                    delay = random.uniform(args.delay_min, max(args.delay_min, args.delay_max))
                    time.sleep(delay)
        finally:
            if pdf_context is not None:
                pdf_context.close()
            if pdf_browser is not None:
                pdf_browser.close()
            context.close()
            if browser is not None:
                browser.close()
            session.close()

    print("Summary:", json.dumps(report["summary"], ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
