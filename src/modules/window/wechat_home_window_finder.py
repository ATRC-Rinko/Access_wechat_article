from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
import ctypes
import platform
from pathlib import Path
import time
from typing import Any

from src.modules.window.window_models import WindowInfo


EXPLICIT_HOME_TITLES = frozenset({"公众号", "服务号", "订阅号"})
GENERIC_WECHAT_TITLES = frozenset({"微信", "weixin", "wechat"})
WECHAT_HOME_PROCESS = "wechatappex.exe"
WECHAT_CHROME_CLASS_MARKER = "chrome_widgetwin"


class WechatHomeWindowFindTimeout(RuntimeError):
    """查找微信主页窗口超过配置时间。"""


class WechatHomeWindowMinimized(RuntimeError):
    """检测到微信主页窗口处于最小化状态。"""

    def __init__(self, window: WindowInfo) -> None:
        self.window = window
        super().__init__("微信主页窗口处于最小化状态")


def is_wechat_home_candidate(window: WindowInfo) -> bool:
    """判断窗口是否是可操作的公众号主页，而不是聊天窗或文章详情页。"""
    title = window.title.strip()
    normalized_title = title.lower()
    if not _is_visible_for_operation(window):
        return False
    if window.process_name.strip().lower() != WECHAT_HOME_PROCESS:
        return False
    if WECHAT_CHROME_CLASS_MARKER not in window.class_name.strip().lower():
        return False
    if title in EXPLICIT_HOME_TITLES:
        return True
    return normalized_title in GENERIC_WECHAT_TITLES


def score_wechat_home_candidate(window: WindowInfo) -> int:
    if not is_wechat_home_candidate(window):
        return -1
    return 10_000 if window.title.strip() in EXPLICIT_HOME_TITLES else 1_000


