"""采集作业服务的单元测试（不依赖真实微信）。

用假 ``api_factory`` 提供立即返回或抛异常的假 API，验证作业生命周期、
并发冲突、模式分发、异常映射与前端协议字段。

运行：
    .venv/Scripts/python.exe -m unittest tests.test_collection_job_service -v
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.app.collection_api import CollectedArticle, CollectionResult  # noqa: E402
from src.app.collection_job_service import (  # noqa: E402
    CollectionJobConflictError,
    CollectionJobRequest,
    CollectionJobService,
)


def make_result(
    *,
    status: str = "success",
    message: str = "完成",
    account_name: str = "测试公众号",
) -> CollectionResult:
    """构造带一篇已保存文章的最小结果。"""
    return CollectionResult(
        status=status,
        message=message,
        account_name=account_name,
        task_id="task-1",
        requested_count=1,
        success_count=1,
        failed_count=0,
        skipped_count=0,
        saved_articles=(
            CollectedArticle(
                title="示例文章",
                article_id=42,
                archive_dir="storages/a/1",
                detail_path="storages/a/1/article_detail.json",
                html_source="mitm",
            ),
        ),
        failure_messages=(),
    )


class RecordingApi:
    """记录调用参数的假 API，按 ``mode`` 返回预设结果或抛异常。"""

    def __init__(self, result: CollectionResult | None = None, error: Exception | None = None):
        self.calls: list[tuple[str, tuple, dict]] = []
        self._result = result or make_result()
        self._error = error

    def _record(self, method: str, args: tuple, kwargs: dict) -> CollectionResult:
        self.calls.append((method, args, kwargs))
        if self._error is not None:
            raise self._error
        return self._result

    def collect_latest(self, account_name, count=1, **kwargs):
        return self._record("collect_latest", (account_name, count), kwargs)

    def collect_by_title(self, account_name, title_keyword, **kwargs):
        return self._record("collect_by_title", (account_name, title_keyword), kwargs)

    def collect_by_date_range(self, account_name, start_date, end_date, **kwargs):
        return self._record(
            "collect_by_date_range", (account_name, start_date, end_date), kwargs
        )

    def sync_after_date(self, account_name, since_date, **kwargs):
        return self._record("sync_after_date", (account_name, since_date), kwargs)


class BlockingApi(RecordingApi):
    """阻塞到事件放行为止的假 API，用于验证 pending/running 中间态。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.started = threading.Event()
        self.release = threading.Event()

    def _record(self, method: str, args: tuple, kwargs: dict) -> CollectionResult:
        self.started.set()
        self.release.wait(timeout=5.0)
        return super()._record(method, args, kwargs)


def build_service(api: RecordingApi, *, ids: list[str] | None = None) -> CollectionJobService:
    """用固定 id 序列构造服务，便于断言 jobId。"""
    seq = iter(ids or ["job1", "job2", "job3"])
    return CollectionJobService(
        api_factory=lambda: api,
        id_factory=lambda: next(seq),
    )


