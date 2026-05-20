"""
分页拉取公众号"发表记录"的所有文章元数据。

API: GET mp.weixin.qq.com/cgi-bin/appmsgpublish?sub=list&f=json&ajax=1
响应结构（三层嵌套 JSON 字符串）：
  base_resp.ret == 0
  publish_page (JSON string)
    └─ publish_list[] (每页 20 条 publish 事件)
       └─ publish_info (JSON string)
          ├─ msgid, sent_info.time（发布 Unix 秒）
          └─ appmsg_info[]（一次发布可含多篇文章）
             └─ {appmsgid, itemidx, title, content_url, digest, cover,
                read_num, like_num, is_deleted, ...}

策略：
- 单 worker（社区研究强烈建议；这个 endpoint 高并发触发 200013 会被封）
- 每请求 sleep 3-5 秒
- 自适应停止：发现某页含早于截止的文章 → 处理完该页停止
- ret==200013 → 60 秒回退重试 3 次
- ret in (-3, 200002, 200003) → cookie 失效，立即停并提示重抓
"""
from __future__ import annotations

import json
import random
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import (  # noqa: E402
    STATE_DIR,
    cutoff_timestamp,
    fmt_ts,
    load_settings,
    random_sleep,
    retry,
)

BIZ_INFO_PATH = STATE_DIR / "biz_info.json"
ARTICLES_PATH = STATE_DIR / "articles.jsonl"
ENDPOINT = "https://mp.weixin.qq.com/cgi-bin/appmsgpublish"


def load_biz() -> dict:
    if not BIZ_INFO_PATH.exists():
        raise FileNotFoundError(f"没有 {BIZ_INFO_PATH}，请先填好凭证")
    return json.loads(BIZ_INFO_PATH.read_text(encoding="utf-8"))


