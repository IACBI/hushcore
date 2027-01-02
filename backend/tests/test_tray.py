"""The tray icon on the desktop of this machine. CI runs these on Windows and macOS."""
import _thread
import ctypes
import sys
import threading
import time
from ctypes import wintypes as w

import pytest

import main
import tray

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")


def wait_for(condition):
    end = time.monotonic() + 5
    while not (result := condition()):
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)
    return result


def run_with(icon, driver):
    """Runs the icon on this thread, as the app does, and `driver` beside it. The icon always ends."""
    errors = []

    def drive():
        try:
            driver()
        except BaseException as exc:
            errors.append(exc)
            _thread.interrupt_main()

    thread = threading.Thread(target=drive, daemon=True)
    thread.start()
    try:
        icon.run()
    except KeyboardInterrupt:
        if errors:
            raise errors[0]
        raise
    thread.join(5)
    assert not errors


class GuiThreadInfo(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("windows", w.HWND * 6), ("caret", w.RECT)]


def menu_is_open():
    """Whether a menu of the main thread is open. Other programs may have one open as well."""
    user32 = ctypes.WinDLL("user32")
    info = GuiThreadInfo(ctypes.sizeof(GuiThreadInfo))
    assert user32.GetGUIThreadInfo(threading.main_thread().native_id, ctypes.byref(info))
    return bool(info.flags & 0x4)  # GUI_INMENUMODE


@windows_only
def test_windows_menu_runs_the_chosen_action_and_the_icon_goes_away():
    user32, shell32 = ctypes.WinDLL("user32"), ctypes.WinDLL("shell32")
    user32.FindWindowW.restype, user32.FindWindowW.argtypes = w.HWND, [w.LPCWSTR, w.LPCWSTR]
    user32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]

    class Identifier(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("window", w.HWND), ("id", w.UINT), ("guid", ctypes.c_byte * 16)]

    def shown(window):
        place = w.RECT()
        which = Identifier(ctypes.sizeof(Identifier), window, 1)
        return shell32.Shell_NotifyIconGetRect(ctypes.byref(which), ctypes.byref(place)) == 0

    chosen, windows = [], []
    icon = tray.create("HushCore test", [
        ("First", lambda: chosen.append("first")),
        (lambda: f"Second {len(chosen)}", lambda: chosen.append("second")),
        ("Exit", lambda: icon.stop()),
    ])

    def choose(number):
        window = wait_for(lambda: icon._window)
        user32.PostMessageW(window, icon._CALLBACK, 1, icon._WM_RBUTTONUP)
        wait_for(menu_is_open)
        for key in [0x28] * number + [0x0D]:  # down, enter
            user32.PostMessageW(window, 0x0100, key, 0)
        wait_for(lambda: not menu_is_open())

    def driver():
        windows.append(wait_for(lambda: icon._window))
        if user32.FindWindowW("Shell_TrayWnd", None):
            wait_for(lambda: shown(windows[0]))
        choose(2)
        wait_for(lambda: chosen == ["second"])
        choose(1)
        wait_for(lambda: chosen == ["second", "first"])
        choose(3)

    run_with(icon, driver)
    assert chosen == ["second", "first"]
    assert icon._window is None and not shown(windows[0])


@mac_only
def test_mac_menu_runs_the_chosen_action():
    from PyObjCTools import AppHelper

    chosen, titles = [], []
    icon = tray.create("HushCore test", [
        ("First", lambda: chosen.append("first")),
        (lambda: f"Second {len(chosen)}", lambda: chosen.append("second")),
        ("Exit", lambda: icon.stop()),
    ])

    def choose(index):
        icon._menu.delegate().menuNeedsUpdate_(icon._menu)
        titles.append(icon._menu.itemAtIndex_(1).title())
        icon._menu.performActionForItemAtIndex_(index)

    def driver():
        wait_for(lambda: getattr(icon, "_menu", None) and icon._app.isRunning())
        for index in (1, 0, 2):
            AppHelper.callAfter(choose, index)

    run_with(icon, driver)
    assert chosen == ["second", "first"]
    assert titles == ["Second 0", "Second 1", "Second 2"]


@pytest.mark.skipif(sys.platform not in ("win32", "darwin"), reason="no icon here")
def test_ctrl_c_ends_the_icon():
    icon = tray.create("HushCore test", [("Exit", lambda: None)])

    def driver():
        wait_for(lambda: getattr(icon, "_window", None) or getattr(icon, "_menu", None) and icon._app.isRunning())
        _thread.interrupt_main()

    with pytest.raises(KeyboardInterrupt):
        run_with(icon, driver)


@windows_only
def test_ctrl_c_closes_the_open_menu_and_ends_the_icon():
    user32 = ctypes.WinDLL("user32")
    user32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    icon = tray.create("HushCore test", [("Exit", lambda: None)])

    def driver():
        user32.PostMessageW(wait_for(lambda: icon._window), icon._CALLBACK, 1, icon._WM_RBUTTONUP)
        wait_for(menu_is_open)
        _thread.interrupt_main()

    with pytest.raises(KeyboardInterrupt):
        run_with(icon, driver)
    assert not menu_is_open()


@windows_only
def test_ctrl_c_while_the_menu_is_built_closes_it():
    user32 = ctypes.WinDLL("user32")
    user32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    icon = tray.create("HushCore test", [(lambda: _thread.interrupt_main() or "Exit", lambda: None)])

    def driver():
        user32.PostMessageW(wait_for(lambda: icon._window), icon._CALLBACK, 1, icon._WM_RBUTTONUP)

    with pytest.raises(KeyboardInterrupt):
        run_with(icon, driver)
    assert not menu_is_open()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
def test_linux_has_no_icon():
    assert tray.create("HushCore test", []) is None


def test_the_engine_entry_says_what_it_does(monkeypatch):
    menus = []
    monkeypatch.setattr(tray, "create", lambda _title, items: menus.append(items))
    main.create_tray_icon()
    label = menus[0][1][0]
    running = threading.Event()
    monkeypatch.setattr(main.processor, "running", running)
    assert "Start" in label()
    running.set()
    assert "Stop" in label()
