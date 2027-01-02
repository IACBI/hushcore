"""The icon in the Windows notification area or the macOS menu bar, without an imaging library.

`create(title, items)` returns an object with `run()`, which blocks the main thread until `stop()`, or None where
there is no icon: a Linux desktop needs an extra system package before it shows a menu. `items` are pairs of a label
and an action; a label may be a function, which is asked each time the menu opens.
"""
import functools
import logging
import os
import signal
import sys

logger = logging.getLogger("hushcore.tray")

ICON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tray.ico")


def create(title, items):
    if sys.platform == "win32":
        return WindowsTray(title, items)
    if sys.platform == "darwin":
        return MacTray(title, items)
    return None


def _text(label):
    return label() if callable(label) else label


class WindowsTray:
    _CALLBACK = 0x8001  # WM_APP + 1
    _WM_DESTROY, _WM_NULL, _WM_RBUTTONUP = 0x0002, 0x0000, 0x0205
    _WM_TIMER = 0x0113
    _NIM_ADD, _NIM_DELETE = 0, 2

    def __init__(self, title, items):
        self._title, self._items = title, items
        self._window = None
        self._interrupted = False

    def _load_api(self):
        import ctypes
        from ctypes import wintypes as w

        self._ctypes, self._w = ctypes, w
        # Own library objects: the argument types below must not change what other modules use.
        user32, shell32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32 = user32
        result = ctypes.c_ssize_t
        self._procedure_type = ctypes.WINFUNCTYPE(result, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("procedure", self._procedure_type), ("class_extra", ctypes.c_int),
                        ("window_extra", ctypes.c_int), ("instance", w.HINSTANCE), ("icon", w.HICON),
                        ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]

        class NotifyIconData(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("window", w.HWND), ("id", w.UINT), ("flags", w.UINT),
                        ("callback", w.UINT), ("icon", w.HICON), ("tip", w.WCHAR * 128), ("state", w.DWORD),
                        ("state_mask", w.DWORD), ("info", w.WCHAR * 256), ("version", w.UINT),
                        ("info_title", w.WCHAR * 64), ("info_flags", w.DWORD), ("guid", ctypes.c_byte * 16),
                        ("balloon_icon", w.HICON)]

        self._window_class, self._icon_data = WindowClass, NotifyIconData
        for function, returns, *arguments in (
            (kernel32.GetModuleHandleW, w.HMODULE, w.LPCWSTR),
            (shell32.Shell_NotifyIconW, w.BOOL, w.DWORD, ctypes.POINTER(NotifyIconData)),
            (user32.AppendMenuW, w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR),
            (user32.ChangeWindowMessageFilterEx, w.BOOL, w.HWND, w.UINT, w.DWORD, w.LPVOID),
            (user32.CreatePopupMenu, w.HMENU),
            (user32.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
             ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID),
            (user32.DefWindowProcW, result, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
            (user32.DestroyIcon, w.BOOL, w.HICON),
            (user32.DestroyMenu, w.BOOL, w.HMENU),
            (user32.DestroyWindow, w.BOOL, w.HWND),
            (user32.DispatchMessageW, result, ctypes.POINTER(w.MSG)),
            (user32.EndMenu, w.BOOL),
            (user32.FindWindowW, w.HWND, w.LPCWSTR, w.LPCWSTR),
            (user32.GetCursorPos, w.BOOL, ctypes.POINTER(w.POINT)),
            (user32.KillTimer, w.BOOL, w.HWND, ctypes.c_size_t),
            (user32.LoadImageW, w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT),
            (user32.MsgWaitForMultipleObjects, w.DWORD, w.DWORD, w.LPVOID, w.BOOL, w.DWORD, w.DWORD),
            (user32.PeekMessageW, w.BOOL, ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT),
            (user32.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
            (user32.RegisterClassW, w.ATOM, ctypes.POINTER(WindowClass)),
            (user32.RegisterWindowMessageW, w.UINT, w.LPCWSTR),
            (user32.SetForegroundWindow, w.BOOL, w.HWND),
            (user32.SetTimer, ctypes.c_size_t, w.HWND, ctypes.c_size_t, w.UINT, w.LPVOID),
            (user32.TrackPopupMenu, w.BOOL, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.LPVOID),
            (user32.UnregisterClassW, w.BOOL, w.LPCWSTR, w.HINSTANCE),
        ):
            function.restype, function.argtypes = returns, arguments
        self._notify_icon = shell32.Shell_NotifyIconW
        self._instance = kernel32.GetModuleHandleW(None)

    def _error(self, what):
        return self._ctypes.WinError(self._ctypes.get_last_error(), what)

    def run(self):
        self._load_api()
        user32, name = self._user32, f"HushCoreTray{os.getpid()}"
        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        # Windows keeps only a pointer to the procedure, so this object has to hold it.
        self._procedure = self._procedure_type(self._on_message)
        window_class = self._window_class(procedure=self._procedure, instance=self._instance, name=name)
        if not user32.RegisterClassW(self._ctypes.byref(window_class)):
            raise self._error("RegisterClassW")
        self._icon = None
        # An exception from a signal inside `_on_message` would be lost, so the handler only leaves a note.
        previous = signal.signal(signal.SIGINT, self._on_interrupt)
        try:
            # IMAGE_ICON, and LR_DEFAULTSIZE | LR_LOADFROMFILE
            self._icon = user32.LoadImageW(None, ICON_FILE, 1, 0, 0, 0x0040 | 0x0010)
            if not self._icon:
                raise self._error("LoadImageW")
            # A hidden top-level window: one for messages only would not hear that the taskbar was created again.
            self._window = user32.CreateWindowExW(0, name, self._title, 0x80000000, 0, 0, 0, 0, None, None,
                                                  self._instance, None)
            if not self._window:
                raise self._error("CreateWindowExW")
            # MSGFLT_ALLOW: Windows keeps this message of the taskbar from programs that run as administrator.
            user32.ChangeWindowMessageFilterEx(self._window, self._taskbar_created, 1, None)
            self._show()
            self._pump()
        finally:
            self.stop()
            if self._icon:
                user32.DestroyIcon(self._icon)
            user32.UnregisterClassW(name, self._instance)
            signal.signal(signal.SIGINT, previous)
        if self._interrupted:
            raise KeyboardInterrupt

    def stop(self):
        """Call it on the thread of `run`, for example from an action. The icon is gone when it returns."""
        if self._window:
            self._user32.DestroyWindow(self._window)

    def _on_interrupt(self, *_):
        self._interrupted = True
        self._user32.EndMenu()

    def _pump(self):
        message = self._w.MSG()
        while self._window and not self._interrupted:
            # Python sees Ctrl+C only between calls, so none of them may wait for long. QS_ALLINPUT
            self._user32.MsgWaitForMultipleObjects(0, None, False, 250, 0x04FF)
            while self._window and self._user32.PeekMessageW(self._ctypes.byref(message), None, 0, 0, 1):
                self._user32.DispatchMessageW(self._ctypes.byref(message))

    def _data(self):
        # NIF_MESSAGE | NIF_ICON | NIF_TIP
        return self._icon_data(size=self._ctypes.sizeof(self._icon_data), window=self._window, id=1, flags=7,
                               callback=self._CALLBACK, icon=self._icon, tip=self._title[:127])

    def _show(self):
        shown = self._notify_icon(self._NIM_ADD, self._ctypes.byref(self._data()))
        # Without a taskbar it has to fail. Windows says when it creates one.
        if not shown and self._user32.FindWindowW("Shell_TrayWnd", None):
            logger.warning("No tray icon: Windows refused it")

    def _on_message(self, window, message, wparam, lparam):
        try:
            if message == self._CALLBACK:
                if lparam == self._WM_RBUTTONUP:
                    self._open_menu()
                return 0
            if message == self._WM_TIMER:
                if self._interrupted:  # before the menu was open
                    self._user32.EndMenu()
                return 0
            if message == self._taskbar_created:
                self._show()
                return 0
            if message == self._WM_DESTROY:
                self._notify_icon(self._NIM_DELETE, self._ctypes.byref(self._data()))
                self._window = None
                return 0
        except Exception:
            logger.exception("The tray icon could not handle a message")
        return self._user32.DefWindowProcW(window, message, wparam, lparam)

    def _open_menu(self):
        user32 = self._user32
        menu = user32.CreatePopupMenu()
        try:
            for number, (label, _) in enumerate(self._items, 1):
                user32.AppendMenuW(menu, 0, number, _text(label))
            at = self._w.POINT()
            user32.GetCursorPos(self._ctypes.byref(at))
            # Without these two, the menu stays open when the user clicks somewhere else (see TrackPopupMenu).
            user32.SetForegroundWindow(self._window)
            # An open menu waits by itself. The timer lets Python run, so that it sees Ctrl+C.
            user32.SetTimer(self._window, 1, 250, None)
            # TPM_RIGHTALIGN | TPM_BOTTOMALIGN | TPM_NONOTIFY | TPM_RETURNCMD
            chosen = user32.TrackPopupMenu(menu, 0x0008 | 0x0020 | 0x0080 | 0x0100, at.x, at.y, 0, self._window, None)
            user32.PostMessageW(self._window, self._WM_NULL, 0, 0)
        finally:
            user32.KillTimer(self._window, 1)
            user32.DestroyMenu(menu)
        if chosen:
            self._items[chosen - 1][1]()


@functools.cache
def _mac_target(kit):
    # Objective-C knows one class of a name per process, so it is made once.
    class HushCoreTrayTarget(kit.NSObject):
        def choose_(self, item):
            try:
                self.items[item.tag()][1]()
            except Exception:
                logger.exception("The tray menu action failed")

        def menuNeedsUpdate_(self, menu):
            for entry, (label, _) in zip(menu.itemArray(), self.items):
                entry.setTitle_(_text(label))

        def tick_(self, _timer):
            """Python sees Ctrl+C only while some Python code runs."""

    return HushCoreTrayTarget


class MacTray:
    def __init__(self, title, items):
        import AppKit  # here, so that a missing PyObjC is noticed before the icon is expected

        self._kit = AppKit
        self._title, self._items = title, items

    def run(self):
        kit = self._kit
        target = _mac_target(kit).alloc().init()
        target.items = self._items
        self._app = kit.NSApplication.sharedApplication()
        self._app.setActivationPolicy_(kit.NSApplicationActivationPolicyAccessory)
        bar = kit.NSStatusBar.systemStatusBar()
        entry = bar.statusItemWithLength_(kit.NSVariableStatusItemLength)
        image = kit.NSImage.alloc().initWithContentsOfFile_(ICON_FILE)
        image.setSize_((18, 18))
        entry.button().setImage_(image)
        entry.button().setToolTip_(self._title)
        self._menu = kit.NSMenu.alloc().init()
        for number, (label, _) in enumerate(self._items):
            item = self._menu.addItemWithTitle_action_keyEquivalent_(_text(label), "choose:", "")
            item.setTarget_(target)
            item.setTag_(number)
        self._menu.setDelegate_(target)
        entry.setMenu_(self._menu)
        timer = kit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(0.25, target, "tick:", None, True)

        interrupted = []

        def on_interrupt(*_):
            interrupted.append(True)
            self.stop()

        previous = signal.signal(signal.SIGINT, on_interrupt)
        try:
            self._app.run()
        finally:
            signal.signal(signal.SIGINT, previous)
            timer.invalidate()
            bar.removeStatusItem_(entry)
        if interrupted:
            raise KeyboardInterrupt

    def stop(self):
        """Call it on the main thread, for example from an action."""
        self._app.stop_(None)
        # `stop` only sets a flag that the next event makes the application look at.
        make = self._kit.NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_
        self._app.postEvent_atStart_(make(self._kit.NSEventTypeApplicationDefined, (0, 0), 0, 0, 0, None, 0, 0, 0), True)
