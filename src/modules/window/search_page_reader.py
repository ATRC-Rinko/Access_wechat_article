from __future__ import annotations

"""微信「搜一搜」搜索页的 UIA 定位与交互（微信 4.x，Chromium 内嵌渲染）。

搜索页仍由 WeChatAppEx 的 ``Chrome_WidgetWin_0`` 承载，UIA 可读：
  - 搜索输入框：EditControl（无 ClassName，位于 Document 顶部）
  - 搜索按钮：ButtonControl ``搜索``
  - 账号结果卡片：ButtonControl，Name 以 ``账号描述`` 描述包住公众号名

本模块只做定位与真实点击/输入，不依赖主页采集逻辑。
"""
from collections import deque
import time
from typing import Any

from src.modules.window.wechat_home_window_finder import (
    find_wechat_home_window,
    rect_to_tuple,
)


class SearchPageNotOpenError(RuntimeError):
    """微信当前不在可读取的搜索页。"""


class SearchInputNotFoundError(RuntimeError):
    """未定位到搜索输入框。"""


class AccountResultNotFoundError(RuntimeError):
    """搜索结果中没有目标公众号账号卡片。"""


def search_document(root: Any) -> Any | None:
    """返回搜索页的 DocumentControl（Name 以 ``- 搜一搜`` 结尾）。"""
    if root is None:
        return None
    queue: deque[tuple[Any, int]] = deque([(root, 0)])
    visited = 0
    while queue and visited < 4000:
        control, depth = queue.popleft()
        visited += 1
        control_type = str(getattr(control, "ControlTypeName", "") or "").lower()
        name = str(getattr(control, "Name", "") or "").strip()
        if control_type == "documentcontrol" and name.endswith("搜一搜"):
            return control
        if depth < 20:
            queue.extend(
                (child, depth + 1) for child in _safe_children(control)
            )
    return None


def find_search_input(root: Any) -> Any | None:
    """定位搜索页的文本输入框（页面内 EditControl，排除地址栏）。"""
    document = search_document(root)
    if document is None:
        return None
    queue: deque[tuple[Any, int]] = deque([(document, 0)])
    visited = 0
    while queue and visited < 4000:
        control, depth = queue.popleft()
        visited += 1
        control_type = str(getattr(control, "ControlTypeName", "") or "").lower()
        if control_type == "editcontrol":
            rect = rect_to_tuple(_safe_get(control, "BoundingRectangle", None))
            if _valid_rect(rect):
                return control
        if depth < 18:
            queue.extend(
                (child, depth + 1) for child in _safe_children(control)
            )
    return None


def find_search_button(root: Any) -> Any | None:
    """定位搜索按钮（Name == '搜索' 且可点击）。"""
    for control, _depth in _walk(root, max_depth=22):
        if str(getattr(control, "ControlTypeName", "") or "").lower() != "buttoncontrol":
            continue
        name = _normalize(getattr(control, "Name", ""))
        if name == "搜索":
            rect = rect_to_tuple(_safe_get(control, "BoundingRectangle", None))
            if _valid_rect(rect):
                return control
    return None


def find_account_result_card(root: Any, account_name: str) -> Any | None:
    """在搜索结果里定位公众号账号卡片。

    卡片是 ButtonControl，Name 类似
    ``"日本国家旅游局 公众号 账号描述: 476篇原创内容 18小时前更新"``。
    取名字包含 ``账号描述`` 且包含目标账号名的第一个可见按钮。
    """
    if not account_name:
        return None
    target = _normalize(account_name)
    for control, _depth in _walk(root, max_depth=24):
        if str(getattr(control, "ControlTypeName", "") or "").lower() != "buttoncontrol":
            continue
        name = _normalize(getattr(control, "Name", ""))
        if "账号描述" not in name:
            continue
        if target not in name:
            continue
        rect = rect_to_tuple(_safe_get(control, "BoundingRectangle", None))
        if _valid_rect(rect):
            return control
    return None


def set_search_text(search_input: Any, text: str, *, sleep: Any = time.sleep) -> None:
    """聚焦搜索框、清空后输入目标文本（真实键盘输入绕过 Chromium 值模式限制）。"""
    if search_input is None:
        raise SearchInputNotFoundError("搜索输入框为空")
    search_input.SetFocus()
    sleep(0.15)
    # Ctrl+A 全选后覆盖输入，避免与上一次搜索内容拼接。
    search_input.SendKeys("{Ctrl}a", interval=0.02)
    sleep(0.05)
    search_input.SendKeys("{Delete}", interval=0.02)
    sleep(0.05)
    search_input.SendKeys(str(text), interval=0.02)
    sleep(0.15)


