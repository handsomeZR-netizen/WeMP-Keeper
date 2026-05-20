"""
凭证抓取器：打开浏览器登录公众号后台，自动提取 token + 完整 cookie 存入 state/biz_info.json。

关键点：Playwright 的 context.cookies() 工作在浏览器协议层，能拿到 HttpOnly cookie
（slave_sid / slave_user / data_ticket 等鉴权 cookie），这是 JS 的 document.cookie 做不到的。
所以这一步全自动，无需手动在 F12 里复制。

用法：
    python src/login.py

流程：弹出浏览器 → 用管理员微信扫码登录 → 脚本自动检测登录成功并保存凭证。
默认优先用系统 Edge，没有则用 Playwright 自带 Chromium。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import STATE_DIR  # noqa: E402

BIZ_INFO_PATH = STATE_DIR / "biz_info.json"
LOGIN_URL = "https://mp.weixin.qq.com"


async def grab() -> dict | None:
    async with async_playwright() as p:
        # 优先用系统 Edge（用户更熟悉），失败则回退到自带 Chromium
        browser = None
        for channel in ("msedge", "chrome", None):
            try:
                if channel:
                    browser = await p.chromium.launch(headless=False, channel=channel)
                else:
                    browser = await p.chromium.launch(headless=False)
                break
            except Exception:
                continue
        if browser is None:
            print("[FAIL] 无法启动浏览器")
            return None

        context = await browser.new_context()
        page = await context.new_page()
        await page.goto(LOGIN_URL, timeout=60_000)

        print("\n=== 请在弹出的浏览器里用管理员微信【扫码登录】公众号后台 ===")
        print("脚本会自动检测登录成功，请稍候……\n")
        try:
            await page.wait_for_url("**/cgi-bin/home*", timeout=300_000)
        except Exception:
            print("[FAIL] 等待登录超时（5 分钟）。请重试 python src/login.py")
            await browser.close()
            return None

        token = parse_qs(urlparse(page.url).query).get("token", [""])[0]
        if not token:
            print(f"[FAIL] 登录后未能从 URL 解析 token：{page.url}")
            await browser.close()
            return None

        cookies = await context.cookies()
        cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        ua = await page.evaluate("navigator.userAgent")
        await browser.close()

        biz_info = {"token": token, "cookie": cookie_str, "user_agent": ua}
        BIZ_INFO_PATH.write_text(
            json.dumps(biz_info, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        has_auth = "slave_sid" in cookie_str or "slave_user" in cookie_str
        print(f"[OK] 凭证已保存到 {BIZ_INFO_PATH}")
        print(f"     token={token}")
        print(f"     cookie 长度={len(cookie_str)}，含鉴权cookie={'是' if has_auth else '否(可能登录未完成)'}")
        return biz_info


def main() -> None:
    info = asyncio.run(grab())
    sys.exit(0 if info else 1)


if __name__ == "__main__":
    main()
