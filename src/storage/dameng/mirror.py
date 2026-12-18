from __future__ import annotations

import json
import logging
from threading import Lock
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from src.domain.models import ArticleDetail, ResourceManifest
from src.storage.dameng.connection import dameng_connection, is_duplicate_key_error
from src.storage.dameng.schema import initialize_dameng_schema
from src.storage.dameng.sql_script import load_schema_sql
from src.storage.repositories.article_repository import ArticleIndexWrite
from src.storage.repositories.fetch_history_repository import FetchHistoryWrite


# 达梦共享库表名固定使用 AWA_ 前缀，与 SQLite 业务表一一对应。
ACCOUNTS_TABLE = "AWA_PUBLIC_ACCOUNTS"
ARTICLES_TABLE = "AWA_PUBLIC_ARTICLES"
HISTORY_TABLE = "AWA_FETCH_HISTORY"
# 文章详情表只存在于达梦，SQLite 不建同名表。
DETAIL_TABLE = "AWA_PUBLIC_ARTICLE_DETAIL"

_ARTICLE_COLUMNS = (
    "ACCOUNT_ID",
    "ARTICLE_TITLE",
    "PUBLISHED_ARTICLE_TIME",
    "ARTICLE_LINK",
    "ARCHIVE_DIR",
    "RESOURCE_TYPES_JSON",
    "FIRST_COLLECTED_TIME",
    "LAST_COLLECTED_TIME",
    "CREATED_TIME",
    "UPDATED_TIME",
    "IP_LOCATION",
    "AUDIENCE_COUNT",
    "READ_COUNT",
    "LIKE_COUNT",
    "SHARE_COUNT",
    "RECOMMEND_COUNT",
    "COMMENT_COUNT",
    "COVER_IMAGE_URL",
)
# 更新时保留首次采集时间和创建时间，其余列随最新采集覆盖。
_ARTICLE_IMMUTABLE_COLUMNS = frozenset(
    {"ACCOUNT_ID", "ARTICLE_LINK", "FIRST_COLLECTED_TIME", "CREATED_TIME"}
)
_ARTICLE_UPDATE_COLUMNS = tuple(
    column for column in _ARTICLE_COLUMNS if column not in _ARTICLE_IMMUTABLE_COLUMNS
)
# 归档目录已有值时保留原值，与 SQLite ArticleRepository.upsert 行为一致。
_ARTICLE_UPDATE_SET_SQL = ",\n                ".join(
    "ARCHIVE_DIR = CASE WHEN TRIM(ARCHIVE_DIR) <> '' THEN ARCHIVE_DIR ELSE ? END"
    if column == "ARCHIVE_DIR"
    else f"{column} = ?"
    for column in _ARTICLE_UPDATE_COLUMNS
)

_DETAIL_COLUMNS = (
    "ARTICLE_ID",
    "ACCOUNT_NAME",
    "ARTICLE_TITLE",
    "AUTHOR",
    "PUBLISHED_ARTICLE_TIME",
    "ARTICLE_LINK",
    "IP_LOCATION",
    "AUDIENCE_COUNT",
    "READ_COUNT",
    "LIKE_COUNT",
    "SHARE_COUNT",
    "RECOMMEND_COUNT",
    "COMMENT_COUNT",
    "COVER_IMAGE_URL",
    "CONTENT_HTML",
    "CONTENT_TEXT",
    "CREATED_TIME",
    "UPDATED_TIME",
)
# 更新时保留 ARTICLE_ID 与首次创建时间，其余字段随最新采集整体覆盖（含正文）。
_DETAIL_UPDATE_COLUMNS = tuple(
    column
    for column in _DETAIL_COLUMNS
    if column not in {"ARTICLE_ID", "CREATED_TIME"}
)
_DETAIL_UPDATE_SQL = ",\n                ".join(
    f"{column} = ?" for column in _DETAIL_UPDATE_COLUMNS
)

# 单列 CLOB 的写入上限（字符）。实测达梦 CLOB 单条写入 400 万字符无截断；
# 这里仍保留上限，避免个别异常超长页面拖垮整次双写（超限才截断并告警）。
DETAIL_HTML_MAX_CHARS = 20_000_000
DETAIL_TEXT_MAX_CHARS = 2_000_000


_HISTORY_COLUMNS = (
    "ARTICLE_ID",
    "ACCOUNT_ID",
    "TARGET_ACCOUNT_NAME",
    "TARGET_TITLE",
    "TARGET_LINK",
    "TASK_TYPE",
    "RESOURCE_TYPES_JSON",
    "STATUS",
    "STARTED_TIME",
    "FINISHED_TIME",
    "DURATION_SECONDS",
    "ERROR_STAGE",
    "ERROR_MESSAGE",
    "OUTPUT_DIR",
    "CREATED_TIME",
    "UPDATED_TIME",
)


