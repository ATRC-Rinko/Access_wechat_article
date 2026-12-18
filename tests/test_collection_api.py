"""采集正式接口与日期筛选语义的单元测试（不依赖真实微信）。

运行：
    .venv/Scripts/python.exe -m unittest tests.test_collection_api -v

或直接运行：
    .venv/Scripts/python.exe tests/test_collection_api.py -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.app.collection_api import (  # noqa: E402
    ArticleCollectionApi,
    CollectionNavigationError,
    WechatSearchNavigator,
)
from src.domain.enums import TaskStatus  # noqa: E402
from src.domain.models import ArticleTarget, TaskCommand  # noqa: E402
from src.modules.window.article_date_filter import (  # noqa: E402
    ArticleDateFilter,
    DateFilterDecision,
)
from src.services.capture.article_capture_service import (  # noqa: E402
    ArticleCaptureService,
    select_matching_target,
)


def make_target(title: str, published_date: str = "", date_text: str = "") -> ArticleTarget:
    """构造一个只关心标题/日期的最小文章目标。"""
    return ArticleTarget(
        account_name="测试公众号",
        title=title,
        click_x=10,
        click_y=20,
        home_window_handle=1,
        fingerprint=f"fp-{title}",
        date_text=date_text,
        published_date=published_date,
    )


class FakeCursor:
    """按顺序返回目标的假 cursor，记录被标记处理的文章。"""

    def __init__(self, targets: list[ArticleTarget]) -> None:
        self._targets = list(targets)
        self.processed: list[ArticleTarget] = []

    def next_candidate(self, _home_window) -> ArticleTarget | None:
        return self._targets.pop(0) if self._targets else None

    def mark_processed(self, target: ArticleTarget) -> None:
        self.processed.append(target)


def build_service_from_cursor(cursor: FakeCursor) -> ArticleCaptureService:
    """用最小依赖桩构造 ArticleCaptureService，仅用于测试候选过滤。"""
    return ArticleCaptureService(
        preflight=SimpleNamespace(run=lambda _context: None),
        home_finder=lambda: None,
        home_reader=SimpleNamespace(read=lambda _window: None),
        cursor_factory=lambda _window, _account: cursor,
        single_capture=SimpleNamespace(),
        html_save=SimpleNamespace(),
    )


class TaskCommandValidationTests(unittest.TestCase):
    def test_latest_mode_defaults(self) -> None:
        command = TaskCommand(target_success_count=3, max_attempts=3)
        self.assertEqual(command.date_filter_mode, "all")
        self.assertEqual(command.title_keyword, "")

    def test_title_keyword_with_date_filter(self) -> None:
        command = TaskCommand(
            target_success_count=0,
            max_attempts=10,
            title_keyword="日本",
            date_filter_mode="range",
            start_date="2026-01-01",
            end_date="2026-02-01",
        )
        self.assertEqual(command.title_keyword, "日本")
        self.assertEqual(command.date_filter_mode, "range")

    def test_since_mode_requires_start_date(self) -> None:
        with self.assertRaisesRegex(ValueError, "起始日期"):
            TaskCommand(target_success_count=0, max_attempts=10, date_filter_mode="since")

    def test_since_mode_accepts_start_date(self) -> None:
        command = TaskCommand(
            target_success_count=0,
            max_attempts=10,
            date_filter_mode="since",
            start_date="2026-12-01",
        )
        self.assertEqual(command.date_filter_mode, "since")

    def test_range_rejects_reversed_dates(self) -> None:
        with self.assertRaisesRegex(ValueError, "起始日期不能晚于截止日期"):
            TaskCommand(
                target_success_count=0,
                max_attempts=10,
                date_filter_mode="range",
                start_date="2026-02-01",
                end_date="2026-01-01",
            )

    def test_range_rejects_invalid_iso_date(self) -> None:
        with self.assertRaisesRegex(ValueError, "日期格式无效"):
            TaskCommand(
                target_success_count=0,
                max_attempts=10,
                date_filter_mode="range",
                start_date="2026/01/01",
                end_date="2026-02-01",
            )

    def test_unknown_date_filter_mode_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "不支持的日期筛选方式"):
            TaskCommand(
                target_success_count=0,
                max_attempts=10,
                date_filter_mode="weekly",
                start_date="2026-01-01",
            )


class SelectMatchingTargetTests(unittest.TestCase):
    def test_title_filter_includes_only_matching_title(self) -> None:
        date_filter = ArticleDateFilter.create(mode="all")
        matched = make_target("日本旅游攻略", "2026-12-10")
        other = make_target("东京美食", "2026-12-09")

        decision, hit = select_matching_target(
            matched, title_keyword="日本", date_filter=date_filter
        )
        self.assertIs(decision, DateFilterDecision.INCLUDE)
        self.assertTrue(hit)

        decision, hit = select_matching_target(
            other, title_keyword="日本", date_filter=date_filter
        )
        self.assertIs(decision, DateFilterDecision.INCLUDE)
        self.assertFalse(hit)

    def test_date_range_filter(self) -> None:
        date_filter = ArticleDateFilter.create(
            mode="range", start_date="2026-12-01", end_date="2026-12-10"
        )
        newer = make_target("新文章", "2026-12-12")
        inside = make_target("范围内", "2026-12-05")
        older = make_target("更旧文章", "2026-11-30")

        self.assertIs(
            select_matching_target(newer, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.SKIP,
        )
        self.assertIs(
            select_matching_target(inside, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.INCLUDE,
        )
        self.assertIs(
            select_matching_target(older, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.STOP,
        )

    def test_since_mode_includes_date_itself_and_newer(self) -> None:
        date_filter = ArticleDateFilter.create(mode="since", start_date="2026-12-10")
        newer = make_target("之后的文章", "2026-12-12")
        same_day = make_target("当天文章", "2026-12-10")
        older = make_target("更早文章", "2026-12-09")

        self.assertIs(
            select_matching_target(newer, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.INCLUDE,
        )
        self.assertIs(
            select_matching_target(same_day, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.INCLUDE,
        )
        self.assertIs(
            select_matching_target(older, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.STOP,
        )

    def test_legacy_after_semantics_unchanged(self) -> None:
        """旧版 after = 「起始日期（不晚于）」，行为必须保持不变。"""
        date_filter = ArticleDateFilter.create(mode="after", start_date="2026-12-10")
        newer = make_target("之后的文章", "2026-12-12")
        older = make_target("更早文章", "2026-12-09")

        self.assertIs(
            select_matching_target(newer, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.SKIP,
        )
        self.assertIs(
            select_matching_target(older, title_keyword="", date_filter=date_filter)[0],
            DateFilterDecision.INCLUDE,
        )

    def test_missing_date_is_skipped(self) -> None:
        date_filter = ArticleDateFilter.create(mode="since", start_date="2026-12-10")
        undated = make_target("无日期", "")
        decision, hit = select_matching_target(
            undated, title_keyword="", date_filter=date_filter
        )
        self.assertIs(decision, DateFilterDecision.SKIP)
        self.assertFalse(hit)


class NextMatchingCandidateTests(unittest.TestCase):
    """验证 ArticleCaptureService 的私有过滤循环行为（集成纯函数）。"""

    def _service(self, targets: list[ArticleTarget]) -> tuple[ArticleCaptureService, FakeCursor]:
        cursor = FakeCursor(targets)
        return build_service_from_cursor(cursor), cursor

    def test_skips_non_matching_titles_and_returns_match(self) -> None:
        service, cursor = self._service(
            [
                make_target("东京美食", "2026-12-12"),
                make_target("日本旅游攻略", "2026-12-11"),
            ]
        )
        target = service._next_matching_candidate(
            cursor=cursor,
            home_window=SimpleNamespace(),
            title_keyword="日本",
            date_filter=ArticleDateFilter.create(mode="all"),
            filter_active=True,
        )
        self.assertIsNotNone(target)
        self.assertEqual(target.title, "日本旅游攻略")
        self.assertEqual([item.title for item in cursor.processed], ["东京美食"])

    def test_stops_at_date_boundary(self) -> None:
        service, cursor = self._service(
            [
                make_target("当天文章", "2026-12-10"),
                make_target("更早文章", "2026-12-09"),
                make_target("更更早", "2026-12-08"),
            ]
        )
        date_filter = ArticleDateFilter.create(mode="since", start_date="2026-12-10")

        first = service._next_matching_candidate(
            cursor=cursor,
            home_window=SimpleNamespace(),
            title_keyword="",
            date_filter=date_filter,
            filter_active=True,
        )
        self.assertEqual(first.title, "当天文章")

        stop = service._next_matching_candidate(
            cursor=cursor,
            home_window=SimpleNamespace(),
            title_keyword="",
            date_filter=date_filter,
            filter_active=True,
        )
        self.assertIsNone(stop)
        # STOP 边界文章未被标记处理，cursor 中剩余文章不再被读取。
        self.assertEqual(cursor.processed, [])
        self.assertEqual(len(cursor._targets), 1)


class FakeNavigator:
    """记录导航调用的假导航器。"""

    def __init__(self, *, on_home: bool = True, fallback_ok: bool = True) -> None:
        self.on_home = on_home
        self.fallback_ok = fallback_ok
        self.calls: list[tuple[str, object]] = []
        self.returned = False

    def ensure_home_page(self, account: str, search: bool | None) -> bool:
        self.calls.append((account, search))
        if search is False and not self.on_home:
            raise CollectionNavigationError("不在主页且禁止导航")
        return bool(search) if search is not None else not self.on_home

    def return_to_search_page(self) -> bool:
        self.returned = True
        return self.fallback_ok


class FakeManager:
    """返回固定快照的假任务管理器。"""

    def __init__(self, snapshot: object) -> None:
        self._snapshot = snapshot
        self.started: list[TaskCommand] = []

    def start_capture(self, command: TaskCommand):
        self.started.append(command)
        return SimpleNamespace(task_id="task-1")

    def get(self, _task_id: str):
        return self._snapshot


def make_snapshot(status: TaskStatus, summary: object | None = None):
    result = SimpleNamespace(message="任务完成", data=summary, error_code=None)
    return SimpleNamespace(task_id="task-1", status=status, result=result)


class CollectionResultMappingTests(unittest.TestCase):
    def _api(self, snapshot, navigator) -> ArticleCollectionApi:
        manager = FakeManager(snapshot)
        return ArticleCollectionApi(
            PROJECT_ROOT,
            manager_factory=lambda: manager,
            navigator=navigator,
            poll_interval_seconds=0.0,
        )

    def test_success_result_maps_summary_and_saved_articles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            detail_path = Path(tmp) / "article_detail.json"
            detail_path.write_text(
                json.dumps({"article_title": "从详情文件读取的标题"}, ensure_ascii=False),
                encoding="utf-8",
            )
            saved = [
                SimpleNamespace(
                    article_id=42,
                    archive_dir="测试公众号/2026-12-10 文章",
                    detail_path=detail_path,
                    html_source="mitm",
                ),
                # 缺少 article_title 且详情文件不存在时，退回目录名。
                SimpleNamespace(
                    article_id=None,
                    archive_dir="测试公众号/2026-12-09 另一篇",
                    detail_path=Path(tmp) / "missing.json",
                    html_source="reference",
                ),
            ]
            summary = SimpleNamespace(
                requested_success_count=2,
                success_count=2,
                failed_attempt_count=1,
                skipped_count=3,
                failure_messages=("某篇失败",),
                saved_articles=tuple(saved),
            )
            api = self._api(make_snapshot(TaskStatus.SUCCESS, summary), FakeNavigator())

            result = api.collect_latest("测试公众号", 2)

        self.assertEqual(result.status, "success")
        self.assertEqual(result.account_name, "测试公众号")
        self.assertEqual(result.task_id, "task-1")
        self.assertEqual(result.requested_count, 2)
        self.assertEqual(result.success_count, 2)
        self.assertEqual(result.failed_count, 1)
        self.assertEqual(result.skipped_count, 3)
        self.assertEqual(result.failure_messages, ("某篇失败",))
        self.assertEqual(len(result.saved_articles), 2)
        self.assertEqual(result.saved_articles[0].title, "从详情文件读取的标题")
        self.assertEqual(result.saved_articles[0].article_id, 42)
        self.assertEqual(result.saved_articles[1].title, "2026-12-09 另一篇")
        self.assertIsNone(result.saved_articles[1].article_id)

    def test_failed_status_mapping(self) -> None:
        api = self._api(make_snapshot(TaskStatus.FAILED, None), FakeNavigator())
        result = api.collect_latest("测试公众号", 1)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.saved_articles, ())
        self.assertEqual(result.success_count, 0)

    def test_cancelled_status_mapping(self) -> None:
        api = self._api(make_snapshot(TaskStatus.CANCELLED, None), FakeNavigator())
        result = api.collect_latest("测试公众号", 1)
        self.assertEqual(result.status, "cancelled")

    def test_manager_exception_maps_to_failed(self) -> None:
        class ExplodingManager:
            def start_capture(self, _command):
                raise RuntimeError("代理被占用")

            def get(self, _task_id):
                raise AssertionError("不应轮询")

        api = ArticleCollectionApi(
            PROJECT_ROOT,
            manager_factory=ExplodingManager,
            navigator=FakeNavigator(),
            poll_interval_seconds=0.0,
        )
        result = api.collect_latest("测试公众号", 1)
        self.assertEqual(result.status, "failed")
        self.assertIn("代理被占用", result.message)

    def test_falls_back_to_search_page_after_search_navigation(self) -> None:
        navigator = FakeNavigator(on_home=False)
        api = self._api(make_snapshot(TaskStatus.SUCCESS, None), navigator)
        api.collect_latest("测试公众号", 1, search=True)
        self.assertTrue(navigator.returned)

    def test_no_fallback_when_already_on_home(self) -> None:
        navigator = FakeNavigator(on_home=True)
        api = self._api(make_snapshot(TaskStatus.SUCCESS, None), navigator)
        api.collect_latest("测试公众号", 1, search=None)
        self.assertFalse(navigator.returned)

    def test_collect_by_title_builds_title_command(self) -> None:
        manager = FakeManager(make_snapshot(TaskStatus.SUCCESS, None))
        api = ArticleCollectionApi(
            PROJECT_ROOT,
            manager_factory=lambda: manager,
            navigator=FakeNavigator(),
            poll_interval_seconds=0.0,
        )
        api.collect_by_title("测试公众号", "日本 攻略", count=0)
        command = manager.started[0]
        self.assertEqual(command.title_keyword, "日本 攻略")
        self.assertEqual(command.target_success_count, 0)

    def test_sync_after_date_builds_since_command(self) -> None:
        manager = FakeManager(make_snapshot(TaskStatus.SUCCESS, None))
        api = ArticleCollectionApi(
            PROJECT_ROOT,
            manager_factory=lambda: manager,
            navigator=FakeNavigator(),
            poll_interval_seconds=0.0,
        )
        api.sync_after_date("测试公众号", "2026-12-01")
        command = manager.started[0]
        self.assertEqual(command.date_filter_mode, "since")
        self.assertEqual(command.start_date, "2026-12-01")
        self.assertEqual(command.target_success_count, 0)

    def test_collect_by_date_range_builds_range_command(self) -> None:
        manager = FakeManager(make_snapshot(TaskStatus.SUCCESS, None))
        api = ArticleCollectionApi(
            PROJECT_ROOT,
            manager_factory=lambda: manager,
            navigator=FakeNavigator(),
            poll_interval_seconds=0.0,
        )
        api.collect_by_date_range("测试公众号", "2026-12-01", "2026-12-10")
        command = manager.started[0]
        self.assertEqual(command.date_filter_mode, "range")
        self.assertEqual(command.start_date, "2026-12-01")
        self.assertEqual(command.end_date, "2026-12-10")


class NavigatorSearchModeTests(unittest.TestCase):
    def _navigator(self, *, home: str, document: str = "") -> WechatSearchNavigator:
        return WechatSearchNavigator(
            home_account_reader=lambda: home,
            document_name_reader=lambda: document,
            sleep=lambda _seconds: None,
        )

    def test_search_false_rejects_when_not_on_home(self) -> None:
        navigator = self._navigator(home="", document="微信 - 搜一搜")
        with self.assertRaisesRegex(CollectionNavigationError, "search=False"):
            navigator.ensure_home_page("测试公众号", False)

    def test_search_false_accepts_when_on_home(self) -> None:
        navigator = self._navigator(home="测试公众号")
        self.assertFalse(navigator.ensure_home_page("测试公众号", False))

    def test_search_none_skips_when_on_home(self) -> None:
        navigator = self._navigator(home="测试公众号")
        self.assertFalse(navigator.ensure_home_page("测试公众号", None))

    def test_return_to_search_page_noop_when_already_there(self) -> None:
        navigator = self._navigator(home="", document="微信 - 搜一搜")
        self.assertTrue(navigator.return_to_search_page())


class SearchInputGuardTests(unittest.TestCase):
    """搜索框清空与结果卡片等待的容错（用假 search_page_reader 模块）。"""

    def test_fill_search_input_retries_until_value_matches(self) -> None:
        """第一次 Ctrl+A 清空失效导致追加，第二次成功后应停止重试。"""

        class FakeInput:
            def __init__(self) -> None:
                self.value = "旧内容"
                self.set_calls = 0

            def GetValuePattern(self):
                return SimpleNamespace(Value=self.value)

        fake_input = FakeInput()

        def set_text(_control, text):
            fake_input.set_calls += 1
            # 第 1 次模拟清空失效（追加），第 2 次正常清空后写入。
            if fake_input.set_calls >= 2:
                fake_input.value = ""
            fake_input.value = (fake_input.value or "") + text

        import src.modules.window.search_page_reader as real_sp

        original_set = real_sp.set_search_text
        try:
            real_sp.set_search_text = set_text
            navigator = WechatSearchNavigator(sleep=lambda _s: None)
            navigator._fill_search_input(fake_input, "日本")
        finally:
            real_sp.set_search_text = original_set
        self.assertEqual(fake_input.value, "日本")
        self.assertEqual(fake_input.set_calls, 2)

    def test_fill_search_input_raises_when_never_matches(self) -> None:
        class StuckInput:
            def GetValuePattern(self):
                return SimpleNamespace(Value="永远不对")

        import src.modules.window.search_page_reader as real_sp

        original_set = real_sp.set_search_text
        try:
            real_sp.set_search_text = lambda _control, _text: None
            navigator = WechatSearchNavigator(sleep=lambda _s: None)
            with self.assertRaises(CollectionNavigationError):
                navigator._fill_search_input(StuckInput(), "日本")
        finally:
            real_sp.set_search_text = original_set

    def test_wait_account_card_tolerates_transient_errors(self) -> None:
        calls = {"count": 0}

        class FakeSp:
            @staticmethod
            def find_account_result_card(_root, _account):
                calls["count"] += 1
                if calls["count"] < 3:
                    raise OSError("事件无法调用任何订户")
                return SimpleNamespace(Name="日本国家旅游局 公众号")

        navigator = WechatSearchNavigator(sleep=lambda _s: None)
        card = navigator._wait_account_card(
            FakeSp, lambda: object(), "日本国家旅游局"
        )
        self.assertEqual(card.Name, "日本国家旅游局 公众号")
        self.assertEqual(calls["count"], 3)


class CollectedArticlePathTests(unittest.TestCase):
    def test_detail_path_and_archive_dir_are_strings(self) -> None:
        from src.app.collection_api import _to_collected_article

        with tempfile.TemporaryDirectory() as tmp:
            detail_path = Path(tmp) / "article_detail.json"
            detail_path.write_text(
                json.dumps({"article_title": "标题"}, ensure_ascii=False), encoding="utf-8"
            )
            article = _to_collected_article(
                SimpleNamespace(
                    article_id=7,
                    archive_dir="a/b",
                    detail_path=detail_path,
                    html_source="mitm",
                )
            )
        self.assertEqual(article.title, "标题")
        self.assertEqual(article.article_id, 7)
        self.assertEqual(article.archive_dir, "a/b")
        self.assertEqual(article.detail_path, str(detail_path))
        self.assertEqual(article.html_source, "mitm")


if __name__ == "__main__":
    unittest.main()
