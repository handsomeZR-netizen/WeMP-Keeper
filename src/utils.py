"""通用工具：路径常量、文件名清洗、重试、限流。"""
from __future__ import annotations

import datetime as _dt
import functools
import json
import random
import re
import sys
import time
from pathlib import Path

# Windows 控制台默认 GBK，存不下 emoji 和部分中文。强制 UTF-8。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
STATE_DIR = PROJECT_ROOT / "state"
OUTPUT_DIR = PROJECT_ROOT / "output"
HTML_DIR = OUTPUT_DIR / "html"
PDF_DIR = OUTPUT_DIR / "pdf"
LOGS_DIR = PROJECT_ROOT / "logs"

for _d in (CONFIG_DIR, STATE_DIR, OUTPUT_DIR, HTML_DIR, PDF_DIR, LOGS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

SETTINGS_PATH = CONFIG_DIR / "settings.json"
_DEFAULTS = {
    "cutoff_date": "",          # 空字符串 = 抓取全部历史；填 "2025-06-01" 只抓该日(含)之后
    "page_size": 20,            # 列表接口每页条数，最大 20
    "request_interval_min": 3,  # 列表翻页最小间隔（秒）
    "request_interval_max": 6,  # 列表翻页最大间隔（秒）
    "rest_every_pages": 10,     # 每翻 N 页长休息一次
    "rest_seconds": 30,         # 长休息秒数
    "save_workers": 3,          # HTML+PDF 渲染并发数（2-3 稳；过高触发风控）
}


def load_settings() -> dict:
    if SETTINGS_PATH.exists():
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        merged = {**_DEFAULTS, **data}
        return merged
    return dict(_DEFAULTS)


def cutoff_timestamp() -> int:
    """返回截止日期的 Unix 秒；cutoff_date 为空则返回 0（即抓取全部历史）。"""
    s = load_settings()
    cd = s.get("cutoff_date") or ""
    if not cd.strip():
        return 0
    return int(_dt.datetime.fromisoformat(cd).timestamp())


_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe_filename(name: str, max_len: int = 60) -> str:
    cleaned = _INVALID_FILENAME_CHARS.sub("_", name or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.rstrip(". ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned or "untitled"


def random_sleep(low: float | None = None, high: float | None = None) -> None:
    s = load_settings()
    lo = low if low is not None else s["request_interval_min"]
    hi = high if high is not None else s["request_interval_max"]
    time.sleep(random.uniform(lo, hi))


def retry(times: int = 3, delay: float = 2.0, backoff: float = 2.0):
    def deco(fn):
        @functools.wraps(fn)
        def wrap(*a, **kw):
            d = delay
            last: Exception | None = None
            for i in range(times):
                try:
                    return fn(*a, **kw)
                except Exception as e:
                    last = e
                    print(f"  [retry] {fn.__name__} 第{i+1}/{times}次失败: {e}; {d:.0f}s 后重试")
                    time.sleep(d)
                    d *= backoff
            assert last is not None
            raise last
        return wrap
    return deco


def fmt_ts(ts: int, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return _dt.datetime.fromtimestamp(int(ts)).strftime(fmt)


def now_log_path() -> Path:
    return LOGS_DIR / _dt.datetime.now().strftime("run_%Y%m%d_%H%M%S.log")


def article_dir_name(article: dict) -> str:
    """每篇文章的标准目录名：<YYYY-MM-DD>_<safe_title_40>_<aid尾6位>。"""
    date_str = _dt.datetime.fromtimestamp(article["create_time"]).strftime("%Y-%m-%d")
    title_safe = safe_filename(article.get("title", ""), 40)
    aid = str(article.get("appmsgid", ""))[-6:]
    parts = [date_str, title_safe]
    if aid:
        parts.append(aid)
    return "_".join(parts)
