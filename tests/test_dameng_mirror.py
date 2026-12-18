"""达梦双写镜像层的单元测试（不连接真实达梦）。

运行：
    .venv/Scripts/python.exe -m unittest tests.test_dameng_mirror -v

覆盖点：
- enabled=False 时任何方法都不建立连接；
- mirror_capture 生成账号 UPDATE+INSERT、文章 UPDATE（含封面/计数）、历史 INSERT 且参数正确；
- AWA_PUBLIC_ARTICLE_DETAIL 按 ARTICLE_ID UPSERT，正文/作者/计数参数正确，重复写入走 UPDATE；
- 账号已存在时走 UPDATE 分支（rowcount>0）；
- 写入异常被吞掉并记录 warning；
- mirror_failure 只写历史表，STATUS='failed'；
- ensure_schema 幂等：表已存在时不执行任何 CREATE。
"""
from __future__ import annotations

import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config.app_config import DamengConfig  # noqa: E402
from src.domain.models import ArticleDetail, ResourceManifest  # noqa: E402
from src.domain.enums import ResourceType  # noqa: E402
from src.storage.dameng.mirror import (  # noqa: E402
    DamengHistoryRecord,
    DamengMetadataMirror,
)
from src.storage.dameng.schema import initialize_dameng_schema  # noqa: E402
from src.storage.dameng.sql_script import load_schema_sql  # noqa: E402
from src.storage.repositories.article_repository import ArticleIndexWrite  # noqa: E402


DM_CONFIG = DamengConfig(
    enabled=True,
    server="127.0.0.1",
    port=9352,
    user="CMS_ODB_DEV",
    password="secret",
    schema="CMS_ODB_DEV",
    # 写路径单测不触发建表；建表行为由 EnsureSchemaIdempotentTests 覆盖。
    init_schema=False,
)
DISABLED_CONFIG = DamengConfig(
    enabled=False,
    server="",
    port=9352,
    user="",
    password="",
)


@dataclass
class _RecordedStatement:
    sql: str
    params: tuple


class FakeCursor:
    """记录 SQL 与参数，并按预设结果模拟 SELECT/UPDATE/INSERT。"""

    def __init__(
        self,
        *,
        account_id: int | None = 7,
        account_exists: bool = False,
        article_id: int | None = 11,
        table_rows: dict[str, bool] | None = None,
        indexes_exist: bool = True,
        fail_on: str | tuple[str, ...] | None = None,
        detail_exists: bool = False,
    ) -> None:
        self.statements: list[_RecordedStatement] = []
        self.rowcount = 0
        self.account_id = account_id
        self.account_exists = account_exists
        self.article_id = article_id
        self.table_rows = table_rows or {}
        self.indexes_exist = indexes_exist
        self.fail_on = fail_on
        self.detail_exists = detail_exists
        self._pending_rows: list[tuple] = []
        self.closed = False

    # ---- DB-API 最小实现 ----
    def execute(self, sql: str, params: tuple = ()) -> "FakeCursor":
        self.statements.append(_RecordedStatement(sql, tuple(params)))
        normalized = " ".join(sql.split()).upper()
        failure_markers = (
            (self.fail_on,) if isinstance(self.fail_on, str) else tuple(self.fail_on or ())
        )
        for marker in failure_markers:
            if marker in normalized:
                raise RuntimeError(f"模拟达梦写入失败：{marker}")
        if normalized.startswith("SELECT TABLE_NAME"):
            # IN 查询的占位参数是表名列表，单查时只有一个表名。
            names = [str(value).upper() for value in params[1:]]
            self._pending_rows = [
                (name,)
                for name in names
                if self.table_rows.get(name, False)
            ]
        elif normalized.startswith("SELECT INDEX_NAME"):
            self._pending_rows = [("EXISTING_INDEX",)] if self.indexes_exist else []
        elif normalized.startswith("SELECT ID FROM AWA_PUBLIC_ACCOUNTS"):
            self._pending_rows = (
                [(self.account_id,)] if self.account_id is not None else []
            )
        elif normalized.startswith("SELECT ID FROM AWA_PUBLIC_ARTICLES"):
            self._pending_rows = (
                [(self.article_id,)] if self.article_id is not None else []
            )
        elif normalized.startswith("UPDATE AWA_PUBLIC_ACCOUNTS"):
            self.rowcount = 1 if self.account_exists else 0
            self._pending_rows = []
        elif normalized.startswith("UPDATE AWA_PUBLIC_ARTICLES"):
            # 默认文章是首次写入；测试可单独覆盖。
            self.rowcount = 0
            self._pending_rows = []
        elif normalized.startswith("INSERT INTO AWA_PUBLIC_ACCOUNTS"):
            self.rowcount = 1
            self.account_exists = True
            self._pending_rows = []
        elif normalized.startswith("INSERT INTO AWA_PUBLIC_ARTICLES"):
            self.rowcount = 1
            self._pending_rows = []
        elif normalized.startswith("UPDATE AWA_PUBLIC_ARTICLE_DETAIL"):
            self.rowcount = 1 if self.detail_exists else 0
            self._pending_rows = []
        elif normalized.startswith("INSERT INTO AWA_PUBLIC_ARTICLE_DETAIL"):
            self.rowcount = 1
            self.detail_exists = True
            self._pending_rows = []
        elif normalized.startswith("INSERT INTO AWA_FETCH_HISTORY"):
            self.rowcount = 1
            self._pending_rows = []
        elif normalized.startswith("CREATE TABLE"):
            self._pending_rows = []
        else:
            self._pending_rows = []
        return self

    def fetchone(self) -> tuple | None:
        if not self._pending_rows:
            return None
        return self._pending_rows[0]

    def fetchall(self) -> list[tuple]:
        rows, self._pending_rows = self._pending_rows, []
        return rows

    def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(self, cursor: FakeCursor, *, fail_on_commit: bool = False) -> None:
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False
        self.closed = False
        self._fail_on_commit = fail_on_commit

    def cursor(self) -> FakeCursor:
        return self._cursor

    def commit(self) -> None:
        if self._fail_on_commit:
            raise RuntimeError("模拟提交失败")
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


