from __future__ import annotations

import logging
from typing import Any, Callable, Iterable

from src.storage.dameng.connection import dameng_connection, is_duplicate_key_error
from src.storage.dameng.sql_script import (
    DamengSchemaPlan,
    DamengSchemaStatement,
    build_schema_plan,
)


logger = logging.getLogger("awa.dameng")

# 达梦在建表时会自动生成同名或 INDEXxxxxxxx 的聚簇索引，无法靠“同表是否已有任何索引”
# 判断显式索引是否存在；这里直接按索引名查询。
_OBJECT_EXISTS_SQL = "SELECT {name_column} FROM all_{kind} WHERE owner=? AND {name_column}=?"


class DamengSchemaError(RuntimeError):
    """达梦建表脚本或初始化过程失败。"""


def _schema_owner(config: Any) -> str:
    owner = str(getattr(config, "schema", "") or getattr(config, "user", "") or "").strip()
    if not owner:
        raise DamengSchemaError("达梦配置缺少 schema/user，无法定位表所属模式")
    return owner.upper()


def _object_exists(cur: Any, *, owner: str, name: str, kind: str) -> bool:
    """查询 all_tables / all_indexes 判断对象是否已存在。"""
    if kind == "tables":
        sql = _OBJECT_EXISTS_SQL.format(name_column="table_name", kind=kind)
    elif kind == "indexes":
        sql = _OBJECT_EXISTS_SQL.format(name_column="index_name", kind=kind)
    else:  # pragma: no cover - 内部调用只使用上述两类
        raise ValueError(f"不支持的对象类型：{kind}")
    cur.execute(sql, (owner, name.upper()))
    return cur.fetchone() is not None


def _read_existing_tables(cur: Any, owner: str, table_names: Iterable[str]) -> set[str]:
    names = tuple(name.upper() for name in table_names)
    if not names:
        return set()
    placeholders = ",".join("?" for _ in names)
    cur.execute(
        f"SELECT table_name FROM all_tables WHERE owner=? AND table_name IN ({placeholders})",
        (owner, *names),
    )
    return {str(row[0]).upper() for row in cur.fetchall()}


def _execute_statement(cur: Any, statement: DamengSchemaStatement) -> None:
    cur.execute(statement.sql)


def ensure_schema_objects(
    cur: Any,
    *,
    owner: str,
    plans: Iterable[DamengSchemaPlan],
) -> tuple[str, ...]:
    """按计划补建缺失的表和索引，返回本次实际执行的语句对象名。

    - 表缺失：执行建表语句，并补齐该表名下缺失的索引；
    - 表已存在：跳过建表，只为缺失的索引补建（例如上次中断）。
    """
    plan_list = tuple(plans)
    existing_tables = _read_existing_tables(
        cur,
        owner,
        (plan.table_name for plan in plan_list),
    )
    created: list[str] = []
    for plan in plan_list:
        table_exists = plan.table_name in existing_tables
        for statement in plan.statements:
            if statement.is_create_table:
                if table_exists:
                    continue
                _execute_statement(cur, statement)
                created.append(statement.object_name)
                table_exists = True
                continue

            if _object_exists(cur, owner=owner, name=statement.object_name, kind="indexes"):
                continue
            try:
                _execute_statement(cur, statement)
                created.append(statement.object_name)
            except Exception as exc:  # 索引名被其他表占用时只告警，不阻塞主流程
                if is_duplicate_key_error(exc):
                    logger.warning("达梦索引已存在，跳过：%s", statement.object_name)
                    continue
                raise
    return tuple(created)


def initialize_dameng_schema(
    config: Any,
    sql_text: str,
    *,
    connect_factory: Callable[[Any], Any] | None = None,
) -> tuple[str, ...]:
    """建立达梦三表；已存在的表和索引跳过，保证幂等。

    返回本次实际创建的对象名（表名/索引名），便于日志和验证。
    ``config.enabled=False`` 时直接返回空元组。
    """
    if not getattr(config, "enabled", False):
        return ()

    owner = _schema_owner(config)
    plans = build_schema_plan(sql_text)
    with dameng_connection(config, connect_factory=connect_factory) as (_conn, cur):
        return ensure_schema_objects(cur, owner=owner, plans=plans)


__all__ = [
    "DamengSchemaError",
    "ensure_schema_objects",
    "initialize_dameng_schema",
]
