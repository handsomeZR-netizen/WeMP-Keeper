"""
主编排：依次跑 fetch_list → save_article（HTML+PDF 二合一） → build_excel。
每个模块自身支持断点续传，所以重跑 main.py 是幂等的。

用法：
    python src/main.py                # 跑全流程
    python src/main.py --skip-list    # 跳过列表抓取（用现有 articles.jsonl）
    python src/main.py --only=list    # 只拉文章列表
    python src/main.py --only=save    # 只渲染 HTML+PDF
    python src/main.py --only=excel   # 只生成 Excel
"""
from __future__ import annotations

import argparse
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_excel  # noqa: E402
import fetch_list  # noqa: E402
import save_article  # noqa: E402
from utils import STATE_DIR  # noqa: E402

ARTICLES_PATH = STATE_DIR / "articles.jsonl"
BIZ_INFO_PATH = STATE_DIR / "biz_info.json"


def check_prereq() -> None:
    if not BIZ_INFO_PATH.exists():
        print(f"[FAIL] 缺少 {BIZ_INFO_PATH}")
        print("       请按 state/biz_info.template.json 填入 token / cookie / user_agent")
        sys.exit(1)


def run_step(name: str, fn) -> None:
    print("\n" + "=" * 70)
    print(f">>> {name}")
    print("=" * 70)
    t0 = time.time()
    try:
        fn()
    except KeyboardInterrupt:
        print(f"\n[INTERRUPT] 用户中断 {name}")
        sys.exit(130)
    except Exception as e:
        print(f"\n[FAIL] {name} 异常: {e}")
        traceback.print_exc()
        sys.exit(1)
    print(f"[DONE] {name} 耗时 {time.time() - t0:.1f}s")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-list", action="store_true")
    parser.add_argument("--only", choices=["list", "save", "excel"], default=None)
    args = parser.parse_args()

    check_prereq()

    if args.only:
        steps = {
            "list": ("拉文章列表", fetch_list.main),
            "save": ("渲染 HTML+PDF", save_article.main),
            "excel": ("生成 Excel 索引", build_excel.main),
        }
        name, fn = steps[args.only]
        run_step(name, fn)
        return

    if not args.skip_list:
        run_step("Phase 1: 拉文章列表（appmsgpublish）", fetch_list.main)
    else:
        print("[SKIP] 跳过 Phase 1（--skip-list）")
        if not ARTICLES_PATH.exists():
            print(f"[FAIL] 但 {ARTICLES_PATH} 不存在")
            sys.exit(1)

    run_step("Phase 2: 实时渲染 HTML+PDF（Playwright × 3）", save_article.main)
    run_step("Phase 3: 生成 Excel 索引", build_excel.main)

    print("\n" + "=" * 70)
    print("[ALL DONE] 全部完成！查看 output/ 目录")
    print("=" * 70)


if __name__ == "__main__":
    main()