def click_search_button(root: Any, *, sleep: Any = time.sleep) -> None:
    button = find_search_button(root)
    if button is None:
        raise SearchPageNotOpenError("未找到搜索按钮，搜索页可能未就绪")
    button.Click()
    sleep(0.5)


def click_account_card(card: Any, *, sleep: Any = time.sleep) -> None:
    if card is None:
        raise AccountResultNotFoundError("账号卡片为空")
    card.Click()
    sleep(0.5)


def wait_search_document(
    *,
    timeout_seconds: float = 8.0,
    poll_interval_seconds: float = 0.4,
    monotonic: Any = time.monotonic,
    sleep: Any = time.sleep,
) -> Any:
    """等待当前微信进入可读的搜索页，返回其顶层控件句柄。"""
    deadline = monotonic() + max(0.0, float(timeout_seconds))
    while monotonic() <= deadline:
        window = find_wechat_home_window(timeout_seconds=poll_interval_seconds)
        if window is not None and search_document(window.control) is not None:
            return window
        sleep(poll_interval_seconds)
    raise SearchPageNotOpenError("未进入微信搜索页")


def wait_account_card(
    root_getter: Any,
    account_name: str,
    *,
    timeout_seconds: float = 10.0,
    poll_interval_seconds: float = 0.5,
    monotonic: Any = time.monotonic,
    sleep: Any = time.sleep,
) -> Any:
    """轮询等待账号结果卡片出现。``root_getter`` 每次返回最新顶层控件。"""
    deadline = monotonic() + max(0.0, float(timeout_seconds))
    while monotonic() <= deadline:
        try:
            root = root_getter()
        except Exception:
            root = None
        card = find_account_result_card(root, account_name) if root is not None else None
        if card is not None:
            return card
        sleep(poll_interval_seconds)
    raise AccountResultNotFoundError(f"搜索结果未出现公众号：{account_name}")


def back_to_search_page(
    *,
    sleep: Any = time.sleep,
    monotonic: Any = time.monotonic,
    timeout_seconds: float = 5.0,
) -> bool:
    """从账号主页点浏览器后退按钮回到搜索页，返回是否成功。"""
    for control, _depth in _walk(_current_root(), max_depth=12):
        if str(getattr(control, "ControlTypeName", "") or "").lower() != "buttoncontrol":
            continue
        name = _normalize(getattr(control, "Name", ""))
        if "后退" in name:
            try:
                control.Click()
            except Exception:
                continue
            sleep(0.6)
            deadline = monotonic() + max(0.0, float(timeout_seconds))
            while monotonic() <= deadline:
                window = find_wechat_home_window(timeout_seconds=0.4)
                if window is not None and search_document(window.control) is not None:
                    return True
                sleep(0.3)
            return False
    return False


def _current_root() -> Any | None:
    window = find_wechat_home_window(timeout_seconds=1.0)
    return window.control if window is not None else None


def _walk(control: Any, max_depth: int = 24) -> Any:
    if control is None:
        return
    queue: deque[tuple[Any, int]] = deque([(control, 0)])
    visited = 0
    while queue and visited < 50_000:
        node, depth = queue.popleft()
        visited += 1
        yield node, depth
        if depth >= max_depth:
            continue
        queue.extend((child, depth + 1) for child in _safe_children(node))


def _safe_children(control: Any) -> list[Any]:
    try:
        return list(control.GetChildren() or [])
    except Exception:
        return []


def _safe_get(value: Any, name: str, default: Any) -> Any:
    try:
        return getattr(value, name)
    except Exception:
        return default


def _normalize(value: Any) -> str:
    return " ".join(str(value or "").split())


def _valid_rect(rect: tuple[int, int, int, int]) -> bool:
    return rect[2] > rect[0] and rect[3] > rect[1]


__all__ = [
    "AccountResultNotFoundError",
    "SearchInputNotFoundError",
    "SearchPageNotOpenError",
    "back_to_search_page",
    "click_account_card",
    "click_search_button",
    "find_account_result_card",
    "find_search_button",
    "find_search_input",
    "search_document",
    "set_search_text",
    "wait_account_card",
    "wait_search_document",
]
