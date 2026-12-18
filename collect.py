"""统一采集命令行入口：最新 N 篇 / 指定标题 / 日期范围 / 某日期之后同步。

用法：
    .venv/Scripts/python.exe collect.py latest <账号> [-n N] [--comments] [--search auto|force|off]
    .venv/Scripts/python.exe collect.py title  <账号> <关键词> [--count N] [--comments] [--skip-collected] [--search ...]
    .venv/Scripts/python.exe collect.py range  <账号> --start YYYY-MM-DD --end YYYY-MM-DD [--comments] [--search ...]
    .venv/Scripts/python.exe collect.py sync   <账号> --since YYYY-MM-DD [--comments] [--skip-collected] [--search ...]

前置：微信客户端已打开且停在「搜一搜」搜索页或目标公众号主页（本脚本不负责
打开微信）。导航、采集、等待与结果组装均已下沉到 ``src.app.collection_api``；
本脚本只负责参数解析、运行日志与结果打印。既有的 ``collect_latest.py`` /
``search_and_collect.py`` 作为薄封装继续保留。
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
LOG_DIR = PROJECT_ROOT / ".collected_latest"

# --search 字符串到 API ``search`` 参数的映射（None=自动）。
SEARCH_CHOICES = {"auto": None, "force": True, "off": False}


def configure_page_encoding() -> None:
    """让命令行输出使用 UTF-8，避免中文标题乱码。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def configure_logging(account: str, mode: str) -> Path:
    """配置控制台 + 文件双通道日志，返回日志文件路径。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"collect_{account}_{mode}.log"
    logger = logging.getLogger("awa.collection")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(console)
    logger.addHandler(file_handler)
    return log_path


def print_result(result) -> None:
    """打印统一采集结果摘要。"""
    print("\n=== 结果 ===")
    print(f"任务状态: {result.status}")
    print(f"任务ID: {result.task_id}")
    print(f"公众号: {result.account_name}")
    print(f"message: {result.message}")
    print(f"  requested_count: {result.requested_count}")
    print(f"  success_count: {result.success_count}")
    print(f"  failed_count: {result.failed_count}")
    print(f"  skipped_count: {result.skipped_count}")
    print(f"  saved_articles({len(result.saved_articles)}):")
    for article in result.saved_articles:
        print("    -", article.title)
        print(f"      归档目录: {article.archive_dir}")
    for message in result.failure_messages:
        print(f"  [failure] {message}")


def _add_search_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--search",
        choices=tuple(SEARCH_CHOICES),
        default="auto",
        help="导航策略：auto=已在主页则跳过否则搜索；force=强制搜索；off=不导航（须已在主页）。",
    )


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--comments", action="store_true", help="同时采集评论。")
    _add_search_option(parser)


def build_parser() -> argparse.ArgumentParser:
    """构造 argparse 解析器；四个子命令对应四种采集模式。"""
    parser = argparse.ArgumentParser(
        prog="collect.py",
        description="公众号文章采集统一入口：latest / title / range / sync。",
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    latest = subparsers.add_parser("latest", help="采集最新 N 篇文章。")
    latest.add_argument("account", help="公众号名。")
    latest.add_argument("-n", "--count", type=int, default=1, help="采集篇数（默认 1）。")
    _add_common_options(latest)

    title = subparsers.add_parser("title", help="按标题片段采集指定文章。")
    title.add_argument("account", help="公众号名。")
    title.add_argument("keyword", help="标题关键字。")
    title.add_argument("--count", type=int, default=1, help="匹配文章数量（0=全部，默认 1）。")
    title.add_argument(
        "--skip-collected",
        action="store_true",
        help="跳过已采集过的文章记录。",
    )
    _add_common_options(title)

    range_parser = subparsers.add_parser("range", help="采集指定日期范围（含边界）内的文章。")
    range_parser.add_argument("account", help="公众号名。")
    range_parser.add_argument("--start", required=True, help="起始日期 YYYY-MM-DD。")
    range_parser.add_argument("--end", required=True, help="截止日期 YYYY-MM-DD。")
    _add_common_options(range_parser)

    sync = subparsers.add_parser("sync", help="同步某日期（含当天）之后发布的所有文章。")
    sync.add_argument("account", help="公众号名。")
    sync.add_argument("--since", required=True, help="起始日期 YYYY-MM-DD（含当天）。")
    sync.add_argument(
        "--skip-collected",
        action="store_true",
        help="跳过已采集过的文章记录。",
    )
    _add_common_options(sync)

    return parser


def _collect(api, args) -> object:
    """按子命令分派到 ``ArticleCollectionApi`` 对应方法。"""
    search = SEARCH_CHOICES[args.search]
    if args.mode == "latest":
        return api.collect_latest(
            args.account,
            args.count,
            search=search,
            collect_comments=args.comments,
        )
    if args.mode == "title":
        return api.collect_by_title(
            args.account,
            args.keyword,
            count=args.count,
            search=search,
            collect_comments=args.comments,
            skip_collected_records=args.skip_collected,
        )
    if args.mode == "range":
        return api.collect_by_date_range(
            args.account,
            args.start,
            args.end,
            search=search,
            collect_comments=args.comments,
        )
    return api.sync_after_date(
        args.account,
        args.since,
        search=search,
        collect_comments=args.comments,
        skip_collected_records=args.skip_collected,
    )


def main(argv: list[str] | None = None) -> int:
    configure_page_encoding()
    parser = build_parser()
    args = parser.parse_args(argv)

    log_path = configure_logging(args.account, args.mode)
    logger = logging.getLogger("awa.collection")

    from src.app.collection_api import ArticleCollectionApi

    try:
        result = _collect(ArticleCollectionApi(project_root=PROJECT_ROOT), args)
    except Exception as exc:  # noqa: BLE001 - CLI 层统一打印失败原因
        logger.error("采集失败：%s: %s", type(exc).__name__, exc)
        print(f"日志已写入: {log_path}")
        return 1
    print_result(result)
    print(f"日志已写入: {log_path}")
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
