from __future__ import annotations

import ctypes
from dataclasses import dataclass
import platform
import time
from typing import Any, Callable

from src.domain.models import ArticleTarget


WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001


@dataclass(frozen=True, slots=True)
class ClickResult:
    method: str
    target_handle: int
    click_x: int
    click_y: int
    native_error: str = ""


class ArticleClicker:
    """对已刷新确认的文章目标执行一次窗口消息点击。"""

    def __init__(
        self,
        *,
        native_click: Callable[[int, int, int], None] | None = None,
        uia_click: Callable[[Any], None] | None = None,
        screen_click: Callable[..., None] | None = None,
    ) -> None:
        self._native_click = native_click or _post_message_click
        # 兼容旧工厂/测试注入参数，但主页点击不再调用 UIA Click 或系统鼠标。
        del uia_click, screen_click

    def click(self, target: ArticleTarget) -> ClickResult:
        return self.click_point(
            target.home_window_handle,
            target.click_x,
            target.click_y,
        )

    def click_point(
        self,
        home_window_handle: int,
        click_x: int,
        click_y: int,
    ) -> ClickResult:
        """向微信主页的指定屏幕坐标发出一次点击。

        微信 4.x 的 mmui 主页对 Win32 PostMessage 合成点击消息不响应，
        因此改用真实鼠标点击（移动物理鼠标并触发 click），称为 real_mouse。
        """
        self._require_windows()
        try:
            _real_mouse_click_to_foreground(
                int(home_window_handle),
                int(click_x),
                int(click_y),
            )
            return ClickResult(
                method="real_mouse",
                target_handle=int(home_window_handle),
                click_x=int(click_x),
                click_y=int(click_y),
            )
        except Exception as native_error:
            raise RuntimeError(f"真实鼠标点击失败：{native_error}") from native_error

    def _require_windows(self) -> None:
        if platform.system() != "Windows":
            raise OSError("点击仅支持 Windows")


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _post_message_click(hwnd: int, screen_x: int, screen_y: int) -> None:
    if platform.system() != "Windows":
        raise OSError("Win32 点击仅支持 Windows")
    if hwnd <= 0:
        raise ValueError("点击目标 hwnd 不能为空")
    user32 = ctypes.windll.user32
    screen_point = _Point(int(screen_x), int(screen_y))
    setter, previous_context = _enter_per_monitor_dpi_context(user32)
    try:
        # UIA 给出物理坐标；WindowFromPoint 也必须在同一个 DPI 坐标域内执行。
        target_hwnd = _resolve_click_message_target(user32, int(hwnd), screen_point)
        point = _Point(screen_point.x, screen_point.y)
        if not user32.ScreenToClient(target_hwnd, ctypes.byref(point)):
            raise RuntimeError("屏幕坐标转换为窗口坐标失败")
    finally:
        _restore_dpi_context(setter, previous_context)
    lparam = (point.y & 0xFFFF) << 16 | (point.x & 0xFFFF)
    if not user32.PostMessageW(target_hwnd, WM_MOUSEMOVE, 0, lparam):
        raise RuntimeError("发送鼠标移动消息失败")
    time.sleep(0.02)
    if not user32.PostMessageW(target_hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam):
        raise RuntimeError("发送鼠标按下消息失败")
    time.sleep(0.04)
    if not user32.PostMessageW(target_hwnd, WM_LBUTTONUP, 0, lparam):
        raise RuntimeError("发送鼠标释放消息失败")
    # Chromium 会异步处理合成鼠标消息，短暂等待可避免标题轮询先于导航开始。
    time.sleep(0.25)


def _real_mouse_click_to_foreground(
    hwnd: int,
    screen_x: int,
    screen_y: int,
) -> None:
    """先将微信主页带到前台，再把物理鼠标移到坐标并真实点击。

    微信 4.x 的 mmui 主页对后台 PostMessage 点击不响应，只能真实移动
    鼠标触发。调用方应确认前台抢占可接受（独立采集机器上无用户输入冲突）。
    """
    if platform.system() != "Windows":
        raise OSError("真实鼠标点击仅支持 Windows")
    if hwnd <= 0:
        raise ValueError("点击目标 hwnd 不能为空")
    user32 = ctypes.windll.user32
    _activate_window(user32, int(hwnd))
    # UIA 给的是物理坐标，DPI=100% 时与屏幕坐标一致。
    user32.SetCursorPos(int(screen_x), int(screen_y))
    time.sleep(0.05)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
    time.sleep(0.05)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
    time.sleep(0.1)


def _activate_window(user32: Any, handle: int) -> None:
    """激活窗口到前台，供真实鼠标点击命中。

    仅在窗口最小化时才 SW_RESTORE；已最大化或正常显示时不动窗口大小。
    否则 SW_RESTORE 会把最大化窗口还原成小窗口，导致点击坐标错位、
    点击落空（表现为“未检测到已打开的文章标签”）。
    """
    try:
        if bool(user32.IsIconic(int(handle))):
            user32.ShowWindow(int(handle), 9)  # SW_RESTORE
    except Exception:
        pass
    for method in ("BringWindowToTop", "SetForegroundWindow"):
        fn = getattr(user32, method, None)
        if callable(fn):
            try:
                fn(int(handle))
            except Exception:
                pass
    time.sleep(0.05)


def _resolve_click_message_target(user32: Any, home_hwnd: int, point: _Point) -> int:
    """只允许把消息发给主页本身或鼠标点下方的主页子窗口。"""
    try:
        candidate = int(user32.WindowFromPoint(point) or 0)
        if candidate == int(home_hwnd):
            return candidate
        if candidate > 0 and bool(user32.IsChild(int(home_hwnd), candidate)):
            return candidate
    except Exception:
        pass
    return int(home_hwnd)


def _screen_to_client_physical(user32: Any, hwnd: int, point: _Point) -> None:
    """在每显示器 DPI 坐标域中转换 UIA 物理坐标，避免缩放后点击偏移。"""
    setter, previous_context = _enter_per_monitor_dpi_context(user32)
    try:
        if not user32.ScreenToClient(int(hwnd), ctypes.byref(point)):
            raise RuntimeError("屏幕坐标转换为窗口坐标失败")
    finally:
        _restore_dpi_context(setter, previous_context)


def _enter_per_monitor_dpi_context(user32: Any) -> tuple[Any, Any]:
    setter = getattr(user32, "SetThreadDpiAwarenessContext", None)
    previous_context: Any = None
    if callable(setter):
        try:
            setter.argtypes = [ctypes.c_void_p]
            setter.restype = ctypes.c_void_p
        except Exception:
            pass
        previous_context = setter(ctypes.c_void_p(-4))
    return setter, previous_context


def _restore_dpi_context(setter: Any, previous_context: Any) -> None:
    if callable(setter) and previous_context:
        raw_context = getattr(previous_context, "value", previous_context)
        setter(ctypes.c_void_p(raw_context))
