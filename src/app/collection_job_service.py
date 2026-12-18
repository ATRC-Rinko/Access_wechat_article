"""采集作业服务：把阻塞式 ``ArticleCollectionApi`` 调用包装成后台作业。

HTTP 层与界面只通过本服务启动/查询/停止采集，不直接触碰导航与采集细节：

- 同一进程内只允许一个采集作业运行（微信前台只能被一个流程接管）；
- 作业在 daemon 线程中串行调用 ``ArticleCollectionApi.collect_*``；
- 服务惰性创建并复用同一个 ``ArticleCollectionApi``，避免重复装配运行时；
- 快照以不可变 dataclass 保存，``to_payload`` 输出前端协议（camelCase）。

关于取消：``ArticleCollectionApi.collect`` 内部同步驱动 UIA 导航与任务轮询，
没有中途强停入口。``stop`` 只能记录取消请求；导航与采集一旦开始便不可中断，
作业线程会在本次 ``collect_*`` 返回后把结果标记为 ``cancelled`` 并附说明。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
from threading import Event, RLock, Thread
from typing import Any, Callable
from uuid import uuid4

from src.app.collection_api import ArticleCollectionApi, CollectionResult


_LOGGER_NAME = "awa.collection"

# 支持的采集模式与作业状态常量。
COLLECTION_MODES = ("latest", "title", "range", "sync")
COLLECTION_STATUSES = ("pending", "running", "success", "failed", "cancelled")
_TERMINAL_STATUSES = frozenset({"success", "failed", "cancelled"})


class CollectionJobConflictError(RuntimeError):
    """同一时间已有一个采集作业在运行。"""

    def __init__(self, owner_job_id: str) -> None:
        super().__init__(f"采集作业正在运行：{owner_job_id}")
        self.owner_job_id = owner_job_id


@dataclass(frozen=True, slots=True)
class CollectionJobRequest:
    """一次采集作业的入参；与 ``ArticleCollectionApi`` 的四种模式一一对应。"""

    mode: str
    account_name: str
    count: int = 1
    title_keyword: str = ""
    start_date: str | None = None
    end_date: str | None = None
    since_date: str | None = None
    search: bool | None = None
    collect_comments: bool = False
    skip_collected_records: bool = False

    def __post_init__(self) -> None:
        mode = str(self.mode or "").strip().lower()
        if mode not in COLLECTION_MODES:
            raise ValueError(f"不支持的采集模式：{self.mode!r}")
        object.__setattr__(self, "mode", mode)
        account = str(self.account_name or "").strip()
        if not account:
            raise ValueError("公众号名不能为空")
        object.__setattr__(self, "account_name", account)
        if self.search not in (None, True, False):
            raise ValueError("search 只接受 None/True/False")

        count = int(self.count)
        object.__setattr__(self, "count", count)
        if mode == "latest" and count < 1:
            raise ValueError("最新文章篇数必须大于等于 1")
        if mode == "title":
            keyword = " ".join(str(self.title_keyword or "").split())
            if not keyword:
                raise ValueError("标题关键字不能为空")
            if count < 0:
                raise ValueError("匹配文章数量不能小于 0")
            object.__setattr__(self, "title_keyword", keyword)
        if mode == "range":
            if not (self.start_date and self.end_date):
                raise ValueError("日期范围必须同时提供 start_date 与 end_date")
            object.__setattr__(self, "start_date", str(self.start_date))
            object.__setattr__(self, "end_date", str(self.end_date))
        if mode == "sync":
            if not self.since_date:
                raise ValueError("同步模式必须提供 since_date")
            object.__setattr__(self, "since_date", str(self.since_date))


@dataclass(frozen=True, slots=True)
class CollectionJobSnapshot:
    """采集作业的只读快照；``status`` 取值见 ``COLLECTION_STATUSES``。"""

    job_id: str
    status: str
    message: str
    request: CollectionJobRequest
    result: CollectionResult | None
    started_at: str
    finished_at: str | None = None

    def to_payload(self) -> dict[str, Any]:
        """转换成前端协议；结果对象展开为 camelCase。"""
        payload: dict[str, Any] = {
            "ok": self.status not in {"failed"},
            "status": self.status,
            "jobId": self.job_id,
            "message": self.message,
            "mode": self.request.mode,
            "accountName": self.request.account_name,
            "result": _result_payload(self.result),
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
        }
        return payload


def _result_payload(result: CollectionResult | None) -> dict[str, Any] | None:
    """把 ``CollectionResult`` 展开为 camelCase；无结果时返回 None。"""
    if result is None:
        return None
    return {
        "status": result.status,
        "message": result.message,
        "accountName": result.account_name,
        "taskId": result.task_id,
        "requestedCount": result.requested_count,
        "successCount": result.success_count,
        "failedCount": result.failed_count,
        "skippedCount": result.skipped_count,
        "savedArticles": [
            {
                "title": item.title,
                "articleId": item.article_id,
                "archiveDir": item.archive_dir,
                "detailPath": item.detail_path,
                "htmlSource": item.html_source,
            }
            for item in result.saved_articles
        ],
        "failureMessages": list(result.failure_messages),
    }


@dataclass(slots=True)
class _ManagedCollectionJob:
    """服务内部的可变作业记录；对外只暴露 ``CollectionJobSnapshot``。"""

    job_id: str
    request: CollectionJobRequest
    status: str
    message: str
    started_at: datetime
    cancel_token: Event
    result: CollectionResult | None = None
    finished_at: datetime | None = None
    thread: Thread | None = None


class CollectionJobService:
    """串行执行采集作业的后台服务；一次只允许一个作业运行。"""

    def __init__(
        self,
        *,
        api_factory: Callable[[], ArticleCollectionApi] | None = None,
        now: Callable[[], datetime] = datetime.now,
        id_factory: Callable[[], str] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._api_factory = api_factory or (lambda: ArticleCollectionApi())
        self._now = now
        self._id_factory = id_factory or (lambda: uuid4().hex)
        self._logger = logger or logging.getLogger(_LOGGER_NAME)
        self._lock = RLock()
        self._jobs: dict[str, _ManagedCollectionJob] = {}
        self._active_job_id: str | None = None
        self._last_job_id: str | None = None
        # 惰性创建并复用同一个 API 实例；同一进程只跑一个作业，无需并发保护。
        self._api: ArticleCollectionApi | None = None

    # ------------------------------------------------------------------ 生命周期
    def start(self, request: CollectionJobRequest) -> CollectionJobSnapshot:
        """启动后台采集作业；已有运行中作业时抛 ``CollectionJobConflictError``。"""
        if not isinstance(request, CollectionJobRequest):
            raise TypeError("request 必须是 CollectionJobRequest")
        with self._lock:
            if self._active_job_id is not None:
                active = self._jobs.get(self._active_job_id)
                if active is not None and active.status not in _TERMINAL_STATUSES:
                    raise CollectionJobConflictError(active.job_id)
            job_id = f"collect-{self._id_factory()}"
            job = _ManagedCollectionJob(
                job_id=job_id,
                request=request,
                status="pending",
                message="采集作业已排队，等待启动。",
                started_at=self._now(),
                cancel_token=Event(),
            )
            self._jobs[job_id] = job
            self._active_job_id = job_id
            self._last_job_id = job_id
            thread = Thread(
                target=self._run,
                args=(job,),
                name=f"awa-collection-{job_id}",
                daemon=True,
            )
            job.thread = thread
            initial = self._snapshot(job)
            thread.start()
            return initial

    def stop(self, job_id: str | None = None) -> bool:
        """记录取消请求；无法中断已经开始的导航/采集，详见模块文档。"""
        with self._lock:
            selected_id = job_id or self._active_job_id
            job = self._jobs.get(selected_id or "")
            if job is None:
                return False
            if job.status in _TERMINAL_STATUSES:
                return False
            job.cancel_token.set()
            if job.status == "pending":
                # 尚未进入采集，线程会在调用 API 前直接标记取消。
                job.message = "已记录取消请求（作业尚未开始采集）。"
            else:
                job.message = "已记录取消请求；本次导航/采集结束后生效。"
            return True

    def get(self, job_id: str) -> CollectionJobSnapshot:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"采集作业不存在：{job_id}")
            return self._snapshot(job)

    def current(self) -> CollectionJobSnapshot | None:
        """返回当前作业；没有运行中作业时回退到最近一次作业。"""
        with self._lock:
            selected_id = self._active_job_id or self._last_job_id
            if selected_id is None:
                return None
            job = self._jobs.get(selected_id)
            return None if job is None else self._snapshot(job)

    def wait(
        self,
        job_id: str,
        timeout_seconds: float | None = None,
    ) -> CollectionJobSnapshot:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"采集作业不存在：{job_id}")
            thread = job.thread
        if thread is not None:
            thread.join(timeout_seconds)
        return self.get(job_id)

    # ------------------------------------------------------------------ 内部
    def _run(self, job: _ManagedCollectionJob) -> None:
        try:
            with self._lock:
                job.status = "running"
                job.message = "正在导航并采集。"
            if job.cancel_token.is_set():
                self._finish_cancelled(job, "作业在开始前已取消。")
                return

            result = self._dispatch(job.request)
            self._finish_with_result(job, result)
        except Exception as exc:  # noqa: BLE001 - 统一映射为 failed 快照
            message = f"采集作业异常：{type(exc).__name__}: {exc}"
            self._logger.error(message)
            with self._lock:
                job.status = "failed"
                job.message = message
        finally:
            with self._lock:
                if job.finished_at is None:
                    job.finished_at = self._now()
                if self._active_job_id == job.job_id:
                    self._active_job_id = None

    def _finish_with_result(
        self,
        job: _ManagedCollectionJob,
        result: CollectionResult,
    ) -> None:
        # API 自身返回 cancelled（例如上游任务被取消）时原样沿用；
        # 否则若本地已记录取消请求，则把作业标记为 cancelled 并说明。
        status = str(result.status)
        message = str(result.message or "")
        if status != "cancelled" and job.cancel_token.is_set():
            status = "cancelled"
            message = f"{message}（取消请求已记录；本次采集已结束）".strip()
        with self._lock:
            job.result = result
            job.status = status
            job.message = message

    def _finish_cancelled(self, job: _ManagedCollectionJob, message: str) -> None:
        with self._lock:
            job.status = "cancelled"
            job.message = message
            job.result = CollectionResult(
                status="cancelled",
                message=message,
                account_name=job.request.account_name,
                task_id="",
                requested_count=0,
                success_count=0,
                failed_count=0,
                skipped_count=0,
                saved_articles=(),
                failure_messages=(),
            )

    def _dispatch(self, request: CollectionJobRequest) -> CollectionResult:
        """按模式调用 ``ArticleCollectionApi`` 的对应方法，原样透传参数。"""
        api = self._ensure_api()
        kwargs = {
            "search": request.search,
            "collect_comments": request.collect_comments,
        }
        if request.mode == "latest":
            return api.collect_latest(
                request.account_name,
                request.count,
                **kwargs,
            )
        if request.mode == "title":
            return api.collect_by_title(
                request.account_name,
                request.title_keyword,
                count=request.count,
                skip_collected_records=request.skip_collected_records,
                **kwargs,
            )
        if request.mode == "range":
            return api.collect_by_date_range(
                request.account_name,
                str(request.start_date),
                str(request.end_date),
                **kwargs,
            )
        # sync
        return api.sync_after_date(
            request.account_name,
            str(request.since_date),
            skip_collected_records=request.skip_collected_records,
            **kwargs,
        )

    def _ensure_api(self) -> ArticleCollectionApi:
        with self._lock:
            if self._api is None:
                self._api = self._api_factory()
            return self._api

    def _snapshot(self, job: _ManagedCollectionJob) -> CollectionJobSnapshot:
        return CollectionJobSnapshot(
            job_id=job.job_id,
            status=job.status,
            message=job.message,
            request=job.request,
            result=job.result,
            started_at=job.started_at.isoformat(timespec="seconds"),
            finished_at=(
                job.finished_at.isoformat(timespec="seconds")
                if job.finished_at is not None
                else None
            ),
        )


__all__ = [
    "COLLECTION_MODES",
    "CollectionJobConflictError",
    "CollectionJobRequest",
    "CollectionJobService",
    "CollectionJobSnapshot",
]
