"""可复用的公众号文章采集编程接口。

本模块把两个临时脚本（``collect_latest.py`` / ``search_and_collect.py``）中的
导航、采集、等待与回退逻辑下沉为正式接口，供命令行脚本、后端服务和自动化
测试共同复用：

- ``ArticleCollectionApi``：类门面，支持「最新 N 篇」「指定文章」「日期范围」
  「某日期之后（含当天）同步」四种采集模式；
- ``CollectedArticle`` / ``CollectionResult``：与界面无关的统一结果对象；
- ``WechatSearchNavigator``：从搜一搜搜索页进入账号主页、采集后回退搜索页；
- 模块级 ``collect_latest`` 等便捷函数。

采集主链仍复用 ``src.app.main_orchestrator`` 装配的 ``CaptureTaskManager`` 与
``ArticleCaptureService``（含 MITM 代理、落库）。本模块只负责「先导航到目标
公众号主页，再触发采集任务，最后按需回退到搜索页」，不改动采集业务细节。
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

from src.domain.enums import TaskStatus
from src.domain.models import TaskCommand


# 遍历全部文章时使用的全局尝试预算上限，与开发后端保持一致。
TRAVERSE_ALL_MAX_ATTEMPTS = 1000
# 单篇文章的额外重试次数；配合 2 倍全局预算，避免单篇失败就中断整个任务。
DEFAULT_ARTICLE_RETRY_COUNT = 1
# 采集完毕回到搜索页的等待上限（秒）。
RETURN_TO_SEARCH_TIMEOUT_SECONDS = 6.0
# 点击账号卡片后进入主页的等待上限（秒）。
ENTER_HOME_TIMEOUT_SECONDS = 20.0
# 等待搜索结果账号卡片的时长（秒）。
ACCOUNT_CARD_TIMEOUT_SECONDS = 12.0

_LOGGER_NAME = "awa.collection"


class CollectionNavigationError(RuntimeError):
    """无法按预期导航到目标公众号主页（微信不在可读的搜索页/主页）。"""


@dataclass(frozen=True, slots=True)
class CollectedArticle:
    """一篇成功落库的文章在统一结果中的摘要。"""

    title: str
    article_id: int | None
    archive_dir: str
    detail_path: str
    html_source: str


@dataclass(frozen=True, slots=True)
class CollectionResult:
    """一次采集任务的统一结果；状态取值 ``success``/``failed``/``cancelled``。"""

    status: str
    message: str
    account_name: str
    task_id: str
    requested_count: int
    success_count: int
    failed_count: int
    skipped_count: int
    saved_articles: tuple[CollectedArticle, ...]
    failure_messages: tuple[str, ...]


class WechatSearchNavigator:
    """微信搜一搜页面与公众号主页之间的导航实现。

    依赖以函数形式注入，便于在单元测试中完全脱离真实微信 UIA：

    - ``home_account_reader``：读取当前公众号主页账号名，不可读时返回空串；
    - ``document_name_reader``：读取当前内嵌浏览器 Document 名称；
    - ``sleep`` / ``monotonic``：时间推进函数，便于测试替换。
    """

    def __init__(
        self,
        *,
        home_account_reader: Callable[[], str] | None = None,
        document_name_reader: Callable[[], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
        search_ready_timeout_seconds: float = 6.0,
        enter_home_timeout_seconds: float = ENTER_HOME_TIMEOUT_SECONDS,
        account_card_timeout_seconds: float = ACCOUNT_CARD_TIMEOUT_SECONDS,
    ) -> None:
        self._home_account_reader = home_account_reader or _default_home_account
        self._document_name_reader = document_name_reader or _default_document_name
        self._sleep = sleep
        self._monotonic = monotonic
        self._logger = logger or logging.getLogger(_LOGGER_NAME)
        self._search_ready_timeout_seconds = max(0.0, float(search_ready_timeout_seconds))
        self._enter_home_timeout_seconds = max(0.0, float(enter_home_timeout_seconds))
        self._account_card_timeout_seconds = max(0.0, float(account_card_timeout_seconds))

    # ------------------------------------------------------------------ 读取
    def read_home_account(self) -> str:
        """读取当前公众号主页账号名；搜索页/聊天页等不可读页面返回空串。"""
        try:
            value = self._home_account_reader()
        except Exception:
            return ""
        return str(value or "").strip()

    def read_document_name(self) -> str:
        """读取当前内嵌浏览器 Document 名称；不可读时返回空串。"""
        try:
            value = self._document_name_reader()
        except Exception:
            return ""
        return str(value or "").strip()

    def is_on_search_page(self) -> bool:
        """当前是否停留在「搜一搜」搜索页。"""
        return self.read_document_name().endswith("搜一搜")

    # ------------------------------------------------------------------ 导航
    def ensure_home_page(self, account: str, search: bool | None) -> bool:
        """确保微信停留在目标公众号主页，返回本次是否使用了搜索导航。

        - ``search is False``：不导航，不在目标主页时抛出 ``CollectionNavigationError``；
        - ``search is None``：已在目标主页则跳过，否则走搜索流程；
        - ``search is True``：强制走搜索流程（即使已在目标主页也会重新搜索）。
        """
        target = str(account or "").strip()
        if not target:
            raise ValueError("公众号名不能为空")

        if search is False:
            current = self.read_home_account()
            if current == target:
                self._logger.info("已处于「%s」主页，跳过导航。", target)
                return False
            raise CollectionNavigationError(
                f"当前不在「{target}」主页（当前：{current or '未知页面'}），"
                "且 search=False 不允许自动导航"
            )

        if search is None and self.read_home_account() == target:
            self._logger.info("已处于「%s」主页，跳过导航。", target)
            return False

        self._search_and_open_account(target)
        return True

    def _ensure_on_search_page(self) -> None:
        """确保微信回到可读的搜一搜搜索页；必要时用真实 Ctrl+W 关闭主页标签。"""
        if self.is_on_search_page():
            return
        document_name = self.read_document_name()
        # 当前停在某个可读的公众号主页时，Ctrl+W 关闭该标签即可回到搜索页。
        if self.read_home_account():
            self._logger.info(
                "当前停在公众号主页，发送 Ctrl+W 回到搜索页（Document=%r）...",
                document_name,
            )
            self._send_ctrl_w()
            if self._wait_for_search_page():
                return
        raise CollectionNavigationError(
            f"微信当前不在「搜一搜」搜索页（Document={document_name!r}），"
            "无法自动搜索公众号，请先将微信停留在搜索页"
        )

    def _search_and_open_account(self, account: str) -> None:
        """在搜索页搜索公众号并点击账号卡片进入其主页。"""
        from src.modules.window import search_page_reader as sp
        from src.modules.window.wechat_home_window_finder import find_wechat_home_window

        self._ensure_on_search_page()
        window = sp.wait_search_document(timeout_seconds=self._search_ready_timeout_seconds)
        self._logger.info("搜索页就绪，Document=%r", self.read_document_name())

        search_input = sp.find_search_input(window.control)
        if search_input is None:
            raise CollectionNavigationError(
                "未找到搜索输入框，请确认微信停留在可读的搜一搜页面"
            )
        self._logger.info("输入搜索词：%r", account)
        self._fill_search_input(search_input, account)
        try:
            sp.click_search_button(window.control)
        except Exception as exc:  # noqa: BLE001 - 搜索按钮读取同样可能瞬时失败
            raise CollectionNavigationError(f"点击搜索按钮失败：{exc}") from exc

        def _root() -> Any:
            latest = find_wechat_home_window(timeout_seconds=1.0)
            return latest.control if latest is not None else None

        self._logger.info("等待账号结果卡片 ...")
        card = self._wait_account_card(sp, _root, account)
        card_name = " ".join(str(getattr(card, "Name", "") or "").split())
        self._logger.info("命中账号卡片：%r", card_name[:40])
        click_error: Exception | None = None
        try:
            sp.click_account_card(card)
        except Exception as exc:  # noqa: BLE001 - UIA 点击常报瞬时 COM 错误，但点击已生效
            click_error = exc
            self._logger.warning("账号卡片点击返回异常（继续等待主页）：%s", exc)

        self._logger.info("等待进入「%s」主页 ...", account)
        deadline = self._monotonic() + self._enter_home_timeout_seconds
        while self._monotonic() < deadline:
            if self.read_home_account() == account:
                self._logger.info("已进入「%s」主页。", account)
                return
            self._sleep(0.5)
        if click_error is not None:
            raise CollectionNavigationError(
                f"点击账号卡片失败且未进入「{account}」主页：{click_error}"
            ) from click_error
        raise CollectionNavigationError(f"点击账号卡片后未进入「{account}」主页")

    def _wait_account_card(self, sp: Any, root_getter: Callable[[], Any], account: str) -> Any:
        """等待账号卡片，容忍 UIA 树刷新时读取属性抛出的瞬时 COMError。

        ``search_page_reader.wait_account_card`` 只保护了 ``root_getter``，
        遍历控件树时仍可能因 Chromium 重绘抛 COMError。这里沿用其超时语义，
        把 COMError 视为「本帧未命中」继续轮询。
        """
        deadline = self._monotonic() + self._account_card_timeout_seconds
        last_error: Exception | None = None
        while self._monotonic() <= deadline:
            try:
                root = root_getter()
            except Exception:
                root = None
            if root is not None:
                try:
                    card = sp.find_account_result_card(root, account)
                except Exception as exc:  # noqa: BLE001 - 树刷新导致的瞬时错误
                    last_error = exc
                    card = None
                if card is not None:
                    return card
            self._sleep(0.5)
        detail = f"（最近错误：{last_error}）" if last_error is not None else ""
        raise CollectionNavigationError(
            f"搜索结果未出现公众号：{account}{detail}"
        )

    def _fill_search_input(self, search_input: Any, account: str, *, attempts: int = 3) -> None:
        """输入搜索词并校验结果。

        ``set_search_text`` 依赖 Ctrl+A 清空旧内容，在 4.x 偶发失效会把新词
        追加到旧词之后（如「日本国家旅游局日本国家旅游局」），导致搜不到账号。
        这里输入后回读输入框文本，未完全匹配时重试，避免带着错误关键词搜索。
        """
        from src.modules.window import search_page_reader as sp

        for attempt in range(1, attempts + 1):
            sp.set_search_text(search_input, account)
            current = _read_edit_value(search_input)
            if current is None or current == account:
                return
            if attempt < attempts:
                self._logger.warning(
                    "搜索框内容异常（%r），第 %d 次重试清空", current, attempt
                )
        raise CollectionNavigationError(
            f"无法清空搜索框，当前内容为 {_read_edit_value(search_input)!r}"
        )

    def return_to_search_page(self) -> bool:
        """采集完成后关闭账号主页标签，回到搜一搜搜索页。

        采集链路采完已用 Ctrl+W 关闭文章标签并回到账号主页；这里再发一次
        Ctrl+W 关闭账号主页标签，回到打开它的搜索页（不退回聊天主界面）。
        """
        if self.is_on_search_page():
            self._logger.info("已在搜索页，无需回退。")
            return True
        try:
            self._send_ctrl_w()
        except CollectionNavigationError as exc:
            self._logger.warning("回退搜索页失败：%s", exc)
            return False
        if self._wait_for_search_page():
            self._logger.info("已回到搜索页，Document=%r", self.read_document_name())
            return True
        self._logger.warning(
            "回退超时，当前 Document=%r", self.read_document_name()
        )
        return False

    # ------------------------------------------------------------------ 内部
    def _send_ctrl_w(self) -> None:
        from src.modules.window.wechat_browser_tabs import _send_ctrl_w_to_foreground
        from src.modules.window.wechat_home_window_finder import find_wechat_home_window

        window = find_wechat_home_window(timeout_seconds=2.0)
        if window is None:
            raise CollectionNavigationError("未找到可操作的微信窗口")
        try:
            _send_ctrl_w_to_foreground(int(window.handle))
        except Exception as exc:  # noqa: BLE001 - 统一转成导航异常
            raise CollectionNavigationError(f"Ctrl+W 发送失败：{exc}") from exc

    def _wait_for_search_page(
        self,
        timeout_seconds: float = RETURN_TO_SEARCH_TIMEOUT_SECONDS,
        poll_interval_seconds: float = 0.4,
    ) -> bool:
        deadline = self._monotonic() + max(0.0, float(timeout_seconds))
        while self._monotonic() < deadline:
            if self.is_on_search_page():
                return True
            self._sleep(poll_interval_seconds)
        return self.is_on_search_page()


class ArticleCollectionApi:
    """公众号文章采集的正式编程接口。

    构造时可传入 ``project_root``（默认项目根目录）；为便于单元测试，也可注入
    ``manager_factory``（返回带 ``start_capture``/``get`` 的任务管理器）和
    ``navigator``（实现 ``ensure_home_page``/``return_to_search_page``）。
    """

    def __init__(
        self,
        project_root: str | Path | None = None,
        *,
        manager_factory: Callable[[], Any] | None = None,
        navigator: Any | None = None,
        logger: logging.Logger | None = None,
        poll_interval_seconds: float = 1.0,
        timeout_seconds: float | None = None,
        request_interval_seconds: float | None = None,
    ) -> None:
        self.project_root = Path(
            project_root if project_root is not None else Path(__file__).resolve().parents[2]
        ).resolve()
        self._logger = logger or logging.getLogger(_LOGGER_NAME)
        self._manager_factory = manager_factory
        self._manager: Any | None = None
        self._navigator = navigator or WechatSearchNavigator(logger=self._logger)
        self._poll_interval_seconds = max(0.0, float(poll_interval_seconds))
        self._timeout_seconds = timeout_seconds
        self._request_interval_seconds = request_interval_seconds

    # ------------------------------------------------------------ 四种采集模式
    def collect_latest(
        self,
        account_name: str,
        count: int = 1,
        *,
        search: bool | None = None,
        collect_comments: bool = False,
    ) -> CollectionResult:
        """采集最新 ``count`` 篇文章。"""
        target = int(count)
        if target < 1:
            raise ValueError("最新文章篇数必须大于等于 1；采集全部请使用其他接口")
        command = TaskCommand(
            target_success_count=target,
            max_attempts=target * (1 + DEFAULT_ARTICLE_RETRY_COUNT),
            collect_comments=collect_comments,
            article_retry_count=DEFAULT_ARTICLE_RETRY_COUNT,
            request_interval_seconds=self._effective_request_interval(),
        )
        return self.collect(account_name, command, search=search)

    def collect_by_title(
        self,
        account_name: str,
        title_keyword: str,
        *,
        count: int = 1,
        search: bool | None = None,
        collect_comments: bool = False,
        skip_collected_records: bool = False,
    ) -> CollectionResult:
        """按标题片段采集指定文章。

        ``count=1``（默认）只采第一篇匹配文章；``count=0`` 表示采集全部匹配文章。
        """
        keyword = " ".join(str(title_keyword or "").split())
        if not keyword:
            raise ValueError("标题关键字不能为空")
        target = int(count)
        if target < 0:
            raise ValueError("匹配文章数量不能小于 0")
        command = TaskCommand(
            target_success_count=target,
            max_attempts=_max_attempts_for(target),
            collect_comments=collect_comments,
            skip_collected_records=skip_collected_records,
            article_retry_count=DEFAULT_ARTICLE_RETRY_COUNT,
            request_interval_seconds=self._effective_request_interval(),
            title_keyword=keyword,
        )
        return self.collect(account_name, command, search=search)

    def collect_by_date_range(
        self,
        account_name: str,
        start_date: str,
        end_date: str,
        *,
        search: bool | None = None,
        collect_comments: bool = False,
    ) -> CollectionResult:
        """采集发布日期在 ``[start_date, end_date]``（含边界，ISO 日期）内的文章。"""
        command = TaskCommand(
            target_success_count=0,
            max_attempts=TRAVERSE_ALL_MAX_ATTEMPTS,
            collect_comments=collect_comments,
            article_retry_count=DEFAULT_ARTICLE_RETRY_COUNT,
            request_interval_seconds=self._effective_request_interval(),
            date_filter_mode="range",
            start_date=str(start_date),
            end_date=str(end_date),
        )
        return self.collect(account_name, command, search=search)

    def sync_after_date(
        self,
        account_name: str,
        since_date: str,
        *,
        search: bool | None = None,
        collect_comments: bool = False,
        skip_collected_records: bool = False,
    ) -> CollectionResult:
        """同步 ``since_date``（含当天）之后发布的所有文章。

        使用独立的 ``since`` 筛选模式：主页按日期倒序遍历，日期不早于
        ``since_date`` 的文章全部采集，遇到更早的文章即视为边界停止。
        """
        command = TaskCommand(
            target_success_count=0,
            max_attempts=TRAVERSE_ALL_MAX_ATTEMPTS,
            collect_comments=collect_comments,
            skip_collected_records=skip_collected_records,
            article_retry_count=DEFAULT_ARTICLE_RETRY_COUNT,
            request_interval_seconds=self._effective_request_interval(),
            date_filter_mode="since",
            start_date=str(since_date),
        )
        return self.collect(account_name, command, search=search)

    # ---------------------------------------------------------------- 通用入口
    def collect(
        self,
        account_name: str,
        command: TaskCommand,
        *,
        search: bool | None = None,
    ) -> CollectionResult:
        """导航到目标主页并执行 ``command``，返回统一结果。

        ``search`` 语义见 ``WechatSearchNavigator.ensure_home_page``：本次若使用了
        搜索导航，则在采集结束后回退到搜索页；否则不做任何回退。
        """
        account = str(account_name or "").strip()
        if not account:
            raise ValueError("公众号名不能为空")
        if not isinstance(command, TaskCommand):
            raise TypeError("command 必须是 TaskCommand")
        if search not in (None, True, False):
            raise TypeError("search 只接受 None/True/False")

        used_search = self._navigator.ensure_home_page(account, search)
        status = "failed"
        message = "采集任务异常未完成"
        task_id = ""
        snapshot: Any | None = None
        try:
            try:
                manager = self._ensure_manager()
                initial = manager.start_capture(command)
                task_id = str(getattr(initial, "task_id", "") or "")
                self._logger.info(
                    "已启动采集任务 %s（目标 %s 篇）",
                    task_id,
                    "全部" if command.target_success_count == 0 else command.target_success_count,
                )
                snapshot = self._wait_for_completion(manager, task_id, command)
                status = _result_status(getattr(snapshot, "status", None))
                message = _result_message(snapshot)
            except Exception as exc:  # noqa: BLE001 - 统一映射到失败结果
                status = "failed"
                message = f"采集任务异常：{type(exc).__name__}: {exc}"
                self._logger.error(message)
        finally:
            fallback_ok = True
            if used_search:
                fallback_ok = bool(self._navigator.return_to_search_page())
                if not fallback_ok:
                    self._logger.warning("已采集，但未能自动返回搜索页，请手动回到搜一搜页面")

        if not fallback_ok:
            message = f"{message}（未能自动返回搜索页）"
        return _build_result(
            status=status,
            message=message,
            task_id=task_id,
            account_name=account,
            command=command,
            snapshot=snapshot,
        )

    # ---------------------------------------------------------------- 内部装配
    def _ensure_manager(self) -> Any:
        """延迟装配 CaptureTaskManager；只在真正要采集时才加载运行时。"""
        if self._manager is not None:
            return self._manager
        if self._manager_factory is not None:
            self._manager = self._manager_factory()
            return self._manager

        from src.app.main_orchestrator import (
            create_capture_task_manager,
            load_application_runtime,
        )
        from src.services.runtime.database_init_service import DatabaseInitService

        runtime = load_application_runtime(project_root=self.project_root)
        db_path = DatabaseInitService(project_root=self.project_root).initialize(runtime.config)
        if self._request_interval_seconds is None:
            self._request_interval_seconds = float(runtime.config.request.request_interval_seconds)
        self._manager = create_capture_task_manager(runtime=runtime, db_path=db_path)
        self._logger.info("采集运行时已装配，数据库：%s", db_path)
        return self._manager

    def _effective_request_interval(self) -> float:
        return max(0.0, float(self._request_interval_seconds or 0.0))

    def _resolve_timeout(self, command: TaskCommand) -> float:
        if self._timeout_seconds is not None:
            return max(30.0, float(self._timeout_seconds))
        target = command.target_success_count or 1
        # 每篇预留 120 秒（页面加载 + MITM + 落库），再加固定余量。
        return max(180.0, 120.0 * target + 60.0)

    def _wait_for_completion(self, manager: Any, task_id: str, command: TaskCommand) -> Any:
        """轮询任务状态直至终态；超时返回最后一次快照。"""
        terminal = {TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.CANCELLED}
        timeout = self._resolve_timeout(command)
        deadline = time.monotonic() + timeout
        last_status: str | None = None
        while time.monotonic() < deadline:
            snapshot = manager.get(task_id)
            status_name = str(getattr(snapshot.status, "value", snapshot.status))
            if status_name != last_status:
                self._logger.info("任务状态：%s", status_name)
                last_status = status_name
            if snapshot.status in terminal:
                return snapshot
            time.sleep(self._poll_interval_seconds)
        self._logger.warning("轮询超时（%.0f 秒），任务 %s 仍未结束", timeout, task_id)
        return manager.get(task_id)


def _max_attempts_for(target_success_count: int) -> int:
    if target_success_count <= 0:
        return TRAVERSE_ALL_MAX_ATTEMPTS
    return target_success_count * (1 + DEFAULT_ARTICLE_RETRY_COUNT)


def _result_status(status: Any) -> str:
    """把 TaskStatus 映射为 CollectionResult 的三种字符串状态。"""
    if status is TaskStatus.SUCCESS:
        return "success"
    if status is TaskStatus.CANCELLED:
        return "cancelled"
    return "failed"


def _result_message(snapshot: Any) -> str:
    result = getattr(snapshot, "result", None)
    message = str(getattr(result, "message", "") or "").strip()
    if message:
        return message
    status_name = str(getattr(getattr(snapshot, "status", None), "value", "") or "")
    return f"任务状态：{status_name or '未知'}"


def _build_result(
    *,
    status: str,
    message: str,
    task_id: str,
    account_name: str,
    command: TaskCommand,
    snapshot: Any | None,
) -> CollectionResult:
    """把任务快照映射为 ``CollectionResult``；缺失字段使用安全默认值。"""
    summary = None
    result = getattr(snapshot, "result", None) if snapshot is not None else None
    if result is not None:
        summary = getattr(result, "data", None)

    saved_articles: list[CollectedArticle] = []
    if summary is not None:
        for item in getattr(summary, "saved_articles", ()) or ():
            saved_articles.append(_to_collected_article(item))

    requested = getattr(summary, "requested_success_count", None)
    if requested is None:
        requested = command.target_success_count
    failures = getattr(summary, "failure_messages", ()) if summary is not None else ()

    return CollectionResult(
        status=status,
        message=message,
        account_name=account_name,
        task_id=task_id,
        requested_count=int(requested or 0),
        success_count=int(getattr(summary, "success_count", 0) or 0) if summary is not None else 0,
        failed_count=(
            int(getattr(summary, "failed_attempt_count", 0) or 0) if summary is not None else 0
        ),
        skipped_count=int(getattr(summary, "skipped_count", 0) or 0) if summary is not None else 0,
        saved_articles=tuple(saved_articles),
        failure_messages=tuple(str(item) for item in (failures or ())),
    )


def _to_collected_article(item: Any) -> CollectedArticle:
    """把 HtmlParseSaveService 的保存结果转换为 ``CollectedArticle``。

    ``ArticleSaveData`` 不直接携带标题，因此优先读取 ``article_title`` 属性；
    否则从 ``article_detail.json`` 读取，最后退回归档目录名。
    """
    detail_path = getattr(item, "detail_path", None)
    archive_dir = str(getattr(item, "archive_dir", "") or "")
    title = str(getattr(item, "article_title", "") or "").strip()
    if not title and detail_path:
        title = _read_detail_title(Path(detail_path))
    if not title and archive_dir:
        title = Path(archive_dir).name

    article_id = getattr(item, "article_id", None)
    try:
        article_id = int(article_id) if article_id is not None else None
    except (TypeError, ValueError):
        article_id = None

    return CollectedArticle(
        title=title,
        article_id=article_id,
        archive_dir=archive_dir,
        detail_path=str(detail_path) if detail_path else "",
        html_source=str(getattr(item, "html_source", "") or ""),
    )


def _read_detail_title(detail_path: Path) -> str:
    try:
        data = json.loads(detail_path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("article_title") or "").strip()


def _read_edit_value(control: Any) -> str | None:
    """读取 UIA 输入框的当前值；不可读时返回 None（视为无法校验）。"""
    try:
        return str(control.GetValuePattern().Value)
    except Exception:
        return None


def _default_home_account() -> str:
    """读取当前公众号主页账号名；搜索页/聊天页等不可读页面返回空串。"""
    from src.modules.window.wechat_document_reader import read_wechat_document_text
    from src.modules.window.wechat_home_reader import WechatHomeReader
    from src.modules.window.wechat_home_window_finder import find_wechat_home_window

    try:
        window = find_wechat_home_window(timeout_seconds=2.0)
        if window is None:
            return ""
        document, _text = read_wechat_document_text(window.control)
        document_name = str(getattr(document, "Name", "") or "").strip()
        # 搜索页 Document 以「- 搜一搜」结尾，页面文本可能包含账号名，
        # 不能把它误判成已在账号主页。
        if document_name.endswith("搜一搜"):
            return ""
        return WechatHomeReader().read(window).account_name
    except Exception:
        return ""


def _default_document_name() -> str:
    from src.modules.window.wechat_document_reader import read_wechat_document_text
    from src.modules.window.wechat_home_window_finder import find_wechat_home_window

    try:
        window = find_wechat_home_window(timeout_seconds=2.0)
        if window is None:
            return ""
        document, _text = read_wechat_document_text(window.control)
        if document is None:
            return ""
        return str(getattr(document, "Name", "") or "").strip()
    except Exception:
        return ""


# ---------------------------------------------------------------- 模块级便捷函数
def collect_latest(
    account_name: str,
    count: int = 1,
    *,
    search: bool | None = None,
    collect_comments: bool = False,
    project_root: str | Path | None = None,
) -> CollectionResult:
    """模块级便捷函数：采集最新 ``count`` 篇文章。"""
    return ArticleCollectionApi(project_root).collect_latest(
        account_name,
        count,
        search=search,
        collect_comments=collect_comments,
    )


def collect_by_title(
    account_name: str,
    title_keyword: str,
    *,
    count: int = 1,
    search: bool | None = None,
    collect_comments: bool = False,
    project_root: str | Path | None = None,
) -> CollectionResult:
    """模块级便捷函数：按标题片段采集文章。"""
    return ArticleCollectionApi(project_root).collect_by_title(
        account_name,
        title_keyword,
        count=count,
        search=search,
        collect_comments=collect_comments,
    )


def collect_by_date_range(
    account_name: str,
    start_date: str,
    end_date: str,
    *,
    search: bool | None = None,
    collect_comments: bool = False,
    project_root: str | Path | None = None,
) -> CollectionResult:
    """模块级便捷函数：采集指定日期范围（含边界）内的文章。"""
    return ArticleCollectionApi(project_root).collect_by_date_range(
        account_name,
        start_date,
        end_date,
        search=search,
        collect_comments=collect_comments,
    )


def sync_after_date(
    account_name: str,
    since_date: str,
    *,
    search: bool | None = None,
    collect_comments: bool = False,
    project_root: str | Path | None = None,
) -> CollectionResult:
    """模块级便捷函数：同步某日期（含当天）之后发布的所有文章。"""
    return ArticleCollectionApi(project_root).sync_after_date(
        account_name,
        since_date,
        search=search,
        collect_comments=collect_comments,
    )


__all__ = [
    "ArticleCollectionApi",
    "CollectedArticle",
    "CollectionNavigationError",
    "CollectionResult",
    "WechatSearchNavigator",
    "collect_by_date_range",
    "collect_by_title",
    "collect_latest",
    "sync_after_date",
]