class CollectionJobServiceTests(unittest.TestCase):
    def test_start_and_finish_success(self) -> None:
        api = RecordingApi()
        service = build_service(api)
        snapshot = service.start(
            CollectionJobRequest(mode="latest", account_name="测试公众号", count=2)
        )
        self.assertEqual(snapshot.status, "pending")
        final = service.wait(snapshot.job_id, timeout_seconds=5.0)
        self.assertEqual(final.status, "success")
        self.assertEqual(final.message, "完成")
        self.assertIsNotNone(final.result)
        self.assertEqual(final.result.success_count, 1)
        self.assertIsNotNone(final.finished_at)

    def test_conflict_when_running(self) -> None:
        api = BlockingApi()
        service = build_service(api)
        first = service.start(
            CollectionJobRequest(mode="latest", account_name="测试公众号")
        )
        try:
            with self.assertRaises(CollectionJobConflictError) as ctx:
                service.start(
                    CollectionJobRequest(mode="latest", account_name="测试公众号")
                )
            self.assertEqual(ctx.exception.owner_job_id, first.job_id)
        finally:
            api.release.set()
            service.wait(first.job_id, timeout_seconds=5.0)

    def test_mode_dispatch_and_parameter_passthrough(self) -> None:
        api = RecordingApi()
        service = build_service(api, ids=["a", "b", "c", "d"])

        latest = service.start(
            CollectionJobRequest(
                mode="latest",
                account_name="账号A",
                count=3,
                search=True,
                collect_comments=True,
            )
        )
        service.wait(latest.job_id, timeout_seconds=5.0)

        title = service.start(
            CollectionJobRequest(
                mode="title",
                account_name="账号A",
                title_keyword="  日本  旅游 ",
                count=0,
                search=False,
                skip_collected_records=True,
            )
        )
        service.wait(title.job_id, timeout_seconds=5.0)

        range_job = service.start(
            CollectionJobRequest(
                mode="range",
                account_name="账号A",
                start_date="2026-01-01",
                end_date="2026-01-31",
            )
        )
        service.wait(range_job.job_id, timeout_seconds=5.0)

        sync_job = service.start(
            CollectionJobRequest(
                mode="sync",
                account_name="账号A",
                since_date="2026-02-01",
                skip_collected_records=True,
            )
        )
        service.wait(sync_job.job_id, timeout_seconds=5.0)

        self.assertEqual(len(api.calls), 4)
        method, args, kwargs = api.calls[0]
        self.assertEqual(method, "collect_latest")
        self.assertEqual(args, ("账号A", 3))
        self.assertTrue(kwargs["search"])
        self.assertTrue(kwargs["collect_comments"])

        method, args, kwargs = api.calls[1]
        self.assertEqual(method, "collect_by_title")
        self.assertEqual(args, ("账号A", "日本 旅游"))
        self.assertEqual(kwargs["count"], 0)
        self.assertFalse(kwargs["search"])
        self.assertTrue(kwargs["skip_collected_records"])

        method, args, _kwargs = api.calls[2]
        self.assertEqual(method, "collect_by_date_range")
        self.assertEqual(args, ("账号A", "2026-01-01", "2026-01-31"))

        method, args, kwargs = api.calls[3]
        self.assertEqual(method, "sync_after_date")
        self.assertEqual(args, ("账号A", "2026-02-01"))
        self.assertTrue(kwargs["skip_collected_records"])

    def test_exception_maps_to_failed(self) -> None:
        api = RecordingApi(error=RuntimeError("模拟导航失败"))
        service = build_service(api)
        snapshot = service.start(
            CollectionJobRequest(mode="latest", account_name="测试公众号")
        )
        final = service.wait(snapshot.job_id, timeout_seconds=5.0)
        self.assertEqual(final.status, "failed")
        self.assertIn("RuntimeError", final.message)
        self.assertIn("模拟导航失败", final.message)

    def test_result_status_cancelled_passthrough(self) -> None:
        api = RecordingApi(result=make_result(status="cancelled", message="上游取消"))
        service = build_service(api)
        snapshot = service.start(
            CollectionJobRequest(mode="latest", account_name="测试公众号")
        )
        final = service.wait(snapshot.job_id, timeout_seconds=5.0)
        self.assertEqual(final.status, "cancelled")

    def test_to_payload_fields(self) -> None:
        api = RecordingApi()
        service = build_service(api)
        snapshot = service.start(
            CollectionJobRequest(
                mode="latest",
                account_name="测试公众号",
                count=1,
                collect_comments=True,
            )
        )
        final = service.wait(snapshot.job_id, timeout_seconds=5.0)
        payload = final.to_payload()
        for key in ("ok", "status", "jobId", "message", "mode", "accountName", "result",
                    "startedAt", "finishedAt"):
            self.assertIn(key, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "latest")
        self.assertEqual(payload["accountName"], "测试公众号")
        result = payload["result"]
        self.assertIsNotNone(result)
        for key in ("requestedCount", "successCount", "failedCount", "skippedCount",
                    "savedArticles", "failureMessages"):
            self.assertIn(key, result)
        article = result["savedArticles"][0]
        self.assertEqual(
            set(article),
            {"title", "articleId", "archiveDir", "detailPath", "htmlSource"},
        )
        self.assertEqual(article["articleId"], 42)

    def test_get_missing_raises_key_error(self) -> None:
        service = build_service(RecordingApi())
        with self.assertRaises(KeyError):
            service.get("不存在")
        with self.assertRaises(KeyError):
            service.wait("不存在", timeout_seconds=0.1)

    def test_stop_marks_cancelled_after_api_returns(self) -> None:
        api = BlockingApi()
        service = build_service(api)
        snapshot = service.start(
            CollectionJobRequest(mode="latest", account_name="测试公众号")
        )
        self.assertTrue(api.started.wait(timeout=5.0))
        self.assertTrue(service.stop(snapshot.job_id))
        api.release.set()
        final = service.wait(snapshot.job_id, timeout_seconds=5.0)
        self.assertEqual(final.status, "cancelled")
        self.assertIn("取消", final.message)
        # 已结束的作业不能再次停止。
        self.assertFalse(service.stop(snapshot.job_id))

    def test_immediate_stop_after_start_marks_cancelled(self) -> None:
        api = BlockingApi()
        service = build_service(api)
        # 启动后立即 stop：无论线程是否已进入采集，最终都应为 cancelled。
        snapshot = service.start(
            CollectionJobRequest(mode="latest", account_name="测试公众号")
        )
        service.stop(snapshot.job_id)
        api.release.set()
        final = service.wait(snapshot.job_id, timeout_seconds=5.0)
        self.assertEqual(final.status, "cancelled")
        self.assertIsNotNone(final.result)
        self.assertEqual(final.result.status, "cancelled")

    def test_current_returns_latest_job(self) -> None:
        api = RecordingApi()
        service = build_service(api)
        self.assertIsNone(service.current())
        snapshot = service.start(
            CollectionJobRequest(mode="latest", account_name="测试公众号")
        )
        service.wait(snapshot.job_id, timeout_seconds=5.0)
        current = service.current()
        self.assertIsNotNone(current)
        self.assertEqual(current.job_id, snapshot.job_id)

    def test_invalid_request_rejected(self) -> None:
        with self.assertRaises(ValueError):
            CollectionJobRequest(mode="unknown", account_name="账号")
        with self.assertRaises(ValueError):
            CollectionJobRequest(mode="latest", account_name="")
        with self.assertRaises(ValueError):
            CollectionJobRequest(mode="title", account_name="账号", title_keyword=" ")
        with self.assertRaises(ValueError):
            CollectionJobRequest(mode="range", account_name="账号", start_date="2026-01-01")
        with self.assertRaises(ValueError):
            CollectionJobRequest(mode="sync", account_name="账号")


if __name__ == "__main__":
    unittest.main()