def find_wechat_home_window(
    *,
    enumerate_windows: Callable[[], Iterable[WindowInfo]] | None = None,
    timeout_seconds: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> WindowInfo | None:
    """选择最可信的微信公众账号主页窗口。"""
    enumerate_callback = enumerate_windows or enumerate_uia_windows
    deadline = (
        monotonic() + max(0.0, float(timeout_seconds))
        if timeout_seconds is not None
        else None
    )
    candidates: list[tuple[int, WindowInfo]] = []
    minimized_candidates: list[WindowInfo] = []
    for window in enumerate_callback():
        _raise_if_deadline_expired(deadline, monotonic)
        if not _is_wechat_shell_window(window):
            continue
        title = window.title.strip()
        normalized_title = title.lower()
        if window.is_minimized:
            if _has_home_like_title(window):
                minimized_candidates.append(window)
            continue
        if not _is_visible_for_operation(window):
            continue
        if title not in EXPLICIT_HOME_TITLES and normalized_title not in GENERIC_WECHAT_TITLES:
            continue
        score = score_wechat_home_candidate(window)
        if score >= 0:
            candidates.append((score, window))
    if not candidates:
        if minimized_candidates:
            minimized_candidates.sort(key=_minimized_candidate_score, reverse=True)
            raise WechatHomeWindowMinimized(minimized_candidates[0])
        return None
    candidates.sort(key=lambda item: (item[0], item[1].handle), reverse=True)
    return candidates[0][1]


def _is_wechat_shell_window(window: WindowInfo) -> bool:
    """只做轻量窗口外壳过滤，避免对无关窗口执行昂贵的 UIA 文章读取。"""
    if window.handle <= 0:
        return False
    if window.process_name.strip().lower() != WECHAT_HOME_PROCESS:
        return False
    return WECHAT_CHROME_CLASS_MARKER in window.class_name.strip().lower()


def _is_visible_for_operation(window: WindowInfo) -> bool:
    """只有可见且有有效区域的窗口才允许继续读取主页或文章卡片。"""
    if window.handle <= 0 or window.is_minimized:
        return False
    return window.visible and window.has_valid_rect


def _has_home_like_title(window: WindowInfo) -> bool:
    title = window.title.strip()
    return title in EXPLICIT_HOME_TITLES or title.lower() in GENERIC_WECHAT_TITLES


def _minimized_candidate_score(window: WindowInfo) -> tuple[int, int]:
    title_score = 10_000 if window.title.strip() in EXPLICIT_HOME_TITLES else 1_000
    return (title_score, window.handle)


def _raise_if_deadline_expired(
    deadline: float | None,
    monotonic: Callable[[], float],
) -> None:
    if deadline is not None and monotonic() > deadline:
        raise WechatHomeWindowFindTimeout("查找微信主页窗口超时")


def enumerate_uia_windows(
    auto_module: Any | None = None,
    *,
    user32: Any | None = None,
) -> list[WindowInfo]:
    """读取桌面顶层 UIA 窗口，并把顶层窗口内嵌的 Chromium 子窗口作为候选。

    微信 4.x 把公众号页面放进主窗口的 Chrome_WidgetWin_0 子控件，
    不再是独立的 WeChatAppEx 顶层窗口。
    """
    if platform.system() != "Windows":
        return []
    if auto_module is None:
        try:
            import uiautomation as auto_module
        except Exception:
            return []
    try:
        root = auto_module.GetRootControl()
        controls = root.GetChildren()
    except Exception:
        return []

    windows: list[WindowInfo] = []
    for control in controls or []:
        handle = _safe_int(_safe_get(control, "NativeWindowHandle", 0))
        process_id = _safe_int(_safe_get(control, "ProcessId", 0))
        rect = rect_to_tuple(_safe_get(control, "BoundingRectangle", None))
        is_offscreen = bool(_safe_get(control, "IsOffscreen", False))
        is_minimized = _is_minimized_window(handle, user32=user32)
        windows.append(
            WindowInfo(
                handle=handle,
                title=str(_safe_get(control, "Name", "") or ""),
                class_name=str(_safe_get(control, "ClassName", "") or ""),
                process_name=_process_name(process_id),
                rect=rect,
                visible=not is_offscreen,
                is_minimized=is_minimized,
                control=control,
            )
        )

        embedded = (
            _first_chromium_descendant(control)
            if _may_host_embedded_browser(control)
            else None
        )
        if embedded is not None and not is_minimized:
            embedded_rect = rect_to_tuple(
                _safe_get(embedded, "BoundingRectangle", None)
            )
            windows.append(
                WindowInfo(
                    # 句柄沿用顶层窗口：激活与前台校验都按顶层窗口进行。
                    handle=handle,
                    title=str(_safe_get(embedded, "Name", "") or ""),
                    class_name=str(_safe_get(embedded, "ClassName", "") or ""),
                    process_name=_process_name(
                        _safe_int(_safe_get(embedded, "ProcessId", 0))
                    ),
                    rect=embedded_rect,
                    visible=True,
                    is_minimized=False,
                    control=embedded,
                )
            )
    return windows


def _may_host_embedded_browser(control: Any) -> bool:
    """只有微信 4.x 的主窗口外壳（mmui）才可能是 Chromium 子窗口的宿主。"""
    class_name = str(_safe_get(control, "ClassName", "") or "").lower()
    if "mmui" in class_name:
        return True
    process_name = _process_name(_safe_int(_safe_get(control, "ProcessId", 0))).lower()
    return process_name == "weixin.exe"


def _first_chromium_descendant(
    control: Any,
    *,
    max_depth: int = 3,
) -> Any | None:
    """广度优先查找第一个可见的 Chromium 子控件。

    微信 4.x 的 Chrome_WidgetWin_0 通常就是主窗口的直接子控件，
    限制深度并提前返回，避免 UIA 全树遍历拖垮主页查找超时。
    """
    queue: deque[tuple[Any, int]] = deque([(control, 0)])
    while queue:
        node, depth = queue.popleft()
        if depth >= max_depth:
            continue
        try:
            children = node.GetChildren()
        except Exception:
            children = []
        for child in children or []:
            class_name = str(_safe_get(child, "ClassName", "") or "")
            if WECHAT_CHROME_CLASS_MARKER in class_name.lower():
                if not bool(_safe_get(child, "IsOffscreen", False)):
                    rect = rect_to_tuple(_safe_get(child, "BoundingRectangle", None))
                    if rect[2] > rect[0] and rect[3] > rect[1]:
                        return child
            queue.append((child, depth + 1))
    return None


def rect_to_tuple(rect: Any) -> tuple[int, int, int, int]:
    if isinstance(rect, (tuple, list)) and len(rect) == 4:
        return tuple(int(value) for value in rect)
    for names in (("left", "top", "right", "bottom"), ("Left", "Top", "Right", "Bottom")):
        values = [_safe_get(rect, name, None) for name in names]
        if all(value is not None for value in values):
            return tuple(int(value) for value in values)
    return (0, 0, 0, 0)


def _process_name(process_id: int) -> str:
    if process_id <= 0:
        return ""
    try:
        import psutil

        return Path(str(psutil.Process(process_id).name() or "")).name
    except Exception:
        return ""


def _is_minimized_window(handle: int, *, user32: Any | None = None) -> bool:
    if handle <= 0:
        return False
    try:
        resolved_user32 = user32 or ctypes.windll.user32
        return bool(resolved_user32.IsIconic(int(handle)))
    except Exception:
        return False


def _safe_get(value: Any, name: str, default: Any) -> Any:
    try:
        return getattr(value, name)
    except Exception:
        return default


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