class RecordingFactory:
    """记录每次连接请求，返回带同一个 FakeCursor 的假连接。"""

    def __init__(self, cursor: FakeCursor, *, fail_on_commit: bool = False) -> None:
        self.cursor = cursor
        self.fail_on_commit = fail_on_commit
        self.calls = 0

    def __call__(self, _config) -> FakeConnection:
        self.calls += 1
        return FakeConnection(self.cursor, fail_on_commit=self.fail_on_commit)


def make_detail() -> ArticleDetail:
    return ArticleDetail(
        account_name="日本国家旅游局",
        article_title="测试文章标题",
        published_article_time="2026-01-02 10:30",
        article_link="https://mp.weixin.qq.com/s?__biz=abc",
        article_short_link="https://mp.weixin.qq.com/s/awa-probe-test",
        ip_location="日本",
        cover_image_url="https://mmbiz.qpic.cn/cover.jpg",
        author="japanembassy",
        audience_count=1000,
        read_count=234,
        like_count=12,
        share_count=7,
        recommend_count=5,
        comment_count=3,
    )


def _detail_columns() -> tuple[str, ...]:
    """与 mirror._DETAIL_COLUMNS 保持一致的列顺序，供参数断言使用。"""
    from src.storage.dameng.mirror import _DETAIL_COLUMNS

    return _DETAIL_COLUMNS


def make_article(archive_dir: str = "storages/日本国家旅游局/测试文章") -> ArticleIndexWrite:
    return ArticleIndexWrite(
        account_id=1,
        article_title="测试文章标题",
        published_article_time="2026-01-02 10:30",
        article_link="https://mp.weixin.qq.com/s/awa-probe-test",
        archive_dir=archive_dir,
        resource_manifest=ResourceManifest.from_types(
            [ResourceType.ARTICLE_DETAIL, ResourceType.ORIGIN_HTML]
        ),
        collected_time="2026-01-02 11:00:00",
    )


def make_history() -> DamengHistoryRecord:
    return DamengHistoryRecord.success(
        target_account_name="日本国家旅游局",
        target_title="测试文章标题",
        target_link="https://mp.weixin.qq.com/s/awa-probe-test",
        resource_manifest=ResourceManifest.from_types([ResourceType.ARTICLE_DETAIL]),
        started_time="2026-01-02 10:59:00",
        finished_time="2026-01-02 11:00:00",
        duration_seconds=61.5,
        output_dir="storages/日本国家旅游局/测试文章",
    )


