"""命令行薄封装：从搜一搜搜索页搜索公众号 → 进入主页 → 采集最新一篇 → 回搜索页。

用法：
    .venv/Scripts/python.exe search_and_collect.py <公众号名>

    [公众号名] 缺省为「日本国家旅游局」。

前置：微信客户端已打开且停在「搜一搜」搜索页（本脚本不负责打开搜索页）。
搜索、导航、采集、等待与回退逻辑均已下沉到 ``src.app.collection_api``，本脚本
只负责参数解析、运行日志与结果打印。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_ACCOUNT = "日本国家旅游局"
LOG_DIR = PROJECT_ROOT / ".collected_latest"


def configure_page_encoding() -> None:
    """让命令行输出使用 UTF-8，避免中文标题乱码。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def configure_logging(account: str) -> Path:
    """配置控制台 + 文件双通道日志，返回日志文件路径。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"search_{account}.txt"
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


def main() -> int:
    configure_page_encoding()
    from src.app.collection_api import ArticleCollectionApi

    account = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ACCOUNT

    log_path = configure_logging(account)
    logger = logging.getLogger("awa.collection")
    try:
        result = ArticleCollectionApi(project_root=PROJECT_ROOT).collect_latest(
            account, 1, search=True
        )
    except Exception as exc:  # noqa: BLE001 - CLI 层统一打印失败原因
        logger.error("采集失败：%s: %s", type(exc).__name__, exc)
        print(f"日志已写入: {log_path}")
        return 1
    print_result(result)
    print(f"日志已写入: {log_path}")
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
