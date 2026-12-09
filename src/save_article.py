"""
Playwright 实时渲染，一次加载同时产出 HTML + PDF（二者都来自真实渲染，保证一致）。

为什么要这样：微信文章正文容器 #js_content 默认 visibility:hidden，靠 JS 显示；
且图片/部分内容由 JS 注入。直接抓原始 HTML 会格式错乱/空白。必须用真实浏览器渲染。

每篇流程：
  goto(实时URL) → 自动滚动触发懒加载 → 强制 visible
  → PDF（page.pdf 从实时页面，最高保真）
  → HTML（page.content 渲染后 DOM；图片下载到本地、外部 CSS 内联、删 script → 离线可看）

输出：
  output/html/<dir>/index.html + images/
  output/pdf/<dir>.pdf
断点续传：html 和 pdf 都存在则跳过。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import HTML_DIR, PDF_DIR, STATE_DIR, article_dir_name, load_settings  # noqa: E402

ARTICLES_PATH = STATE_DIR / "articles.jsonl"
PROGRESS_PATH = STATE_DIR / "progress.json"

MAX_WORKERS = int(load_settings().get("save_workers", 3))
NAV_TIMEOUT_MS = 60_000

AUTOSCROLL_JS = """async () => {
  await new Promise(res => {
    let total = 0; const step = 700;
    const timer = setInterval(() => {
      window.scrollBy(0, step); total += step;
      if (total >= document.body.scrollHeight) { clearInterval(timer); res(); }
    }, 80);
  });
}"""

FORCE_VISIBLE_JS = """() => {
  document.querySelectorAll('*').forEach(el => {
    const s = el.getAttribute('style') || '';
    if (s.includes('visibility') || s.includes('opacity')) {
      el.style.visibility = 'visible'; el.style.opacity = '1';
    }
  });
  const c = document.querySelector('#js_content');
  if (c) { c.style.visibility = 'visible'; c.style.opacity = '1'; }
  return c ? { text_len: c.innerText.length, img: c.querySelectorAll('img').length } : null;
}"""

PDF_MARGIN = {"top": "15mm", "bottom": "15mm", "left": "12mm", "right": "12mm"}


def load_progress() -> dict:
    if PROGRESS_PATH.exists():
        try:
            return json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"completed": [], "failed": []}


def save_progress(p: dict) -> None:
    PROGRESS_PATH.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")


def _img_ext(url: str) -> str:
    m = re.search(r"wx_fmt=(\w+)", url)
    if m:
        return "." + m.group(1).split("?")[0]
    tail = url.split("?")[0].split("/")[-1]
    if "." in tail:
        ext = "." + tail.rsplit(".", 1)[-1][:5]
        if re.fullmatch(r"\.\w{2,5}", ext):
            return ext
    return ".jpg"


async def _download(req_ctx, url: str) -> bytes | None:
    try:
        resp = await req_ctx.get(url, timeout=20000)
        if resp.ok:
            return await resp.body()
    except Exception:
        return None
    return None


async def build_offline_html(page, out_dir: Path, article: dict) -> None:
    """从渲染后的 DOM 生成离线 HTML：图片本地化 + 外部 CSS 内联 + 删 script。"""
    html = await page.content()
    soup = BeautifulSoup(html, "lxml")
    req = page.context.request
    img_dir = out_dir / "images"

    # 1) 删除 script / 无用标签（内容已渲染可见，不再需要 JS）
    for tag in soup.find_all(["script", "noscript"]):
        tag.decompose()

    # 2) 内联外部 CSS
    for link in soup.find_all("link", rel="stylesheet"):
        href = link.get("href") or ""
        if href.startswith("//"):
            href = "https:" + href
        if not href.startswith("http"):
            continue
        data = await _download(req, href)
        if data:
            style = soup.new_tag("style")
            style.string = data.decode("utf-8", errors="ignore")
            link.replace_with(style)

    # 3) 图片本地化
    img_dir.mkdir(parents=True, exist_ok=True)
    seen: dict[str, str] = {}
    counter = 0
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        if not src or src.startswith("data:"):
            continue
        if src.startswith("//"):
            src = "https:" + src
        if not src.startswith("http"):
            continue
        if src in seen:
            img["src"] = seen[src]
            if "data-src" in img.attrs:
                del img.attrs["data-src"]
            continue
        data = await _download(req, src)
        if not data:
            continue
        fname = f"img_{counter:04d}{_img_ext(src)}"
        (img_dir / fname).write_bytes(data)
        rel = f"images/{fname}"
        seen[src] = rel
        img["src"] = rel
        if "data-src" in img.attrs:
            del img.attrs["data-src"]
        counter += 1

    # 4) 强制 #js_content 可见（双保险，针对离线打开）
    fix = soup.new_tag("style")
    fix.string = (
        "#js_content{visibility:visible!important;opacity:1!important;}"
        "img{max-width:100%!important;height:auto!important;}"
    )
    if soup.head:
        soup.head.append(fix)

    (out_dir / "index.html").write_text(str(soup), encoding="utf-8")


async def process_article(page, article: dict) -> str:
    url = article["content_url"]
    dir_name = article_dir_name(article)
    out_dir = HTML_DIR / dir_name
    html_path = out_dir / "index.html"
    pdf_path = PDF_DIR / f"{dir_name}.pdf"

    if (
        html_path.exists() and html_path.stat().st_size > 2000
        and pdf_path.exists() and pdf_path.stat().st_size > 2000
    ):
        return "skip"

    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        await page.goto(url, wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
    except Exception:
        await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    await page.evaluate(AUTOSCROLL_JS)
    await page.wait_for_timeout(1000)
    await page.evaluate(FORCE_VISIBLE_JS)

    # PDF 从实时页面（最高保真）
    await page.emulate_media(media="screen")
    await page.pdf(
        path=str(pdf_path),
        format="A4",
        print_background=True,
        margin=PDF_MARGIN,
    )

    # HTML 离线版
    await build_offline_html(page, out_dir, article)
    return "ok"


async def worker(name, browser, queue, lock, progress, stats, total):
    page = await browser.new_page(viewport={"width": 900, "height": 1200}, color_scheme="light")
    while True:
        try:
            idx, article = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        short = (article.get("title") or "")[:38]
        try:
            status = await process_article(page, article)
            if status == "ok":
                async with lock:
                    progress.setdefault("completed", []).append(article["content_url"])
                    stats["ok"] += 1
                    if stats["ok"] % 5 == 0:
                        save_progress(progress)
                pdf_kb = (PDF_DIR / f"{article_dir_name(article)}.pdf").stat().st_size // 1024
                print(f"[{idx}/{total}] [{name}] OK {pdf_kb:>4}KB | {short}")
            else:
                stats["skip"] += 1
                print(f"[{idx}/{total}] [{name}] SKIP        | {short}")
        except Exception as e:
            async with lock:
                progress.setdefault("failed", []).append(article["content_url"])
                stats["fail"] += 1
            print(f"[{idx}/{total}] [{name}] FAIL        | {short} | {str(e)[:50]}")
        queue.task_done()
    await page.close()


async def amain(limit: int | None = None) -> None:
    if not ARTICLES_PATH.exists():
        raise FileNotFoundError(f"找不到 {ARTICLES_PATH}，请先跑 fetch_list.py")
    articles = [json.loads(l) for l in ARTICLES_PATH.open(encoding="utf-8")]
    if limit:
        articles = articles[:limit]

    progress = load_progress()
    done = set(progress.get("completed", []))

    queue: asyncio.Queue = asyncio.Queue()
    pending = 0
    for i, art in enumerate(articles, 1):
        dir_name = article_dir_name(art)
        html_ok = (HTML_DIR / dir_name / "index.html").exists()
        pdf_ok = (PDF_DIR / f"{dir_name}.pdf").exists()
        if art["content_url"] in done and html_ok and pdf_ok:
            continue
        queue.put_nowait((i, art))
        pending += 1

    print(f"待处理: {pending} / {len(articles)} 篇（并发 {MAX_WORKERS}）")
    if pending == 0:
        print("[OK] 全部已完成")
        return

    stats = {"ok": 0, "skip": 0, "fail": 0}
    lock = asyncio.Lock()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            tasks = [
                asyncio.create_task(
                    worker(f"W{i}", browser, queue, lock, progress, stats, pending)
                )
                for i in range(MAX_WORKERS)
            ]
            await asyncio.gather(*tasks)
        finally:
            await browser.close()
    save_progress(progress)
    print(f"\n[OK] 完成: 成功 {stats['ok']}, 跳过 {stats['skip']}, 失败 {stats['fail']}")


def main() -> None:
    global MAX_WORKERS
    limit = None
    for a in sys.argv[1:]:
        if a.startswith("--limit="):
            limit = int(a.split("=", 1)[1])
        elif a.startswith("--workers="):
            MAX_WORKERS = int(a.split("=", 1)[1])
    asyncio.run(amain(limit))


if __name__ == "__main__":
    main()