class DisabledMirrorTests(unittest.TestCase):
    def test_disabled_mirror_never_connects(self) -> None:
        cursor = FakeCursor()
        factory = RecordingFactory(cursor)
        mirror = DamengMetadataMirror(DISABLED_CONFIG, connect_factory=factory)

        self.assertFalse(
            mirror.mirror_capture(
                account_name="日本国家旅游局",
                detail=make_detail(),
                article=make_article(),
                history=make_history(),
            )
        )
        self.assertFalse(mirror.mirror_failure(history=make_history()))
        self.assertFalse(mirror.ensure_schema())
        self.assertEqual(factory.calls, 0)
        self.assertEqual(cursor.statements, [])


class MirrorCaptureTests(unittest.TestCase):
    def test_capture_writes_account_article_and_history(self) -> None:
        cursor = FakeCursor(account_id=7, account_exists=False, article_id=11)
        factory = RecordingFactory(cursor)
        mirror = DamengMetadataMirror(DM_CONFIG, connect_factory=factory)
        detail = make_detail()

        ok = mirror.mirror_capture(
            account_name=detail.account_name,
            detail=detail,
            article=make_article(),
            history=make_history(),
        )

        self.assertTrue(ok)
        self.assertEqual(factory.calls, 1)
        sqls = [statement.sql for statement in cursor.statements]
        joined = " ".join(" ".join(sql.split()).upper() for sql in sqls)

        # 账号：先 UPDATE，未命中再 INSERT。
        account_update = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("UPDATE AWA_PUBLIC_ACCOUNTS")
        )
        self.assertEqual(account_update.params, ("2026-01-02 11:00:00", "日本国家旅游局"))
        account_insert = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("INSERT INTO AWA_PUBLIC_ACCOUNTS")
        )
        self.assertEqual(
            account_insert.params,
            ("日本国家旅游局", "2026-01-02 11:00:00", "2026-01-02 11:00:00"),
        )

        # 文章：UPDATE 覆盖详情列，包含封面与六项计数。
        article_update = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("UPDATE AWA_PUBLIC_ARTICLES")
        )
        self.assertIn("COVER_IMAGE_URL = ?", article_update.sql)
        self.assertIn("READ_COUNT = ?", article_update.sql)
        self.assertIn("ARCHIVE_DIR = CASE WHEN TRIM(ARCHIVE_DIR) <> ''", article_update.sql)
        self.assertIn("https://mmbiz.qpic.cn/cover.jpg", article_update.params)
        self.assertIn(234, article_update.params)
        for count in (1000, 234, 12, 7, 5, 3):
            self.assertIn(count, article_update.params)
        self.assertEqual(article_update.params[-2:], (7, detail.article_short_link))

        # 文章 INSERT：列清单与参数长度一致。
        article_insert = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("INSERT INTO AWA_PUBLIC_ARTICLES")
        )
        self.assertIn("COVER_IMAGE_URL", article_insert.sql)
        self.assertEqual(len(article_insert.params), 18)
        self.assertIn("https://mmbiz.qpic.cn/cover.jpg", article_insert.params)
        self.assertEqual(article_insert.params[4], "storages/日本国家旅游局/测试文章")

        # 历史：一行 success，带 article/account 外键。
        history_insert = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("INSERT INTO AWA_FETCH_HISTORY")
        )
        self.assertEqual(history_insert.params[0], 11)
        self.assertEqual(history_insert.params[1], 7)
        self.assertEqual(history_insert.params[5], "article_capture")
        self.assertEqual(history_insert.params[7], "success")
        self.assertIn("SELECT ID FROM AWA_PUBLIC_ARTICLES", joined)
        self.assertTrue(factory.cursor.closed)

    def test_existing_account_uses_update_branch(self) -> None:
        cursor = FakeCursor(account_id=9, account_exists=True, article_id=12)
        factory = RecordingFactory(cursor)
        mirror = DamengMetadataMirror(DM_CONFIG, connect_factory=factory)

        ok = mirror.mirror_capture(
            account_name="日本国家旅游局",
            detail=make_detail(),
            article=make_article(),
            history=make_history(),
        )

        self.assertTrue(ok)
        sqls = [statement.sql for statement in cursor.statements]
        self.assertFalse(
            any(sql.startswith("INSERT INTO AWA_PUBLIC_ACCOUNTS") for sql in sqls)
        )
        account_update = next(
            statement for statement in cursor.statements if statement.sql.startswith("UPDATE AWA_PUBLIC_ACCOUNTS")
        )
        self.assertEqual(account_update.params[1], "日本国家旅游局")