@retry(times=3, delay=5, backoff=2)
def fetch_page(begin: int, count: int, biz: dict) -> dict:
    params = {
        "sub": "list",
        "begin": begin,
        "count": count,
        "token": biz["token"],
        "lang": "zh_CN",
        "f": "json",
        "ajax": 1,
    }
    headers = {
        "Cookie": biz["cookie"],
        "User-Agent": biz.get("user_agent", "Mozilla/5.0"),
        "Referer": (
            f"https://mp.weixin.qq.com/cgi-bin/appmsgpublish"
            f"?sub=list&begin={begin}&count={count}&token={biz['token']}&lang=zh_CN"
        ),
        "X-Requested-With": "XMLHttpRequest",
    }
    r = requests.get(ENDPOINT, params=params, headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()


def parse_page(body: dict) -> tuple[list[dict], int, int]:
    """返回 (articles, total_count, this_page_publish_count)。"""
    pub_page = json.loads(body["publish_page"])
    total = pub_page.get("total_count", 0)
    publish_list = pub_page.get("publish_list", [])

    articles: list[dict] = []
    for entry in publish_list:
        info_str = entry.get("publish_info", "{}")
        try:
            info = json.loads(info_str)
        except json.JSONDecodeError:
            continue
        msgid = info.get("msgid")
        sent_time = info.get("sent_info", {}).get("time")
        for art in info.get("appmsg_info", []) or []:
            if art.get("is_deleted"):
                continue
            content_url = art.get("content_url") or ""
            if not content_url:
                continue
            articles.append(
                {
                    "msgid": msgid,
                    "appmsgid": art.get("appmsgid"),
                    "itemidx": art.get("itemidx", 1),
                    "title": (art.get("title") or "").strip(),
                    "content_url": content_url,
                    "create_time": int(sent_time) if sent_time else 0,
                    "create_time_str": fmt_ts(sent_time) if sent_time else "",
                    "digest": art.get("digest", ""),
                    "cover": art.get("cover", ""),
                    "read_num": art.get("read_num", 0),
                    "like_num": art.get("like_num", 0),
                    "share_num": art.get("share_num", 0),
                    "comment_num": art.get("comment_num", 0),
                }
            )
    return articles, total, len(publish_list)


def main() -> list[dict]:
    settings = load_settings()
    biz = load_biz()
    cutoff_ts = cutoff_timestamp()

    cutoff_label = settings.get("cutoff_date") or "全部历史（无截止）"
    print(f"目标：当前登录公众号自己的发表记录（token={biz['token']}）")
    print(f"截止日期（含）: {cutoff_label}（ts={cutoff_ts}）")

    page_size = int(settings.get("page_size", 20))
    begin = 0
    all_articles: list[dict] = []
    seen_urls: set[str] = set()
    page_count = 0
    consecutive_rate_limit = 0

    while True:
        page_count += 1
        print(f"\n[第 {page_count} 页] begin={begin} count={page_size} ...")
        try:
            body = fetch_page(begin, page_size, biz)
        except Exception as e:
            print(f"  [FAIL] 请求异常: {e}")
            break

        ret = body.get("base_resp", {}).get("ret", -1)
        if ret == 200013:
            consecutive_rate_limit += 1
            wait = 60 * consecutive_rate_limit
            print(f"  [LIMIT] ret=200013，休息 {wait} 秒后重试本页...")
            time.sleep(wait)
            if consecutive_rate_limit >= 3:
                print("  [FAIL] 连续 3 次触发限流，建议放弃本次任务，过 30 分钟再来")
                break
            continue
        if ret in (-3, 200002, 200003):
            err = body.get("base_resp", {}).get("err_msg", "")
            print(f"  [FAIL] Cookie/Token 失效 (ret={ret}, {err})")
            print("        → 重新登录 Edge，重抓 cookie 替换 state/biz_info.json")
            break
        if ret != 0:
            print(f"  [FAIL] 接口异常 ret={ret}: {body.get('base_resp')}")
            break

        consecutive_rate_limit = 0
        articles, total, publish_count = parse_page(body)
        if page_count == 1:
            print(f"  公众号总发布事件数: {total}（发表记录页码×10≈{total}）")

        # 去重并过滤
        new_articles = []
        oldest_in_page = None
        for a in articles:
            if a["content_url"] in seen_urls:
                continue
            seen_urls.add(a["content_url"])
            if a["create_time"] >= cutoff_ts:
                new_articles.append(a)
            ts = a["create_time"]
            if oldest_in_page is None or ts < oldest_in_page:
                oldest_in_page = ts

        all_articles.extend(new_articles)
        print(
            f"  本页 {publish_count} 个发布事件，含 {len(articles)} 篇文章"
            f"（入库 {len(new_articles)} 篇）；累计 {len(all_articles)} 篇"
        )
        if oldest_in_page:
            print(f"  本页最旧时间: {fmt_ts(oldest_in_page)}")

        # 终止条件
        if publish_count == 0:
            print("  [OK] 没有更多数据")
            break
        if publish_count < page_size:
            print("  [OK] 本页未满，已是最后一页")
            break
        if oldest_in_page is not None and oldest_in_page < cutoff_ts:
            print(f"  [OK] 已遇到早于截止日期的条目，停止翻页")
            break

        begin += page_size
        sleep_s = random.uniform(
            settings["request_interval_min"],
            settings["request_interval_max"],
        )
        print(f"  下一页前 sleep {sleep_s:.1f} 秒")
        time.sleep(sleep_s)

        if page_count % settings["rest_every_pages"] == 0:
            rest = settings["rest_seconds"]
            print(f"  [REST] 已 {page_count} 页，休息 {rest} 秒")
            time.sleep(rest)

    # 按时间倒序
    all_articles.sort(key=lambda a: a["create_time"], reverse=True)

    with ARTICLES_PATH.open("w", encoding="utf-8") as f:
        for a in all_articles:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")

    print(f"\n[OK] 共抓到 {len(all_articles)} 篇文章")
    print(f"     最新: {fmt_ts(all_articles[0]['create_time']) if all_articles else '-'}")
    print(f"     最旧: {fmt_ts(all_articles[-1]['create_time']) if all_articles else '-'}")
    print(f"     已写入 {ARTICLES_PATH}")
    return all_articles


if __name__ == "__main__":
    main()
