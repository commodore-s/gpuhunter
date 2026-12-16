"""Windows notification-area ("system tray") icon, straight on the Win32 API via
ctypes - no extra packages, nothing added to the exe.

The icon lives on its own thread with its own message loop. Its callbacks run
on that thread, so the app passes callbacks that only queue an event for Tk.
"""
import ctypes
import sys
import threading
from ctypes import wintypes

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WM_DESTROY, WM_CLOSE, WM_NULL, WM_APP = 0x0002, 0x0010, 0x0000, 0x8000
WM_CONTEXTMENU, WM_LBUTTONUP, WM_RBUTTONUP = 0x007B, 0x0202, 0x0205
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
MF_STRING, MF_SEPARATOR, MF_DEFAULT = 0x0, 0x800, 0x1000
TPM_RIGHTBUTTON, TPM_BOTTOMALIGN, TPM_RETURNCMD = 0x2, 0x20, 0x100
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
CALLBACK_MSG = WM_APP + 1


class WNDCLASSW(ctypes.Structure):
    _fields_ = [('style', wintypes.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int),
                ('cbWndExtra', ctypes.c_int), ('hInstance', wintypes.HINSTANCE), ('hIcon', wintypes.HICON),
                ('hCursor', wintypes.HANDLE), ('hbrBackground', wintypes.HBRUSH),
                ('lpszMenuName', wintypes.LPCWSTR), ('lpszClassName', wintypes.LPCWSTR)]


class GUID(ctypes.Structure):
    _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD),
                ('Data4', ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.DWORD), ('hWnd', wintypes.HWND), ('uID', wintypes.UINT),
                ('uFlags', wintypes.UINT), ('uCallbackMessage', wintypes.UINT), ('hIcon', wintypes.HICON),
                ('szTip', wintypes.WCHAR * 128), ('dwState', wintypes.DWORD), ('dwStateMask', wintypes.DWORD),
                ('szInfo', wintypes.WCHAR * 256), ('uVersion', wintypes.UINT),
                ('szInfoTitle', wintypes.WCHAR * 64), ('dwInfoFlags', wintypes.DWORD),
                ('guidItem', GUID), ('hBalloonIcon', wintypes.HICON)]