class MirrorDetailTests(unittest.TestCase):
    """AWA_PUBLIC_ARTICLE_DETAIL：按 ARTICLE_ID UPSERT，正文随最新采集覆盖。"""

    def _mirror(self, cursor: FakeCursor, logger=None) -> tuple[DamengMetadataMirror, RecordingFactory]:
        factory = RecordingFactory(cursor)
        return DamengMetadataMirror(DM_CONFIG, connect_factory=factory, logger=logger), factory

    def test_detail_insert_sql_and_params(self) -> None:
        cursor = FakeCursor(account_id=7, article_id=11, detail_exists=False)
        mirror, _factory = self._mirror(cursor)

        ok = mirror.mirror_capture(
            account_name="日本国家旅游局",
            detail=make_detail(),
            article=make_article(),
            history=make_history(),
            content_html="<html><body>正文</body></html>",
            content_text="正文",
        )

        self.assertTrue(ok)
        detail_update = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("UPDATE AWA_PUBLIC_ARTICLE_DETAIL")
        )
        # 首次写入：UPDATE 未命中后 INSERT。
        self.assertIn("WHERE ARTICLE_ID=?", detail_update.sql)
        self.assertIn("CONTENT_HTML = ?", detail_update.sql)
        self.assertIn("AUTHOR = ?", detail_update.sql)
        detail_insert = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("INSERT INTO AWA_PUBLIC_ARTICLE_DETAIL")
        )
        self.assertIn("CONTENT_HTML", detail_insert.sql)
        self.assertIn("CONTENT_TEXT", detail_insert.sql)
        params = dict(zip(_detail_columns(), detail_insert.params))
        self.assertEqual(params["ARTICLE_ID"], 11)
        self.assertEqual(params["ACCOUNT_NAME"], "日本国家旅游局")
        self.assertEqual(params["ARTICLE_TITLE"], "测试文章标题")
        self.assertEqual(params["AUTHOR"], "japanembassy")
        self.assertEqual(params["PUBLISHED_ARTICLE_TIME"], "2026-01-02 10:30")
        self.assertEqual(params["ARTICLE_LINK"], "https://mp.weixin.qq.com/s/awa-probe-test")
        self.assertEqual(params["IP_LOCATION"], "日本")
        self.assertEqual(params["AUDIENCE_COUNT"], 1000)
        self.assertEqual(params["READ_COUNT"], 234)
        self.assertEqual(params["LIKE_COUNT"], 12)
        self.assertEqual(params["SHARE_COUNT"], 7)
        self.assertEqual(params["RECOMMEND_COUNT"], 5)
        self.assertEqual(params["COMMENT_COUNT"], 3)
        self.assertEqual(params["COVER_IMAGE_URL"], "https://mmbiz.qpic.cn/cover.jpg")
        self.assertEqual(params["CONTENT_HTML"], "<html><body>正文</body></html>")
        self.assertEqual(params["CONTENT_TEXT"], "正文")
        self.assertEqual(params["CREATED_TIME"], "2026-01-02 11:00:00")
        self.assertEqual(params["UPDATED_TIME"], "2026-01-02 11:00:00")

    def test_detail_repeat_write_uses_update_branch(self) -> None:
        cursor = FakeCursor(account_id=7, article_id=11, detail_exists=True)
        mirror, _factory = self._mirror(cursor)

        ok = mirror.mirror_capture(
            account_name="日本国家旅游局",
            detail=make_detail(),
            article=make_article(),
            history=make_history(),
            content_html="<html>second</html>",
        )

        self.assertTrue(ok)
        sqls = [statement.sql for statement in cursor.statements]
        self.assertFalse(
            any(sql.startswith("INSERT INTO AWA_PUBLIC_ARTICLE_DETAIL") for sql in sqls)
        )
        detail_update = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("UPDATE AWA_PUBLIC_ARTICLE_DETAIL")
        )
        self.assertIn("<html>second</html>", detail_update.params)
        self.assertEqual(detail_update.params[-1], 11)

    def test_detail_failure_does_not_block_other_tables(self) -> None:
        cursor = FakeCursor(
            account_id=7,
            article_id=11,
            fail_on="INSERT INTO AWA_PUBLIC_ARTICLE_DETAIL",
        )
        logger = _CapturingLogger()
        mirror, _factory = self._mirror(cursor, logger=logger)

        ok = mirror.mirror_capture(
            account_name="日本国家旅游局",
            detail=make_detail(),
            article=make_article(),
            history=make_history(),
            content_html="<html>x</html>",
        )

        self.assertTrue(ok)
        sqls = [statement.sql for statement in cursor.statements]
        self.assertTrue(any(sql.startswith("INSERT INTO AWA_FETCH_HISTORY") for sql in sqls))
        self.assertTrue(any("详情" in message for message in logger.warnings))

    def test_detail_clips_oversized_content(self) -> None:
        from src.storage.dameng import mirror as mirror_module

        cursor = FakeCursor(account_id=7, article_id=11, detail_exists=False)
        mirror, _factory = self._mirror(cursor)
        oversized_html = "<" + "a" * (mirror_module.DETAIL_HTML_MAX_CHARS + 10)

        self.assertTrue(
            mirror.mirror_capture(
                account_name="日本国家旅游局",
                detail=make_detail(),
                article=make_article(),
                history=make_history(),
                content_html=oversized_html,
                content_text="x" * (mirror_module.DETAIL_TEXT_MAX_CHARS + 10),
            )
        )
        detail_insert = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("INSERT INTO AWA_PUBLIC_ARTICLE_DETAIL")
        )
        params = dict(zip(_detail_columns(), detail_insert.params))
        self.assertEqual(len(params["CONTENT_HTML"]), mirror_module.DETAIL_HTML_MAX_CHARS)
        self.assertEqual(len(params["CONTENT_TEXT"]), mirror_module.DETAIL_TEXT_MAX_CHARS)

    def test_disabled_mirror_skips_detail(self) -> None:
        cursor = FakeCursor()
        factory = RecordingFactory(cursor)
        mirror = DamengMetadataMirror(DISABLED_CONFIG, connect_factory=factory)

        self.assertFalse(
            mirror.mirror_capture(
                account_name="日本国家旅游局",
                detail=make_detail(),
                article=make_article(),
                history=make_history(),
                content_html="<html>x</html>",
            )
        )
        self.assertEqual(factory.calls, 0)
        self.assertEqual(cursor.statements, [])


