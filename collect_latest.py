"""端到端驱动：从关注列表点进指定公众号主页，并采集其最新一篇文章（MITM 抓全文）。

用法：
    .venv/Scripts/python.exe collect_latest.py [公众号名]

    [公众号名] 缺省为「日本国家旅游局」。

前置：微信客户端已打开且停在「关注」页。脚本会：
  1. 在关注页定位指定公众号卡片并点击进入其主页；
  2. 复用现有采集流水线（create_capture_task_manager + ArticleCaptureService，
     含 MITM 代理、落库）采集最新一篇文章（target_success_count=1）；
  3. 轮询任务状态直到结束，并打印结果与落盘位置。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_ACCOUNT = "日本国家旅游局"


def _current_home_account() -> str:
    """读取当前微信主页的公众号名；不在可读主页时返回空串。"""
    from src.modules.window.wechat_home_reader import WechatHomeReader
    from src.modules.window.wechat_home_window_finder import find_wechat_home_window

    try:
        window = find_wechat_home_window(timeout_seconds=2.0)
        if window is None:
            return ""
        return WechatHomeReader().read(window).account_name
    except Exception:
        return ""


def navigate_to_account(account: str):
    """进入指定公众号主页。若当前已是该主页则跳过；否则从关注页点进。"""
    from src.modules.window.follow_list_reader import click_follow_account

    current = _current_home_account()
    print(f"[1/3] 目标主页: 「{account}」,当前主页: {current!r}")
    if current == account:
        print("      已处于目标主页，跳过导航。")
        from src.modules.window.wechat_home_window_finder import find_wechat_home_window
        return find_wechat_home_window(timeout_seconds=3.0)

    print(f"      在关注页定位并点击进入「{account}」主页 ...")
    window = click_follow_account(account, wait_seconds=25.0)
    print(f"      已进入主页窗口: handle={hex(window.handle)} title={window.title!r}")
    return window


def build_task_manager():
    """加载运行时并装配 CaptureTaskManager。"""
    from src.app.main_orchestrator import load_application_runtime, create_capture_task_manager
    from src.services.runtime.database_init_service import DatabaseInitService

    print("[2/3] 加载应用运行时并初始化数据库 ...")
    runtime = load_application_runtime(project_root=PROJECT_ROOT)
    db_path = DatabaseInitService(project_root=PROJECT_ROOT).initialize(runtime.config)
    manager = create_capture_task_manager(runtime=runtime, db_path=db_path)
    print(f"      数据库: {db_path}")
    print(f"      文章存储根: {runtime.config.storage.article_storage_root}")
    return manager


def start_capture_latest(manager):
    """采集当前打开主页的最新一篇文章，返回初始快照。"""
    from src.domain.enums import TaskStatus
    from src.domain.models import TaskCommand

    print("[3/3] 触发采集最新一篇文章 ...")
    command = TaskCommand(
        target_success_count=1,
        max_attempts=1,
        skip_collected_records=False,
    )
    snapshot = manager.start_capture(command)
    return snapshot, command


def wait_for_completion(manager, snapshot, poll_interval: float = 1.0, timeout: float = 180.0):
    """轮询任务直到结束。"""
    from src.domain.enums import TaskStatus

    terminal = {TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.CANCELLED}
    deadline = time.monotonic() + timeout
    last_status: str | None = None
    while time.monotonic() < deadline:
        snap = manager.get(snapshot.task_id)
        status_name = getattr(snap.status, "value", str(snap.status))
        if status_name != last_status:
            print(f"  >>> 任务状态: {status_name}")
            last_status = status_name
        if snap.status in terminal:
            return snap
        time.sleep(poll_interval)
    print("  >>> 轮询超时，任务仍未结束")
    return manager.get(snapshot.task_id)


def main() -> int:
    account = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ACCOUNT

    output_root = PROJECT_ROOT / ".collected_latest"
    output_root.mkdir(parents=True, exist_ok=True)
    log_path = output_root / f"run_{account}.txt"

    import io

    buffer = io.StringIO()
    _orig_stdout = sys.stdout
    sys.stdout = _Tee(sys.stdout, buffer)
    try:
        navigate_to_account(account)
        manager = build_task_manager()
        snapshot, command = start_capture_latest(manager)
        result = wait_for_completion(manager, snapshot)
    finally:
        sys.stdout = _orig_stdout
        log_path.write_text(buffer.getvalue(), encoding="utf-8")

    from src.domain.enums import TaskStatus

    print(f"\n=== 结果 ===")
    print(f"任务状态: {getattr(result.status, 'value', result.status)}")
    print(f"任务ID: {result.task_id}")

    rt = getattr(result, "runtime_state", None) or {}
    if rt:
        print(f"[runtime] action: {rt.get('currentAction')} | account: {rt.get('accountName')}")
        print(f"[runtime] latestError: {rt.get('latestError')} | errorCount: {rt.get('errorCount')}")
        for rec in (rt.get("articleRecords") or [])[:3]:
            print(f"[runtime] article: {rec.get('taskInfo')} | status: {rec.get('status')}")
            for stage in (rec.get("stages") or [])[:6]:
                print(f"          stage[{stage.get('label')}]: {stage.get('status')} - {stage.get('message')}")

    task_result = getattr(result, "result", None)
    if task_result is not None:
        print(f"error_code: {getattr(task_result, 'error_code', None)}")
        print(f"message: {getattr(task_result, 'message', None)}")
        print(f"status: {getattr(task_result, 'status', None)}")
        summary = getattr(task_result, "data", None)
        if summary is not None:
            print("\n=== ArticleCaptureSummary ===")
            for field in (
                "requested_success_count",
                "success_count",
                "failed_attempt_count",
                "skipped_count",
                "total_attempts",
                "failure_messages",
            ):
                print(f"  {field}: {getattr(summary, field, None)}")
            saved = getattr(summary, "saved_articles", ()) or ()
            print(f"  saved_articles({len(saved)}):")
            for article in saved:
                print("    -", getattr(article, "title", None))
    print(f"日志已写入: {log_path}")
    return 0 if result.status == TaskStatus.SUCCESS else 1


class _Tee:
    """把 print 同时写到日志文件。"""

    def __init__(self, stream, buffer) -> None:
        self._stream = stream
        self._buffer = buffer

    def write(self, data: str) -> int:
        self._stream.write(data)
        self._buffer.write(data)
        return len(data)

    def flush(self) -> None:
        self._stream.flush()
        self._buffer.flush()


if __name__ == "__main__":
    raise SystemExit(main())
