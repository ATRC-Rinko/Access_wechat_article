from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Callable, Iterator

logger = logging.getLogger("awa.dameng")


class DamengDriverUnavailableError(RuntimeError):
    """dmPython 未安装或无法导入。"""


def _default_connect_factory(config: Any) -> Any:
    """惰性导入 dmPython 并建立连接。

    只在真正需要连接时才导入，保证未安装驱动时仍可启动主程序；
    单测通过注入 ``connect_factory`` 替换该默认实现。
    """
    try:
        import dmPython  # noqa: PLC0415 - 惰性导入是有意为之
    except ImportError as exc:  # pragma: no cover - 依赖已安装时走不到
        raise DamengDriverUnavailableError(
            "未安装 dmPython，无法写入达梦数据库；请先执行 uv pip install dmPython"
        ) from exc

    kwargs: dict[str, Any] = {
        "user": config.user,
        "password": config.password,
        "server": config.server,
        "port": int(config.port),
    }
    # dmPython 默认按 Windows ANSI 代码页（GBK）转换字符串，文章 HTML 里的
    # U+200B 等字符会抛 UnicodeEncodeError；显式指定 UTF-8 客户端编码。
    # 旧版驱动不认识 local_code 时会抛 TypeError，此时退回驱动默认行为。
    local_code = getattr(dmPython, "PG_UTF8", None)
    if local_code is not None:
        kwargs["local_code"] = local_code
    timeout = float(getattr(config, "connect_timeout_seconds", 0) or 0)
    if timeout > 0:
        # dmPython 只接受整数秒的 connection_timeout。
        kwargs["connection_timeout"] = max(1, int(round(timeout)))
    try:
        return dmPython.connect(**kwargs)
    except (TypeError, SystemError):
        # 旧版驱动不接受 local_code（dmPython 对未知参数抛 TypeError/SystemError）：
        # 去掉该参数后按驱动默认编码重连，其余错误照常抛出。
        if "local_code" not in kwargs:
            raise
        kwargs.pop("local_code")
        return dmPython.connect(**kwargs)


@contextmanager
def dameng_connection(
    config: Any,
    *,
    connect_factory: Callable[[Any], Any] | None = None,
) -> Iterator[tuple[Any, Any]]:
    """打开一次达梦连接并返回 ``(conn, cur)``。

    达梦默认非 autocommit：正常退出时显式提交，异常时回滚，最后一定关闭。
    调用方负责在 block 内执行 SQL；所有异常都会向上抛出，由上层决定是否降级。
    """
    if not getattr(config, "enabled", False):
        raise RuntimeError("达梦同步未启用，不能建立连接")

    factory = connect_factory or _default_connect_factory
    conn = factory(config)
    cur = conn.cursor()
    try:
        yield conn, cur
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # pragma: no cover - 回滚失败时保留原始异常
            logger.warning("达梦回滚失败", exc_info=True)
        raise
    finally:
        try:
            cur.close()
        finally:
            conn.close()


def is_duplicate_key_error(exc: BaseException) -> bool:
    """达梦唯一约束冲突的错误码为 -6602（异常对象本身不带 code 属性）。"""
    text = str(exc)
    return "-6602" in text or "唯一性约束" in text


__all__ = [
    "DamengDriverUnavailableError",
    "dameng_connection",
    "is_duplicate_key_error",
]
