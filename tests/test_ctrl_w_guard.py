"""Ctrl+W 键盘焦点保护的自测脚本。

运行：
    uv run --no-sync python -m unittest tests.test_ctrl_w_guard -v
"""
from __future__ import annotations

import ctypes
import unittest
from unittest import mock

import src.modules.window.wechat_browser_tabs as tabs

CHROME = "Chrome_WidgetWin_0"
CHILD = "Intermediate D3D Window"
MMUI = "mmui::MainWindow"


class FakeUser32:
    def __init__(self, focus: int, classes: dict[int, str], parents: dict[int, int] | None = None):
        self.focus = focus
        self.classes = classes
        self.parents = parents or {}
        self.sent: list[int] = []
        self.foreground = 0x1000

    def GetForegroundWindow(self) -> int:
        return self.foreground

    def GetWindowThreadProcessId(self, hwnd: int, _pid: object) -> int:
        return 42

    def GetGUIThreadInfo(self, _tid: int, ptr: object) -> int:
        info = ctypes.cast(ptr, ctypes.POINTER(tabs._GUITHREADINFO)).contents
        info.hwndFocus = self.focus
        return 1

    def GetClassNameW(self, hwnd: int, buffer: object, _size: int) -> int:
        name = self.classes.get(int(hwnd), "")
        buffer.value = name
        return len(name)

    def GetParent(self, hwnd: int) -> int:
        return self.parents.get(int(hwnd), 0)

    def SendInput(self, count: int, _inputs: object, _size: int) -> int:
        self.sent.append(int(count))
        return int(count)


class FocusDetectionTests(unittest.TestCase):
    def test_reads_focus_handle(self) -> None:
        user32 = FakeUser32(0x2222, {0x2222: CHROME})
        self.assertEqual(tabs._foreground_focus_handle(user32), 0x2222)

    def test_focus_directly_on_chromium(self) -> None:
        user32 = FakeUser32(0x2222, {0x2222: CHROME})
        self.assertTrue(tabs._focus_inside_chromium(user32, 0x1000))

    def test_focus_in_chromium_child(self) -> None:
        user32 = FakeUser32(
            0x3333,
            {0x3333: CHILD, 0x2222: CHROME},
            {0x3333: 0x2222, 0x2222: 0x1000},
        )
        self.assertTrue(tabs._focus_inside_chromium(user32, 0x1000))

    def test_focus_on_main_window_is_rejected(self) -> None:
        user32 = FakeUser32(0x4444, {0x4444: MMUI})
        self.assertFalse(tabs._focus_inside_chromium(user32, 0x1000))

    def test_focus_on_chat_control_is_rejected(self) -> None:
        user32 = FakeUser32(
            0x5555,
            {0x5555: "mmui::XTabBarItem", 0x6666: MMUI},
            {0x5555: 0x6666, 0x6666: 0x1000},
        )
        self.assertFalse(tabs._focus_inside_chromium(user32, 0x1000))


class SendCtrlWTests(unittest.TestCase):
    def _run(self, user32: FakeUser32, *, set_focus_result: bool, on_set_focus=None):
        def fake_set_focus(_handle: int) -> bool:
            if on_set_focus is not None:
                on_set_focus()
            return set_focus_result

        with (
            mock.patch.object(tabs, "_activate_keyboard_target", lambda *a, **k: None),
            mock.patch.object(tabs, "_foreground_belongs_to_handle", lambda *a, **k: True),
            mock.patch.object(tabs, "_focus_browser_document", fake_set_focus),
        ):
            tabs._send_ctrl_w_to_foreground(0x1000, user32=user32, sleep=lambda _s: None)

    def test_sends_when_focus_already_inside(self) -> None:
        user32 = FakeUser32(0x2222, {0x2222: CHROME})
        self._run(user32, set_focus_result=False)
        self.assertEqual(user32.sent, [4])

    def test_recovers_with_set_focus(self) -> None:
        user32 = FakeUser32(0x4444, {0x4444: MMUI, 0x2222: CHROME})

        def switch_focus() -> None:
            user32.focus = 0x2222

        self._run(user32, set_focus_result=True, on_set_focus=switch_focus)
        self.assertEqual(user32.sent, [4])

    def test_aborts_when_focus_stays_outside(self) -> None:
        user32 = FakeUser32(0x4444, {0x4444: MMUI})
        with self.assertRaisesRegex(RuntimeError, "键盘焦点"):
            self._run(user32, set_focus_result=False)
        self.assertEqual(user32.sent, [])

    def test_aborts_when_foreground_is_wrong(self) -> None:
        user32 = FakeUser32(0x2222, {0x2222: CHROME})
        with (
            mock.patch.object(tabs, "_activate_keyboard_target", lambda *a, **k: None),
            mock.patch.object(tabs, "_foreground_belongs_to_handle", lambda *a, **k: False),
        ):
            with self.assertRaisesRegex(RuntimeError, "无法激活"):
                tabs._send_ctrl_w_to_foreground(0x1000, user32=user32, sleep=lambda _s: None)
        self.assertEqual(user32.sent, [])


if __name__ == "__main__":
    unittest.main()
