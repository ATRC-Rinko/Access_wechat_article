from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


# 只匹配本脚本内受控的 DDL 语句类型；不做通用 SQL 解析。
# 语句已按分号拆分，这里只需识别前缀；函数式列类型里的括号无需展开。
_CREATE_TABLE_PATTERN = re.compile(
    r"^CREATE\s+TABLE\s+(?P<name>[A-Za-z0-9_]+)",
    re.IGNORECASE,
)
_CREATE_INDEX_PATTERN = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?P<name>[A-Za-z0-9_]+)\s+ON\s+(?P<table>[A-Za-z0-9_]+)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class DamengSchemaStatement:
    """达梦建表脚本中一条可独立执行的语句及其归属。"""

    sql: str
    table_name: str
    is_create_table: bool
    object_name: str
    is_unique: bool = False


@dataclass(frozen=True, slots=True)
class DamengSchemaPlan:
    """按表分组后的建表计划，便于“缺哪张建哪张”。"""

    table_name: str
    statements: tuple[DamengSchemaStatement, ...]


def split_sql_statements(sql_text: str) -> tuple[str, ...]:
    """按分号拆分 DDL 语句并去掉 ``--`` 行注释。"""
    cleaned_lines: list[str] = []
    for line in str(sql_text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        cleaned_lines.append(line)
    cleaned = "\n".join(cleaned_lines)
    return tuple(
        statement.strip()
        for statement in cleaned.split(";")
        if statement.strip()
    )


def build_schema_plan(sql_text: str) -> tuple[DamengSchemaPlan, ...]:
    """把建表脚本拆成“表 -> 语句列表”的执行计划。

    表语句和它名下的索引语句归为一组；只有该表缺失时才整组执行，
    保证已存在的表不会被重复 CREATE。
    """
    statements = split_sql_statements(sql_text)
    table_order: list[str] = []
    grouped: dict[str, list[DamengSchemaStatement]] = {}
    orphan_statements: list[DamengSchemaStatement] = []

    for sql in statements:
        table_match = _CREATE_TABLE_PATTERN.match(sql)
        if table_match:
            table_name = table_match.group("name").upper()
            if table_name not in grouped:
                grouped[table_name] = []
                table_order.append(table_name)
            grouped[table_name].append(
                DamengSchemaStatement(
                    sql=sql,
                    table_name=table_name,
                    is_create_table=True,
                    object_name=table_name,
                )
            )
            continue

        index_match = _CREATE_INDEX_PATTERN.match(sql)
        if index_match:
            table_name = index_match.group("table").upper()
            if table_name in grouped:
                grouped[table_name].append(
                    DamengSchemaStatement(
                        sql=sql,
                        table_name=table_name,
                        is_create_table=False,
                        object_name=index_match.group("name").upper(),
                        is_unique=bool(
                            re.match(r"CREATE\s+UNIQUE\s+INDEX", sql, re.IGNORECASE)
                        ),
                    )
                )
                continue
        orphan_statements.append(
            DamengSchemaStatement(
                sql=sql,
                table_name="",
                is_create_table=False,
                object_name="",
            )
        )

    plans = [
        DamengSchemaPlan(table_name=table_name, statements=tuple(grouped[table_name]))
        for table_name in table_order
    ]
    if orphan_statements:
        raise ValueError(
            "建表脚本存在无法归属到表的语句："
            + "；".join(statement.sql[:60] for statement in orphan_statements)
        )
    return tuple(plans)


def schema_table_names(sql_text: str) -> tuple[str, ...]:
    """读取脚本中声明的表名（大写），用于启动自检和单元测试。"""
    return tuple(plan.table_name for plan in build_schema_plan(sql_text))


def load_schema_sql(project_root: str | Path, *, file_name: str = "create_awa_dm.sql") -> str:
    """读取达梦建表脚本；路径固定，不做目录扫描。"""
    path = Path(project_root).resolve() / "data/sql/create_script" / file_name
    if not path.is_file():
        raise FileNotFoundError(f"达梦建表脚本不存在：{path}")
    sql = path.read_text(encoding="utf-8")
    if not sql.strip():
        raise ValueError(f"达梦建表脚本为空：{path}")
    return sql


__all__ = [
    "DamengSchemaPlan",
    "DamengSchemaStatement",
    "build_schema_plan",
    "load_schema_sql",
    "schema_table_names",
    "split_sql_statements",
]