@dataclass(frozen=True, slots=True)
class DamengHistoryRecord:
    """写在 AWA_FETCH_HISTORY 的一行历史快照。

    字段与 SQLite ``FetchHistoryWrite`` 对齐；mirror 层只消费该快照，
    不直接依赖 SQLite 连接或仓储对象。
    """

    target_account_name: str = ""
    target_title: str = ""
    target_link: str = ""
    task_type: str = "article_capture"
    resource_types_json: str = "[]"
    status: str = "success"
    started_time: str = ""
    finished_time: str = ""
    duration_seconds: float = 0.0
    error_stage: str = ""
    error_message: str = ""
    output_dir: str = ""

    @classmethod
    def success(
        cls,
        *,
        target_account_name: str,
        target_title: str,
        target_link: str,
        resource_manifest: ResourceManifest | None,
        started_time: str,
        finished_time: str,
        duration_seconds: float,
        output_dir: str,
        task_type: str = "article_capture",
    ) -> "DamengHistoryRecord":
        return cls(
            target_account_name=target_account_name,
            target_title=target_title,
            target_link=target_link,
            task_type=task_type,
            resource_types_json=_manifest_json(resource_manifest),
            status="success",
            started_time=started_time,
            finished_time=finished_time,
            duration_seconds=max(0.0, float(duration_seconds)),
            output_dir=output_dir,
        )

    @classmethod
    def failed(
        cls,
        *,
        target_account_name: str,
        target_title: str,
        target_link: str,
        started_time: str,
        finished_time: str,
        duration_seconds: float,
        error_stage: str,
        error_message: str,
        task_type: str = "article_capture",
    ) -> "DamengHistoryRecord":
        return cls(
            target_account_name=target_account_name,
            target_title=target_title,
            target_link=target_link,
            task_type=task_type,
            status="failed",
            started_time=started_time,
            finished_time=finished_time,
            duration_seconds=max(0.0, float(duration_seconds)),
            error_stage=str(error_stage or ""),
            error_message=str(error_message or ""),
        )


