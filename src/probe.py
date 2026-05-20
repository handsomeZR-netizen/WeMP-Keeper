"""
探针：验证 mp.weixin.qq.com/cgi-bin/appmsgpublish 接口的真实响应结构。

执行：
    python src/probe.py

输出：
    state/probe_response.json   — 两次请求（begin=0, begin=20）的完整响应

我（Claude）会读这个文件来确认真实字段名后再写 fetch_list.py 的解析逻辑。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import STATE_DIR  # noqa: E402

BIZ_INFO_PATH = STATE_DIR / "biz_info.json"
PROBE_OUTPUT = STATE_DIR / "probe_response.json"
ENDPOINT = "https://mp.weixin.qq.com/cgi-bin/appmsgpublish"


def load_biz() -> dict:
    if not BIZ_INFO_PATH.exists():
        print(f"❌ 找不到 {BIZ_INFO_PATH}")
        print(
            "请按 state/biz_info.template.json 复制并填入 token / cookie / user_agent 三个值"
        )
        sys.exit(1)
    return json.loads(BIZ_INFO_PATH.read_text(encoding="utf-8"))


def fetch(begin: int, biz: dict) -> dict:
    params = {
        "sub": "list",
        "begin": begin,
        "count": 20,
        "token": biz["token"],
        "lang": "zh_CN",
        "f": "json",
        "ajax": 1,
    }
    headers = {
        "Cookie": biz["cookie"],
        "User-Agent": biz.get(
            "user_agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        ),
        "Referer": "https://mp.weixin.qq.com/",
        "X-Requested-With": "XMLHttpRequest",
    }
    print(f"\n--- 请求 begin={begin} ---")
    r = requests.get(ENDPOINT, params=params, headers=headers, timeout=30)
    print(f"HTTP {r.status_code}")
    print(f"Content-Type: {r.headers.get('content-type', '<none>')}")
    print(f"Response 前 400 字符:\n{r.text[:400]}")

    info: dict = {
        "request_url": r.url,
        "http_status": r.status_code,
        "content_type": r.headers.get("content-type", ""),
        "response_length": len(r.text),
    }
    try:
        data = r.json()
        info["json_parsed"] = True
        info["json_top_keys"] = list(data.keys()) if isinstance(data, dict) else None
        info["json_body"] = data
        print(f"[OK] JSON 顶层 keys: {info['json_top_keys']}")
        # 直接告警鉴权问题，方便用户看
        if isinstance(data, dict) and data.get("base_resp", {}).get("ret") != 0:
            print(f"[WARN] base_resp 异常: {data.get('base_resp')}")
    except Exception as e:
        info["json_parsed"] = False
        info["json_parse_error"] = str(e)
        info["raw_text_first_5000"] = r.text[:5000]
        print(f"[WARN] JSON 解析失败: {e}（已保留前 5000 字原文）")
    return info


def main() -> None:
    biz = load_biz()
    print(f"使用 token={biz['token'][:10]}... 探针...")

    results: dict = {}
    for i, begin in enumerate([0, 20]):
        if i > 0:
            print("（间隔 4 秒避免限流）")
            time.sleep(4)
        results[f"begin_{begin}"] = fetch(begin, biz)

    PROBE_OUTPUT.write_text(
        json.dumps(results, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n[OK] 完整响应已写入：{PROBE_OUTPUT}")
    print("请告诉 Claude，我会读这个文件再决定下一步如何写解析逻辑。")


if __name__ == "__main__":
    main()