class MirrorFailureTests(unittest.TestCase):
    def test_failure_only_writes_history(self) -> None:
        cursor = FakeCursor(account_id=3, article_id=4)
        factory = RecordingFactory(cursor)
        mirror = DamengMetadataMirror(DM_CONFIG, connect_factory=factory)
        history = DamengHistoryRecord.failed(
            target_account_name="日本国家旅游局",
            target_title="失败文章",
            target_link="https://mp.weixin.qq.com/s/awa-probe-test",
            started_time="2026-01-02 10:00:00",
            finished_time="2026-01-02 10:00:30",
            duration_seconds=30.0,
            error_stage="mitm_capture",
            error_message="timeout",
        )

        self.assertTrue(mirror.mirror_failure(history=history))

        inserts = [
            statement
            for statement in cursor.statements
            if statement.sql.startswith("INSERT INTO")
        ]
        self.assertEqual(len(inserts), 1)
        self.assertTrue(inserts[0].sql.startswith("INSERT INTO AWA_FETCH_HISTORY"))
        self.assertEqual(inserts[0].params[7], "failed")
        self.assertEqual(inserts[0].params[11], "mitm_capture")
        self.assertEqual(inserts[0].params[12], "timeout")

    def test_failure_without_matching_ids_writes_nulls(self) -> None:
        cursor = FakeCursor(account_id=None, article_id=None)
        factory = RecordingFactory(cursor)
        mirror = DamengMetadataMirror(DM_CONFIG, connect_factory=factory)
        history = DamengHistoryRecord.failed(
            target_account_name="未知公众号",
            target_title="未知文章",
            target_link="https://mp.weixin.qq.com/s/unknown",
            started_time="2026-01-02 10:00:00",
            finished_time="2026-01-02 10:00:01",
            duration_seconds=1.0,
            error_stage="unknown",
            error_message="x",
        )

        self.assertTrue(mirror.mirror_failure(history=history))
        insert = next(
            statement
            for statement in cursor.statements
            if statement.sql.startswith("INSERT INTO AWA_FETCH_HISTORY")
        )
        self.assertIsNone(insert.params[0])
        self.assertIsNone(insert.params[1])


class MirrorErrorSwallowTests(unittest.TestCase):
    def test_write_error_is_swallowed_and_logged(self) -> None:
        cursor = FakeCursor(fail_on="INSERT INTO AWA_FETCH_HISTORY")
        factory = RecordingFactory(cursor)
        logger = _CapturingLogger()
        mirror = DamengMetadataMirror(DM_CONFIG, connect_factory=factory, logger=logger)

        ok = mirror.mirror_capture(
            account_name="日本国家旅游局",
            detail=make_detail(),
            article=make_article(),
            history=make_history(),
        )

        self.assertFalse(ok)
        self.assertTrue(any("失败" in message for message in logger.warnings))
        self.assertTrue(factory.cursor.closed)

    def test_connection_factory_error_is_swallowed(self) -> None:
        def boom(_config):
            raise ConnectionError("连不上达梦")

        logger = _CapturingLogger()
        mirror = DamengMetadataMirror(DM_CONFIG, connect_factory=boom, logger=logger)
        self.assertFalse(mirror.mirror_failure(history=make_history()))
        self.assertTrue(any("连不上" in message for message in logger.warnings))