class DamengMetadataMirror:
    """把 SQLite 主库的采集元数据额外同步到达梦（双写）。

    设计约束：
    - 每次写入单独开连接，进程内多线程安全，写入频率低；
    - 所有公开方法吞掉异常并 ``logger.warning``，绝不向采集主链抛错；
    - ``config.enabled=False`` 时所有方法直接 no-op，不产生任何连接。
    """

    def __init__(
        self,
        config: Any,
        *,
        connect_factory: Callable[[Any], Any] | None = None,
        logger: logging.Logger | None = None,
        project_root: str | Path | None = None,
        schema_sql: str | None = None,
    ) -> None:
        self._config = config
        self._connect_factory = connect_factory
        self._logger = logger or logging.getLogger("awa.dameng")
        self._project_root = Path(project_root).resolve() if project_root is not None else None
        self._schema_sql = schema_sql
        self._schema_ready = False
        # 建表失败后至少间隔这么久才重试，避免每篇文章都阻塞在连接超时上。
        self._schema_retry_after = 0.0
        self._schema_retry_interval_seconds = 60.0
        # 采集线程与 Huey worker 可能并发触发首次建表，这里串行化。
        self._schema_lock = Lock()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self._config, "enabled", False))

    # ---------------------------------------------------------------- 建表
    def ensure_schema(self) -> bool:
        """确保达梦三表存在；幂等，失败只告警并返回 False。"""
        if not self.enabled:
            return False
        with self._schema_lock:
            if self._schema_ready:
                return True
            return self._initialize_schema_locked()

    def _initialize_schema_locked(self) -> bool:
        try:
            sql_text = self._schema_sql
            if sql_text is None:
                if self._project_root is None:
                    raise RuntimeError("未提供 project_root，无法定位达梦建表脚本")
                sql_text = load_schema_sql(self._project_root)
            created = initialize_dameng_schema(
                self._config,
                sql_text,
                connect_factory=self._connect_factory,
            )
            self._schema_ready = True
            if created:
                self._logger.info("达梦建表完成，新建对象：%s", ", ".join(created))
            return True
        except Exception as exc:
            self._logger.warning("达梦建表失败（不影响本地主库）：%s: %s", type(exc).__name__, exc)
            return False

    # ---------------------------------------------------------------- 成功双写
    def mirror_capture(
        self,
        *,
        account_name: str,
        detail: ArticleDetail,
        article: ArticleIndexWrite,
        history: DamengHistoryRecord,
        content_html: str = "",
        content_text: str = "",
    ) -> bool:
        """一次写入四表：账号/文章 UPSERT、文章详情 UPSERT、成功历史 INSERT。

        ``content_html`` 为文章原始 HTML 全文，``content_text`` 为正文纯文本；
        详情表按 ARTICLE_ID UPSERT，重复采集时整体覆盖正文。
        """
        if not self.enabled:
            return False
        # 启动时建表失败（例如网络抖动）时，首次写入前再尝试一次。
        self._ensure_schema_before_write()
        account_name = str(account_name or detail.account_name or "").strip()
        # 与 SQLite 主库一致：文章唯一身份使用微信短链。
        article_link = (
            str(detail.article_short_link or detail.article_link or "").strip()
        )
        collected_time = str(history.finished_time or history.started_time or "").strip()
        if not account_name:
            self._logger.warning("达梦同步跳过：公众号名称为空")
            return False
        if not collected_time:
            self._logger.warning("达梦同步跳过：缺少采集时间")
            return False

        resource_types_json = _manifest_json(article.resource_manifest)

        def operation(_conn: Any, cur: Any) -> None:
            account_id = self._upsert_account(cur, account_name, collected_time)
            article_id: int | None = None
            if article_link:
                article_values = {
                    "ACCOUNT_ID": account_id,
                    "ARTICLE_TITLE": detail.article_title.strip(),
                    "PUBLISHED_ARTICLE_TIME": detail.published_article_time.strip(),
                    "ARTICLE_LINK": article_link,
                    "ARCHIVE_DIR": str(article.archive_dir or "").strip(),
                    "RESOURCE_TYPES_JSON": resource_types_json,
                    "FIRST_COLLECTED_TIME": collected_time,
                    "LAST_COLLECTED_TIME": collected_time,
                    "CREATED_TIME": collected_time,
                    "UPDATED_TIME": collected_time,
                    "IP_LOCATION": str(detail.ip_location or "").strip(),
                    "AUDIENCE_COUNT": detail.audience_count,
                    "READ_COUNT": detail.read_count,
                    "LIKE_COUNT": detail.like_count,
                    "SHARE_COUNT": detail.share_count,
                    "RECOMMEND_COUNT": detail.recommend_count,
                    "COMMENT_COUNT": detail.comment_count,
                    "COVER_IMAGE_URL": str(detail.cover_image_url or "").strip(),
                }
                article_id = self._upsert_article(cur, article_values)
            elif history.status == "success":
                self._logger.warning("达梦同步：文章链接为空，仅写入账号与历史")

            if article_id is not None:
                html_chars = len(content_html or "")
                if html_chars > DETAIL_HTML_MAX_CHARS:
                    self._logger.warning(
                        "达梦文章正文超长已截断：%d -> %d 字符",
                        html_chars,
                        DETAIL_HTML_MAX_CHARS,
                    )
                detail_values = {
                    "ARTICLE_ID": article_id,
                    "ACCOUNT_NAME": account_name,
                    "ARTICLE_TITLE": detail.article_title.strip(),
                    "AUTHOR": str(detail.author or "").strip(),
                    "PUBLISHED_ARTICLE_TIME": detail.published_article_time.strip(),
                    "ARTICLE_LINK": article_link,
                    "IP_LOCATION": str(detail.ip_location or "").strip(),
                    "AUDIENCE_COUNT": detail.audience_count,
                    "READ_COUNT": detail.read_count,
                    "LIKE_COUNT": detail.like_count,
                    "SHARE_COUNT": detail.share_count,
                    "RECOMMEND_COUNT": detail.recommend_count,
                    "COMMENT_COUNT": detail.comment_count,
                    "COVER_IMAGE_URL": str(detail.cover_image_url or "").strip(),
                    "CONTENT_HTML": _clip_text(content_html, DETAIL_HTML_MAX_CHARS),
                    "CONTENT_TEXT": _clip_text(content_text, DETAIL_TEXT_MAX_CHARS),
                    "CREATED_TIME": collected_time,
                    "UPDATED_TIME": collected_time,
                }
                # 详情表是附加数据：写入失败只告警，不影响账号/文章/历史三表事务。
                # 达梦按语句级回滚，失败语句不会污染同事务后续写入。
                try:
                    self._upsert_detail(cur, detail_values)
                except Exception as exc:
                    self._logger.warning(
                        "达梦文章详情写入失败（不影响其他表）：%s: %s",
                        type(exc).__name__,
                        exc,
                    )

            self._insert_history(
                cur,
                history,
                article_id=article_id,
                account_id=account_id,
                default_link=article_link,
            )

        return self._run(operation, "采集成功双写")

    # ---------------------------------------------------------------- 失败双写
    def mirror_failure(self, *, history: DamengHistoryRecord) -> bool:
        """只写 AWA_FETCH_HISTORY（STATUS='failed'），ID 按名称/链接尽力回查。"""
        if not self.enabled:
            return False
        self._ensure_schema_before_write()
        account_name = str(history.target_account_name or "").strip()
        link = str(history.target_link or "").strip()

        def operation(_conn: Any, cur: Any) -> None:
            account_id = self._find_account_id(cur, account_name) if account_name else None
            article_id = (
                self._find_article_id(cur, account_id, link)
                if account_id is not None and link
                else None
            )
            self._insert_history(
                cur,
                history,
                article_id=article_id,
                account_id=account_id,
                default_link=link,
            )

        return self._run(operation, "采集失败双写")

    # ---------------------------------------------------------------- 内部实现
    def _ensure_schema_before_write(self) -> None:
        if self._schema_ready or not getattr(self._config, "init_schema", True):
            return
        if time.monotonic() < self._schema_retry_after:
            return
        if not self.ensure_schema():
            self._schema_retry_after = time.monotonic() + self._schema_retry_interval_seconds

    def _run(self, operation: Callable[[Any, Any], None], action: str) -> bool:
        try:
            with dameng_connection(self._config, connect_factory=self._connect_factory) as (
                conn,
                cur,
            ):
                operation(conn, cur)
            return True
        except Exception as exc:
            # 双写失败必须降级为告警：本地 SQLite 主库与采集流程不受影响。
            self._logger.warning(
                "达梦%s失败（不影响本地主库）：%s: %s",
                action,
                type(exc).__name__,
                exc,
            )
            return False

    def _upsert_account(self, cur: Any, account_name: str, now: str) -> int:
        """账号 UPSERT：先 UPDATE，未命中再 INSERT（唯一索引兜底并发）。"""
        cur.execute(
            f"UPDATE {ACCOUNTS_TABLE} SET UPDATED_TIME=? WHERE ACCOUNT_NAME=?",
            (now, account_name),
        )
        if int(getattr(cur, "rowcount", 0) or 0) == 0:
            try:
                cur.execute(
                    f"INSERT INTO {ACCOUNTS_TABLE}(ACCOUNT_NAME, CREATED_TIME, UPDATED_TIME) "
                    "VALUES (?, ?, ?)",
                    (account_name, now, now),
                )
            except Exception as exc:
                # 并发插入撞唯一索引时回退为更新，不影响事务。
                if not is_duplicate_key_error(exc):
                    raise
                cur.execute(
                    f"UPDATE {ACCOUNTS_TABLE} SET UPDATED_TIME=? WHERE ACCOUNT_NAME=?",
                    (now, account_name),
                )
        return self._find_account_id(cur, account_name) or 0

    def _find_account_id(self, cur: Any, account_name: str) -> int | None:
        cur.execute(
            f"SELECT ID FROM {ACCOUNTS_TABLE} WHERE ACCOUNT_NAME=?",
            (account_name,),
        )
        row = cur.fetchone()
        return int(row[0]) if row is not None else None

    def _upsert_article(self, cur: Any, values: Mapping[str, Any]) -> int:
        """文章 UPSERT：按 (ACCOUNT_ID, ARTICLE_LINK) 先 UPDATE，未命中再 INSERT。"""
        account_id = int(values["ACCOUNT_ID"])
        article_link = str(values["ARTICLE_LINK"])
        update_values = tuple(values[column] for column in _ARTICLE_UPDATE_COLUMNS)
        cur.execute(
            f"UPDATE {ARTICLES_TABLE} SET\n                {_ARTICLE_UPDATE_SET_SQL}\n"
            " WHERE ACCOUNT_ID=? AND ARTICLE_LINK=?",
            (*update_values, account_id, article_link),
        )
        if int(getattr(cur, "rowcount", 0) or 0) == 0:
            insert_sql = (
                f"INSERT INTO {ARTICLES_TABLE}("
                + ", ".join(_ARTICLE_COLUMNS)
                + ") VALUES ("
                + ", ".join("?" for _ in _ARTICLE_COLUMNS)
                + ")"
            )
            try:
                cur.execute(insert_sql, tuple(values[column] for column in _ARTICLE_COLUMNS))
            except Exception as exc:
                if not is_duplicate_key_error(exc):
                    raise
                cur.execute(
                    f"UPDATE {ARTICLES_TABLE} SET\n                {_ARTICLE_UPDATE_SET_SQL}\n"
                    " WHERE ACCOUNT_ID=? AND ARTICLE_LINK=?",
                    (*update_values, account_id, article_link),
                )
        article_id = self._find_article_id(cur, account_id, article_link)
        if article_id is None:
            raise LookupError(f"达梦文章 UPSERT 后未找到记录：{account_id}/{article_link}")
        return article_id

    def _upsert_detail(self, cur: Any, values: Mapping[str, Any]) -> None:
        """详情 UPSERT：按 ARTICLE_ID 先 UPDATE，未命中再 INSERT（唯一索引兜底并发）。"""
        article_id = int(values["ARTICLE_ID"])
        update_values = tuple(values[column] for column in _DETAIL_UPDATE_COLUMNS)
        cur.execute(
            f"UPDATE {DETAIL_TABLE} SET\n                {_DETAIL_UPDATE_SQL}\n"
            " WHERE ARTICLE_ID=?",
            (*update_values, article_id),
        )
        if int(getattr(cur, "rowcount", 0) or 0) == 0:
            insert_sql = (
                f"INSERT INTO {DETAIL_TABLE}("
                + ", ".join(_DETAIL_COLUMNS)
                + ") VALUES ("
                + ", ".join("?" for _ in _DETAIL_COLUMNS)
                + ")"
            )
            try:
                cur.execute(insert_sql, tuple(values[column] for column in _DETAIL_COLUMNS))
            except Exception as exc:
                if not is_duplicate_key_error(exc):
                    raise
                cur.execute(
                    f"UPDATE {DETAIL_TABLE} SET\n                {_DETAIL_UPDATE_SQL}\n"
                    " WHERE ARTICLE_ID=?",
                    (*update_values, article_id),
                )

    def _find_article_id(
        self,
        cur: Any,
        account_id: int | None,
        article_link: str,
    ) -> int | None:
        if account_id is None or not article_link:
            return None
        cur.execute(
            f"SELECT ID FROM {ARTICLES_TABLE} WHERE ACCOUNT_ID=? AND ARTICLE_LINK=?",
            (int(account_id), article_link),
        )
        row = cur.fetchone()
        return int(row[0]) if row is not None else None

    def _insert_history(
        self,
        cur: Any,
        history: DamengHistoryRecord,
        *,
        article_id: int | None,
        account_id: int | None,
        default_link: str,
    ) -> None:
        finished_time = str(history.finished_time or history.started_time or "")
        cur.execute(
            f"INSERT INTO {HISTORY_TABLE}("
            + ", ".join(_HISTORY_COLUMNS)
            + ") VALUES ("
            + ", ".join("?" for _ in _HISTORY_COLUMNS)
            + ")",
            (
                article_id,
                account_id,
                str(history.target_account_name or ""),
                str(history.target_title or ""),
                str(history.target_link or default_link or ""),
                str(history.task_type or "article_capture"),
                str(history.resource_types_json or "[]"),
                str(history.status or "success"),
                str(history.started_time or ""),
                str(history.finished_time or ""),
                max(0.0, float(history.duration_seconds or 0.0)),
                str(history.error_stage or ""),
                str(history.error_message or ""),
                str(history.output_dir or ""),
                finished_time,
                finished_time,
            ),
        )


def dameng_history_from_fetch_write(history: FetchHistoryWrite) -> DamengHistoryRecord:
    """把 SQLite 历史写入对象转换为达梦历史快照，保证双写字段一致。"""
    return DamengHistoryRecord(
        target_account_name=history.target_account_name,
        target_title=history.target_title,
        target_link=history.target_link,
        task_type=history.task_type,
        resource_types_json=_manifest_json(history.resource_manifest),
        status=history.status.value,
        started_time=history.started_time,
        finished_time=history.finished_time,
        duration_seconds=history.duration_seconds,
        error_stage=history.error_stage,
        error_message=history.error_message,
        output_dir=history.output_dir,
    )


def _manifest_json(manifest: ResourceManifest | None) -> str:
    values = () if manifest is None else manifest.to_json_values()
    return json.dumps(list(values), ensure_ascii=False, separators=(",", ":"))


def _clip_text(value: Any, max_chars: int) -> str:
    """把正文裁剪到指定字符上限；空值统一写空串而不是 NULL。"""
    text = str(value or "")
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars]
    return text


__all__ = [
    "DETAIL_TABLE",
    "DamengHistoryRecord",
    "DamengMetadataMirror",
    "dameng_history_from_fetch_write",
]
