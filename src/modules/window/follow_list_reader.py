from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from src.modules.window.home_window_activation import WindowsHomeWindowGuard
from src.modules.window.wechat_home_window_finder import (
    WindowInfo,
    find_wechat_home_window,
)

MMUI_MAIN_WINDOW = "mmui::mainwindow"


class FollowAccountNotFoundError(RuntimeError):
    """关注页中没有找到指定公众号卡片。"""


class FollowPageNotOpenError(RuntimeError):
    """微信当前不在关注页，无法定位关注卡片。"""


def wechat_root_control() -> Any | None:
    """返回微信 4.x 主窗口 UIA 控件。

    兼容两种外壳：旧版顶层类名含 ``mmui``；新版（Qt 重写）顶层是
    ``Qt51514QWindowIcon``（进程 Weixin.exe），内嵌 ``Chrome_WidgetWin_0``
    浏览器子窗口。只要顶层进程是 Weixin.exe 且子树里有 Chromium 内嵌控件，
    就视为微信主窗口。
    """
    try:
        import uiautomation as auto
    except Exception:
        return None
    try:
        root = auto.GetRootControl()
        controls = root.GetChildren() or []
    except Exception:
        return None
    qt_shell: Any | None = None
    for control in controls:
        class_name = str(getattr(control, "ClassName", "") or "").lower()
        if "mmui" in class_name:
            return control
        if qt_shell is None and _is_weixin_shell(control):
            qt_shell = control
    return qt_shell


def _is_weixin_shell(control: Any) -> bool:
    """判断顶层控件是否为微信主窗口（Weixin.exe 且含 Chromium 内嵌子窗口）。"""
    try:
        import psutil

        process_name = Path(str(psutil.Process(int(getattr(control, "ProcessId", 0))).name())).name
    except Exception:
        return False
    if process_name.strip().lower() != "weixin.exe":
        return False
    return _has_chromium_descendant(control)


def _has_chromium_descendant(control: Any, max_depth: int = 3) -> bool:
    """广度优先判断子树（有限深度）中是否存在 Chrome_WidgetWin 控件。"""
    queue: list[tuple[Any, int]] = [(control, 0)]
    while queue:
        node, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        for child in _safe_children(node):
            class_name = str(getattr(child, "ClassName", "") or "").lower()
            if "chrome_widgetwin" in class_name:
                return True
            queue.append((child, depth + 1))
    return False


def find_follow_account_card(
    root: Any | None,
    account_name: str,
) -> Any | None:
    """在关注页中定位名称包含 account_name 的公众号卡片（ButtonControl）。

    4.x 微信「关注」页的每条关注是一个 ButtonControl，其 Name 或后代
    文本叶子包含公众号名。
    """
    if root is None or not account_name:
        return None
    target = str(account_name).strip()
    for control, _depth in _walk(root):
        if str(getattr(control, "ControlTypeName", "") or "").lower() != "buttoncontrol":
            continue
        if any(
            str(getattr(ct, "ControlTypeName", "") or "").lower() == "textcontrol"
            and target == str(getattr(ct, "Name", "") or "").strip()
            for ct in _safe_children(control)
        ):
            return control
    return None


def click_follow_account(
    account_name: str,
    *,
    wait_seconds: float = 15.0,
    poll_interval_seconds: float = 0.6,
    monotonic: Any = time.monotonic,
) -> WindowInfo:
    """从关注页定位指定公众号卡片并点击进入其主页。

    返回定位到的主页窗口（find_wechat_home_window）。若关注页未打开或
    卡片不存在或进入主页超时，抛出对应异常。
    """
    root = wechat_root_control()
    if root is None:
        raise FollowPageNotOpenError("未找到微信 4.x 主窗口")

    deadline = monotonic() + max(0.0, float(wait_seconds))
    while monotonic() <= deadline:
        card = find_follow_account_card(root, account_name)
        if card is not None:
            # 关注卡片点击依赖真实鼠标接触微信窗口；先将微信带到前台，避免
            # 点击落在覆盖层或非前台窗口上。
            home_window = _weixin_window_info(root)
            if home_window is not None:
                try:
                    WindowsHomeWindowGuard().activate(home_window)
                except Exception:
                    pass
            try:
                card.Click()
            except Exception as exc:
                raise RuntimeError(f"点击关注卡片失败：{exc}") from exc
            break
        time.sleep(float(poll_interval_seconds))
    else:
        raise FollowAccountNotFoundError(
            f"关注页中未找到公众号：{account_name}"
        )

    # 等待进入公众号主页（主页 document 名称/标题会变为账号名或匹配公众号）。
    return _wait_home_window(
        timeout_seconds=float(wait_seconds),
        poll_interval_seconds=float(poll_interval_seconds),
        monotonic=monotonic,
    )


def _weixin_window_info(root: Any) -> WindowInfo | None:
    """由 mmui 主控件构造用于前台激活的 WindowInfo。"""
    if root is None:
        return None
    handle = int(getattr(root, "NativeWindowHandle", 0) or 0)
    if handle <= 0:
        handle_pids = _safe_children(root)
        raw_handle = getattr(root, "Handle", 0)
        handle = int(raw_handle or 0)
    if handle <= 0:
        return None
    from src.modules.window.wechat_home_window_finder import enumerate_uia_windows
    for window in enumerate_uia_windows():
        if window.handle == handle:
            return window
    return WindowInfo(
        handle=handle,
        title=str(getattr(root, "Name", "") or ""),
        class_name=str(getattr(root, "ClassName", "") or ""),
        process_name="Weixin.exe",
        rect=(0, 0, 0, 0),
        visible=True,
        is_minimized=False,
        control=root,
    )


def _wait_home_window(
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    monotonic: Any = time.monotonic,
) -> WindowInfo:
    deadline = monotonic() + max(0.0, float(timeout_seconds))
    while monotonic() <= deadline:
        try:
            window = find_wechat_home_window(timeout_seconds=poll_interval_seconds)
        except Exception:
            window = None
        if window is not None:
            return window
        time.sleep(float(poll_interval_seconds))
    raise FollowAccountNotFoundError(
        "已点击关注卡片，但未在超时时间内定位到公众号主页"
    )


def _walk(control: Any, max_depth: int = 24) -> Any:
    """广度优先遍历 UIA 子树，逐个产出 (控件, 深度)。"""
    if control is None:
        return
    queue: list[tuple[Any, int]] = [(control, 0)]
    visited = 0
    while queue:
        node, depth = queue.pop(0)
        visited += 1
        yield node, depth
        if depth >= max_depth or visited > 50_000:
            continue
        for child in _safe_children(node):
            queue.append((child, depth + 1))


def _safe_children(control: Any) -> list[Any]:
    try:
        return list(control.GetChildren() or [])
    except Exception:
        return []


__all__ = [
    "FollowAccountNotFoundError",
    "FollowPageNotOpenError",
    "click_follow_account",
    "find_follow_account_card",
    "wechat_root_control",
]