class EnsureSchemaIdempotentTests(unittest.TestCase):
    def _schema_sql(self) -> str:
        return load_schema_sql(PROJECT_ROOT)

    def test_existing_tables_skip_create(self) -> None:
        tables = {
            "AWA_PUBLIC_ACCOUNTS": True,
            "AWA_PUBLIC_ARTICLES": True,
            "AWA_FETCH_HISTORY": True,
            "AWA_PUBLIC_ARTICLE_DETAIL": True,
        }
        cursor = FakeCursor(table_rows=tables)
        factory = RecordingFactory(cursor)

        created = initialize_dameng_schema(
            DM_CONFIG,
            self._schema_sql(),
            connect_factory=factory,
        )

        self.assertEqual(created, ())
        self.assertFalse(
            any(
                statement.sql.upper().startswith("CREATE ")
                for statement in cursor.statements
            )
        )

    def test_missing_table_creates_only_that_table(self) -> None:
        tables = {
            "AWA_PUBLIC_ACCOUNTS": True,
            "AWA_PUBLIC_ARTICLES": False,
            "AWA_FETCH_HISTORY": True,
            "AWA_PUBLIC_ARTICLE_DETAIL": True,
        }
        cursor = FakeCursor(table_rows=tables)
        factory = RecordingFactory(cursor)

        created = initialize_dameng_schema(
            DM_CONFIG,
            self._schema_sql(),
            connect_factory=factory,
        )

        create_statements = [
            statement
            for statement in cursor.statements
            if statement.sql.upper().startswith("CREATE TABLE")
        ]
        self.assertEqual(len(create_statements), 1)
        self.assertIn("AWA_PUBLIC_ARTICLES", create_statements[0].sql)
        self.assertIn("AWA_PUBLIC_ARTICLES", created)

    def test_missing_detail_table_creates_detail_with_indexes(self) -> None:
        tables = {
            "AWA_PUBLIC_ACCOUNTS": True,
            "AWA_PUBLIC_ARTICLES": True,
            "AWA_FETCH_HISTORY": True,
            "AWA_PUBLIC_ARTICLE_DETAIL": False,
        }
        cursor = FakeCursor(table_rows=tables, indexes_exist=False)
        factory = RecordingFactory(cursor)

        created = initialize_dameng_schema(
            DM_CONFIG,
            self._schema_sql(),
            connect_factory=factory,
        )

        create_statements = [
            statement.sql
            for statement in cursor.statements
            if statement.sql.upper().startswith("CREATE TABLE")
        ]
        self.assertEqual(len(create_statements), 1)
        self.assertIn("AWA_PUBLIC_ARTICLE_DETAIL", create_statements[0])
        self.assertIn("AWA_PUBLIC_ARTICLE_DETAIL", created)
        index_statements = [
            statement.sql
            for statement in cursor.statements
            if "INDEX" in statement.sql.upper()
            and "CREATE" in statement.sql.upper()
            and "AWA_PUBLIC_ARTICLE_DETAIL" in statement.sql.upper()
        ]
        self.assertEqual(len(index_statements), 2)
        self.assertTrue(
            any("UQ_AWA_DM_ARTICLE_DETAIL_ARTICLE" in sql for sql in index_statements)
        )
        self.assertTrue(any("IDX_AWA_DM_DETAIL_TITLE" in sql for sql in index_statements))

    def test_disabled_config_does_not_connect(self) -> None:
        cursor = FakeCursor()
        factory = RecordingFactory(cursor)
        created = initialize_dameng_schema(
            DISABLED_CONFIG,
            self._schema_sql(),
            connect_factory=factory,
        )
        self.assertEqual(created, ())
        self.assertEqual(factory.calls, 0)


class _CapturingLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def info(self, *_args, **_kwargs) -> None:
        return None

    def warning(self, message: str, *args, **_kwargs) -> None:
        self.warnings.append(str(message) % args if args else str(message))


if __name__ == "__main__":
    unittest.main()