def _api():
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    shell32 = ctypes.WinDLL('shell32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    W = wintypes
    signatures = [
        (user32.DefWindowProcW, [W.HWND, W.UINT, W.WPARAM, W.LPARAM], LRESULT),
        (user32.RegisterClassW, [ctypes.POINTER(WNDCLASSW)], W.ATOM),
        (user32.UnregisterClassW, [W.LPCWSTR, W.HINSTANCE], W.BOOL),
        (user32.CreateWindowExW, [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID], W.HWND),
        (user32.DestroyWindow, [W.HWND], W.BOOL),
        (user32.GetMessageW, [ctypes.POINTER(W.MSG), W.HWND, W.UINT, W.UINT], W.BOOL),
        (user32.TranslateMessage, [ctypes.POINTER(W.MSG)], W.BOOL),
        (user32.DispatchMessageW, [ctypes.POINTER(W.MSG)], LRESULT),
        (user32.PostMessageW, [W.HWND, W.UINT, W.WPARAM, W.LPARAM], W.BOOL),
        (user32.PostQuitMessage, [ctypes.c_int], None),
        (user32.RegisterWindowMessageW, [W.LPCWSTR], W.UINT),
        (user32.LoadImageW, [W.HINSTANCE, W.LPCWSTR, W.UINT, ctypes.c_int, ctypes.c_int, W.UINT], W.HANDLE),
        (user32.DestroyIcon, [W.HICON], W.BOOL),
        (user32.CreatePopupMenu, [], W.HMENU),
        (user32.AppendMenuW, [W.HMENU, W.UINT, ctypes.c_size_t, W.LPCWSTR], W.BOOL),
        (user32.TrackPopupMenu, [W.HMENU, W.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.HWND, W.LPVOID],
         ctypes.c_int),
        (user32.DestroyMenu, [W.HMENU], W.BOOL),
        (user32.GetCursorPos, [ctypes.POINTER(W.POINT)], W.BOOL),
        (user32.SetForegroundWindow, [W.HWND], W.BOOL),
        (shell32.Shell_NotifyIconW, [W.DWORD, ctypes.POINTER(NOTIFYICONDATAW)], W.BOOL),
        (kernel32.GetModuleHandleW, [W.LPCWSTR], W.HMODULE),
    ]
    for fn, args, res in signatures:
        fn.argtypes, fn.restype = args, res
    return user32, shell32, kernel32


class TrayIcon:
    """menu: callable returning [(label, callback) or None for a separator], asked
    each time the menu opens so labels like Pause/Resume are current. The first
    entry is the default (bold), also run by a left click."""

    def __init__(self, icon_path, tooltip, menu):
        self.icon_path = str(icon_path)
        self.tooltip = tooltip
        self.menu = menu
        self.hwnd = None
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)  # keep a reference: ctypes callbacks must not be collected
        self._class = f'GPUHunterTray{id(self)}'

    @staticmethod
    def supported():
        return sys.platform == 'win32'

    def start(self):
        self._user32, self._shell32, kernel32 = _api()
        self._hinst = kernel32.GetModuleHandleW(None)
        threading.Thread(target=self._run, name='tray', daemon=True).start()
        return self._ready.wait(5) and self.hwnd is not None

    def stop(self):
        if self.hwnd:
            self._user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)

    def set_tooltip(self, text):
        self.tooltip = text
        if self.hwnd:
            self._notify(NIM_MODIFY)

    # ------------------------------------------------------------------ internals
    def _run(self):
        u = self._user32
        wc = WNDCLASSW(lpfnWndProc=self._proc, hInstance=self._hinst, lpszClassName=self._class)
        if not u.RegisterClassW(ctypes.byref(wc)):
            self._ready.set()
            return
        # A real (never shown) top-level window rather than a message-only one:
        # only those hear "TaskbarCreated" when Explorer restarts.
        self.hwnd = u.CreateWindowExW(0, self._class, self._class, 0, 0, 0, 0, 0, None, None, self._hinst, None)
        self._taskbar_created = u.RegisterWindowMessageW('TaskbarCreated')
        self._hicon = u.LoadImageW(None, self.icon_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        if self.hwnd:
            self._notify(NIM_ADD)
        self._ready.set()
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        if self._hicon:
            u.DestroyIcon(self._hicon)
        u.UnregisterClassW(self._class, self._hinst)

    def _notify(self, action):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd, nid.uID = self.hwnd, 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = CALLBACK_MSG
        nid.hIcon = self._hicon
        nid.szTip = (self.tooltip or '')[:127]
        with self._lock:
            return self._shell32.Shell_NotifyIconW(action, ctypes.byref(nid))

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == CALLBACK_MSG:
                event = lparam & 0xFFFF
                if event == WM_LBUTTONUP:
                    items = [e for e in self.menu() if e]
                    if items:
                        items[0][1]()
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_menu(hwnd)
                return 0
            if msg == self._taskbar_created:
                self._notify(NIM_ADD)  # Explorer restarted and lost our icon
                return 0
            if msg == WM_DESTROY:
                self._notify(NIM_DELETE)
                self.hwnd = None
                self._user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass  # never let an exception escape into Windows' message dispatch
        return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _show_menu(self, hwnd):
        u = self._user32
        entries = self.menu()
        menu = u.CreatePopupMenu()
        actions = {}
        for n, entry in enumerate(entries):
            if entry is None:
                u.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                continue
            actions[n + 1] = entry[1]
            u.AppendMenuW(menu, MF_STRING | (MF_DEFAULT if n == 0 else 0), n + 1, entry[0])
        pos = wintypes.POINT()
        u.GetCursorPos(ctypes.byref(pos))
        u.SetForegroundWindow(hwnd)  # otherwise the menu won't close when clicking elsewhere
        chosen = u.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_RETURNCMD,
                                  pos.x, pos.y, 0, hwnd, None)
        u.PostMessageW(hwnd, WM_NULL, 0, 0)
        u.DestroyMenu(menu)
        if chosen in actions:
            actions[chosen]()
