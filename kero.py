#!/usr/bin/env python3
"""KeroBuddy: a little pixel frog in a small always-on-top window.

    python kero.py                    start server + window in the screen corner
    python kero.py --no-window        only the server (open http://127.0.0.1:8797)
    python kero.py --sensors          print what the PC sensors read, then exit
    python kero.py --install-startup  start automatically when you log in (Windows)
    python kero.py --uninstall-startup

The page draws the frog; this script serves it, reads a few PC signals
(idle time, CPU, RAM, battery, microphone in use) and keeps the window on top.
Nothing is recorded or sent anywhere: the page only asks this script on
127.0.0.1, and the weather comes straight from Open-Meteo.
Standard library only.
"""
import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
PORT = int(os.environ.get("KEROBUDDY_PORT", "8797"))
TITLE = "KeroBuddy"
APP_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "KeroBuddy"
STATIC = {"/": "index.html", "/index.html": "index.html", "/kero.js": "kero.js", "/font.js": "font.js"}
DEFAULT_CONFIG = {
    "latitude": 43.2295, "longitude": 76.8374,   # weather + air quality location
    "night_start": 23, "night_end": 7,
    "color": True,              # False = single color, like a real OLED
    "focus_minutes": 25, "break_minutes": 5,
    "break_every": 50,          # minutes of screen time before Kero asks you to stretch
    "away_minutes": 5,          # no mouse/keyboard this long = you're away, Kero naps
    "hour_chime": True,         # croak on the hour
    "scale": 3,                 # window size = 128x64 pixels * scale
    "corner": "bottom-right",   # bottom-right | bottom-left | top-right | top-left
    "margin": 12,
    "margin_top": None,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads((HERE / "config.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


def log(*args):
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with open(APP_DIR / "kero.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(map(str, args)) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- sensors
class WinSensors:
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ct, self.wt = ctypes, wintypes
        self.k32, self.u32 = ctypes.windll.kernel32, ctypes.windll.user32
        self.k32.GetTickCount.restype = wintypes.DWORD
        self._prev_cpu = None

    def idle_seconds(self):
        ct, wt = self.ct, self.wt

        class LASTINPUTINFO(ct.Structure):
            _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]

        lii = LASTINPUTINFO(cbSize=ct.sizeof(LASTINPUTINFO))
        if not self.u32.GetLastInputInfo(ct.byref(lii)):
            return 0
        return ((self.k32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF) / 1000

    def cpu_percent(self):
        ct, wt = self.ct, self.wt
        idle, kern, user = wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
        if not self.k32.GetSystemTimes(ct.byref(idle), ct.byref(kern), ct.byref(user)):
            return -1
        v = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
        cur = (v(idle), v(kern) + v(user))          # kernel time includes idle time
        prev, self._prev_cpu = self._prev_cpu, cur
        if not prev or cur[1] <= prev[1]:
            return -1
        busy = 1 - (cur[0] - prev[0]) / (cur[1] - prev[1])
        return round(max(0.0, min(1.0, busy)) * 100, 1)

    def mem_percent(self):
        ct, wt = self.ct, self.wt

        class MEMORYSTATUSEX(ct.Structure):
            _fields_ = [("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD)] + \
                       [(n, ct.c_ulonglong) for n in ("tp", "ap", "tpf", "apf", "tv", "av", "aev")]

        m = MEMORYSTATUSEX(dwLength=ct.sizeof(MEMORYSTATUSEX))
        return m.dwMemoryLoad if self.k32.GlobalMemoryStatusEx(ct.byref(m)) else -1

    def battery(self):
        ct, wt = self.ct, self.wt

        class SYSTEM_POWER_STATUS(ct.Structure):
            _fields_ = [("ac", ct.c_ubyte), ("flag", ct.c_ubyte), ("pct", ct.c_ubyte), ("saver", ct.c_ubyte),
                        ("life", wt.DWORD), ("full", wt.DWORD)]

        s = SYSTEM_POWER_STATUS()
        if not self.k32.GetSystemPowerStatus(ct.byref(s)) or s.flag & 128 or s.pct == 255:
            return None                               # desktop PC / unknown
        return {"pct": s.pct, "plugged": s.ac == 1}

    def mic_in_use(self):
        """Windows notes when each app starts/stops using the microphone.
        A 'stop' time of 0 means some app is using it right now (e.g. a call)."""
        import winreg
        base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"

        def scan(path):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
                    i = 0
                    while True:
                        try:
                            name = winreg.EnumKey(k, i)
                        except OSError:
                            return False
                        i += 1
                        sub = path + "\\" + name
                        if name == "NonPackaged":
                            if scan(sub):
                                return True
                            continue
                        try:
                            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub) as a:
                                stop = winreg.QueryValueEx(a, "LastUsedTimeStop")[0]
                                start = winreg.QueryValueEx(a, "LastUsedTimeStart")[0]
                                if stop == 0 and start > 0:
                                    return True
                        except OSError:
                            pass
            except OSError:
                return False

        return scan(base)


class MacSensors:
    def _run(self, *cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    def idle_seconds(self):
        m = re.search(r'"HIDIdleTime" = (\d+)', self._run("ioreg", "-c", "IOHIDSystem"))
        return int(m.group(1)) / 1e9 if m else 0

    def cpu_percent(self):
        try:
            return round(min(100.0, os.getloadavg()[0] / (os.cpu_count() or 1) * 100), 1)
        except OSError:
            return -1

    def mem_percent(self):
        return -1

    def battery(self):
        out = self._run("pmset", "-g", "batt")
        m = re.search(r"(\d+)%;\s*([a-zA-Z ]+)", out)
        if not m:
            return None
        return {"pct": int(m.group(1)), "plugged": "discharging" not in m.group(2)}

    def mic_in_use(self):
        return False


class Sensors:
    """Reads the PC every 2 s in the background; the page asks for the latest values."""

    def __init__(self):
        self.impl = WinSensors() if os.name == "nt" else MacSensors() if sys.platform == "darwin" else None
        self.data = {"ok": False}
        self.lock = threading.Lock()

    def read_once(self):
        s = self.impl
        if not s:
            return {"ok": False}
        out = {"ok": True}
        for key, fn in (("idle", s.idle_seconds), ("cpu", s.cpu_percent), ("mem", s.mem_percent),
                        ("battery", s.battery), ("on_call", s.mic_in_use)):
            try:
                out[key] = fn()
            except Exception as e:            # one broken sensor must not stop the others
                log(f"sensor {key} failed: {e!r}")
                out[key] = None
        return out

    def loop(self):
        while True:
            d = self.read_once()
            with self.lock:
                self.data = d
            time.sleep(2)

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()

    def get(self):
        with self.lock:
            return dict(self.data)


SENSORS = Sensors()
VIEWPORT = {"event": threading.Event(), "data": None}
QUIT = threading.Event()                 # set by POST /window {"cmd": "close"} (Esc, --stop)
WINDOW_CMDS = queue.Queue()              # drag / resize / grow / shrink / reset, sent by the page


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in STATIC:
            name = STATIC[path]
            ctype = "text/html; charset=utf-8" if name.endswith(".html") else "text/javascript"
            self._send(200, (WEB / name).read_bytes(), ctype)
        elif path == "/config":
            self._send(200, json.dumps(load_config()))
        elif path == "/sys":
            self._send(200, json.dumps(SENSORS.get()))
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        if self.path.split("?")[0] == "/window":   # window controls from the page, or --stop
            try:
                n = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(n) or b"{}")
                cmd = data.get("cmd")
            except (ValueError, AttributeError):
                data, cmd = {}, None
            if cmd == "close":
                QUIT.set()
            elif cmd in ("drag", "resize", "grow", "shrink", "reset"):
                WINDOW_CMDS.put(data)
            self._send(200, '{"ok":true}')
            return
        if self.path.split("?")[0] != "/viewport":
            self._send(404, '{"error":"not found"}')
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self._send(400, '{"error":"bad json"}')
            return
        VIEWPORT["data"] = data
        VIEWPORT["event"].set()
        self._send(200, '{"ok":true}')


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second copy bind the same port; claim it exclusively.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        import socket
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def start_server():
    srv = Server(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ---------------------------------------------------------------- window
def find_browser():
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("google-chrome")


def reserve_autohide_taskbar(work):
    """Keep an auto-hiding taskbar's space free so it doesn't slide over the window."""
    import ctypes
    from ctypes import wintypes

    class APPBARDATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uCallbackMessage", wintypes.UINT),
                    ("uEdge", wintypes.UINT), ("rc", wintypes.RECT), ("lParam", wintypes.LPARAM)]

    abd = APPBARDATA(cbSize=ctypes.sizeof(APPBARDATA))
    shell32 = ctypes.windll.shell32
    if not shell32.SHAppBarMessage(4, ctypes.byref(abd)) & 1:       # ABM_GETSTATE, ABS_AUTOHIDE
        return
    if not shell32.SHAppBarMessage(5, ctypes.byref(abd)):           # ABM_GETTASKBARPOS
        return
    r = abd.rc
    size_v, size_h = r.bottom - r.top, r.right - r.left
    edge = abd.uEdge
    if edge == 3: work.bottom -= size_v
    elif edge == 1: work.top += size_v
    elif edge == 0: work.left += size_h
    elif edge == 2: work.right -= size_h


def run_window_windows(cfg):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass

    browser = find_browser()
    if not browser:
        import webbrowser
        log("no Edge/Chrome found, opening default browser")
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        while not QUIT.wait(1):
            pass
        return

    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def find_windows():
        found = []

        def cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if buf.value == TITLE and cls.value.startswith("Chrome_WidgetWin"):
                    found.append(hwnd)
            return True

        user32.EnumWindows(EnumProc(cb), 0)
        return found

    existing = find_windows()
    for extra in existing[1:]:
        user32.PostMessageW(extra, 0x0010, 0, 0)          # WM_CLOSE
    if existing:
        hwnd = existing[0]
        log("adopted existing window")
    else:
        subprocess.Popen([browser, f"--app=http://127.0.0.1:{PORT}/", "--window-size=420,250"])
        hwnd = None
        for _ in range(150):
            found = find_windows()
            if found:
                hwnd = found[0]
                break
            time.sleep(0.1)
    if not hwnd:
        log("window never appeared")
        return

    # ---- dock the browser window into our own frameless window ----
    # Edge always draws a title bar on its app windows. We put the page inside a plain
    # window of our own and push Edge's title bar above it, out of sight.
    # Controls (sent by the page to /window): drag = move, corner handles / wheel / +/- = resize,
    # Home = back to the corner, the x button / Esc / taskbar "Close window" = quit.
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
    user32.SetParent.restype = wintypes.HWND
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                           wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR

    HWND_TOPMOST = wintypes.HWND(-1)
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x4, 0x10, 0x40
    WM_CLOSE, WM_SETFOCUS = 0x0010, 0x0007
    work = wintypes.RECT()
    user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0)   # SPI_GETWORKAREA
    reserve_autohide_taskbar(work)
    chrome = hwnd

    def rect(h):
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        return r

    def find_page():
        pages = []

        def cb(child, _):
            buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(child, buf, 64)
            if buf.value == "Chrome_RenderWidgetHostHWND":
                pages.append(child)
            return True

        user32.EnumChildWindows(chrome, EnumProc(cb), 0)
        return pages[0] if pages else None

    VIEWPORT["event"].wait(10)            # page loaded
    page = None
    for _ in range(100):
        page = find_page()
        if page:
            break
        time.sleep(0.1)
    if not page:
        log("page area not found, leaving the normal window")
        while user32.IsWindow(chrome) and not QUIT.wait(1):
            pass
        return

    # where to put it: the last spot the user moved it to, else the configured corner
    state_file = APP_DIR / "window.json"
    geo = {"scale": float(cfg["scale"]), "x": None, "y": None}
    try:
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        probe = wintypes.POINT(int(saved["x"]) + 20, int(saved["y"]) + 10)
        if user32.MonitorFromPoint(probe, 0):           # still on a connected screen
            geo.update(scale=float(saved["scale"]), x=int(saved["x"]), y=int(saved["y"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass

    def size_for(scale, dpi):
        w = round(128 * scale * dpi / 96)
        return w, w // 2

    def corner_xy(w, h, dpi):
        m = round(cfg["margin"] * dpi / 96)
        mt = m if cfg.get("margin_top") is None else round(cfg["margin_top"] * dpi / 96)
        corner = cfg["corner"]
        x = work.left + m if "left" in corner else work.right - w - m
        y = work.top + mt if "top" in corner else work.bottom - h - m
        return x, y

    def on_message(h, msg, wp, lp):
        if msg == WM_CLOSE:               # taskbar "Close window"
            QUIT.set()
            return 0
        if msg == WM_SETFOCUS and user32.IsWindow(chrome):
            user32.SetFocus(chrome)       # keys go to the page (Esc, +/-)
            return 0
        return user32.DefWindowProcW(h, msg, wp, lp)

    proc = WNDPROC(on_message)            # keep a reference: Windows calls into it

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    inst = ctypes.windll.kernel32.GetModuleHandleW(None)
    ctypes.windll.gdi32.GetStockObject.restype = wintypes.HGDIOBJ
    wc = WNDCLASSW(0, proc, 0, 0, inst, None, None, ctypes.windll.gdi32.GetStockObject(4),   # BLACK_BRUSH
                   None, TITLE + "Host")
    user32.RegisterClassW(ctypes.byref(wc))

    WS_POPUP, WS_CHILD, WS_CAPTION, WS_THICKFRAME = 0x80000000, 0x40000000, 0x00C00000, 0x00040000
    host = user32.CreateWindowExW(0x8, TITLE + "Host", TITLE, WS_POPUP | 0x02000000,   # TOPMOST, CLIPCHILDREN
                                  0, 0, 10, 10, None, None, inst, None)

    def save():
        r = rect(host)
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps({"x": r.left, "y": r.top, "scale": geo["scale"]}), encoding="utf-8")
        except OSError:
            pass

    def apply_geometry(anchor=""):
        """Size/move our window; anchor keeps that side ("r" right, "b" bottom) in place."""
        dpi = user32.GetDpiForWindow(host) or 96
        w, h = size_for(geo["scale"], dpi)
        if geo["x"] is None:
            geo["x"], geo["y"] = corner_xy(w, h, dpi)
        else:
            r = rect(host)
            if "r" in anchor:
                geo["x"] = r.right - w
            if "b" in anchor:
                geo["y"] = r.bottom - h
        if geo.get("docked") and user32.IsWindow(page):
            # Resize Edge in the same step. Until it has redrawn at the new size, keep the
            # old picture against the edges that stay put, so the fixed corner never wobbles.
            hr, cr, pr = rect(host), rect(chrome), rect(page)
            old_w, old_h = pr.right - pr.left, pr.bottom - pr.top
            left = w - old_w if "r" in anchor else 0
            top = h - old_h if "b" in anchor else 0
            user32.MoveWindow(chrome, left - (pr.left - cr.left), top - (pr.top - cr.top),
                              w + (cr.right - cr.left) - (hr.right - hr.left),
                              h + (cr.bottom - cr.top) - (hr.bottom - hr.top), False)
        user32.SetWindowPos(host, HWND_TOPMOST, geo["x"], geo["y"], w, h, SWP_SHOWWINDOW | SWP_NOACTIVATE)
        return w, h

    # borrow Edge's icon for our taskbar button
    icon = ctypes.c_size_t(0)
    for kind in (1, 0):                   # ICON_BIG, ICON_SMALL
        if user32.SendMessageTimeoutW(chrome, 0x007F, kind, 0, 0x2, 500, ctypes.byref(icon)) and icon.value:
            user32.SendMessageW(host, 0x0080, kind, icon.value)   # WM_SETICON

    cr, pr = rect(chrome), rect(page)
    off_x, off_y = pr.left - cr.left, pr.top - cr.top
    extra_w = (cr.right - cr.left) - (pr.right - pr.left)
    extra_h = (cr.bottom - cr.top) - (pr.bottom - pr.top)
    style = user32.GetWindowLongPtrW(chrome, -16) & 0xFFFFFFFF
    style = (style & ~(WS_POPUP | WS_CAPTION | WS_THICKFRAME)) | WS_CHILD
    user32.SetWindowLongPtrW(chrome, -16, style - (1 << 32) if style >= 1 << 31 else style)
    user32.SetWindowLongPtrW(chrome, -20, user32.GetWindowLongPtrW(chrome, -20) & ~0x8)    # not TOPMOST
    user32.SetParent(chrome, host)
    w, h = apply_geometry()
    user32.MoveWindow(chrome, -off_x, -off_y, w + extra_w, h + extra_h, True)
    geo["docked"] = True
    log(f"docked without title bar: page {w}x{h} at {geo['x']},{geo['y']}")

    def fit():
        """Keep the page exactly filling our window (Edge's title bar stays above it)."""
        nonlocal page
        if not user32.IsWindow(page):
            page = find_page()
            if not page:
                return
        hr, pr, cr = rect(host), rect(page), rect(chrome)
        dx, dy = pr.left - hr.left, pr.top - hr.top
        dw = (pr.right - pr.left) - (hr.right - hr.left)
        dh = (pr.bottom - pr.top) - (hr.bottom - hr.top)
        # At 125%/150% display scaling Edge rounds the page size by a pixel either way;
        # chasing that makes it jitter, so only fix the size when it's clearly off.
        if abs(dw) <= 2 and abs(dh) <= 2:
            dw = dh = 0
        if dx or dy or dw or dh:
            user32.MoveWindow(chrome, cr.left - hr.left - dx, cr.top - hr.top - dy,
                              (cr.right - cr.left) - dw, (cr.bottom - cr.top) - dh, True)

    msg = wintypes.MSG()

    def pump():
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):   # PM_REMOVE
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def drag(grab):
        """Follow the mouse while the left button stays down, keeping the grabbed spot under it."""
        pt, r = wintypes.POINT(), rect(host)
        user32.GetCursorPos(ctypes.byref(pt))
        try:
            gx, gy = int(grab["gx"]), int(grab["gy"])   # where it was pressed, in page pixels
        except (KeyError, TypeError, ValueError):
            gx, gy = pt.x - r.left, pt.y - r.top
        while user32.GetAsyncKeyState(0x01) & 0x8000:                  # VK_LBUTTON
            user32.GetCursorPos(ctypes.byref(pt))
            geo["x"], geo["y"] = pt.x - gx, pt.y - gy
            user32.SetWindowPos(host, None, geo["x"], geo["y"], 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            pump()
            time.sleep(0.01)
        save()

    def resize(step):
        old = geo["scale"]
        geo["scale"] = min(10.0, max(1.0, round((old + 0.5 * step) * 2) / 2))
        if geo["scale"] == old:
            return
        r = rect(host)
        anchor = ("r" if r.left + r.right > work.left + work.right else "") + \
                 ("b" if r.top + r.bottom > work.top + work.bottom else "")
        apply_geometry(anchor)            # grow away from the nearest screen edges
        settle(0.4)
        save()

    # Resizing shows an outline and resizes the page once, on release. Resizing Edge live
    # makes it jitter: it always redraws a moment after each size change.
    user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
    ctypes.windll.gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    ghost_proc = WNDPROC(lambda h, m, w, l: user32.DefWindowProcW(h, m, w, l))
    ghost_wc = WNDCLASSW(0, ghost_proc, 0, 0, inst, None, None,
                         ctypes.windll.gdi32.CreateSolidBrush(0xF0C878),   # light blue (BGR)
                         None, TITLE + "Outline")
    user32.RegisterClassW(ctypes.byref(ghost_wc))

    def resize_drag(corner):
        """Drag a corner handle: the opposite corner stays put, the shape stays 2:1."""
        anchor = ("r" if "l" in corner else "") + ("b" if "t" in corner else "")
        r = rect(host)
        dpi = user32.GetDpiForWindow(host) or 96
        k = dpi / 96
        # LAYERED | TRANSPARENT (clicks pass through) | TOPMOST | TOOLWINDOW | NOACTIVATE
        ghost = user32.CreateWindowExW(0x80000 | 0x20 | 0x8 | 0x80 | 0x08000000, TITLE + "Outline", None,
                                       WS_POPUP, 0, 0, 1, 1, None, None, inst, None)
        user32.SetLayeredWindowAttributes(ghost, 0, 90, 0x2)               # LWA_ALPHA
        scale, pt = geo["scale"], wintypes.POINT()
        while user32.GetAsyncKeyState(0x01) & 0x8000:                  # VK_LBUTTON
            user32.GetCursorPos(ctypes.byref(pt))
            w = (r.right - pt.x) if "l" in corner else (pt.x - r.left)
            h = (r.bottom - pt.y) if "t" in corner else (pt.y - r.top)
            scale = min(10.0, max(1.0, round(max(w / (128 * k), h / (64 * k)), 1)))
            gw, gh = size_for(scale, dpi)
            gx = r.right - gw if "r" in anchor else r.left
            gy = r.bottom - gh if "b" in anchor else r.top
            user32.SetWindowPos(ghost, HWND_TOPMOST, gx, gy, gw, gh, SWP_SHOWWINDOW | SWP_NOACTIVATE)
            pump()
            time.sleep(0.01)
        if scale != geo["scale"]:
            geo["scale"] = scale
            apply_geometry(anchor)
            settle(0.4)
        user32.DestroyWindow(ghost)
        fit()
        save()

    def settle(timeout=0.15):
        """Wait until the page has been laid out at the window's new size."""
        end = time.time() + timeout
        while time.time() < end:
            pump()
            hr, pr = rect(host), rect(page) if user32.IsWindow(page) else rect(host)
            if abs((pr.right - pr.left) - (hr.right - hr.left)) <= 2 and                abs((pr.bottom - pr.top) - (hr.bottom - hr.top)) <= 2:
                fit()                     # snap the page exactly into place
                return
            time.sleep(0.001)

    last_top = 0.0
    while user32.IsWindow(chrome) and not QUIT.is_set():
        pump()
        try:
            req = WINDOW_CMDS.get_nowait()
        except queue.Empty:
            req = {}
        cmd = req.get("cmd")
        if cmd == "drag":
            drag(req)
        elif cmd == "resize":
            resize_drag(str(req.get("corner", "tl")))
        elif cmd in ("grow", "shrink"):
            try:
                steps = max(1, min(20, int(req.get("steps", 1))))
            except (TypeError, ValueError):
                steps = 1
            resize(steps if cmd == "grow" else -steps)
        elif cmd == "reset":
            geo.update(scale=float(cfg["scale"]), x=None, y=None)
            apply_geometry()
            try:
                state_file.unlink()
            except OSError:
                pass
        fit()
        if time.time() - last_top > 2:    # stay on top (some apps steal it)
            user32.SetWindowPos(host, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            last_top = time.time()
        QUIT.wait(0.03)

    if user32.IsWindow(chrome):           # closing: shut the Edge window, then ours
        user32.PostMessageW(chrome, WM_CLOSE, 0, 0)
        for _ in range(100):
            pump()
            if not user32.IsWindow(chrome):
                break
            time.sleep(0.02)
    user32.DestroyWindow(host)
    log("window closed, exiting")


def run_window_mac(cfg):
    """macOS: open a small Chrome/Edge app window. (Pinning it on top needs a
    native helper; for now use a window-pinning tool if you want that.)"""
    url = f"http://127.0.0.1:{PORT}/"
    size = f"--window-size={128 * cfg['scale']},{64 * cfg['scale'] + 28}"
    for app in ("Google Chrome", "Microsoft Edge"):
        if Path(f"/Applications/{app}.app").exists():
            subprocess.Popen(["open", "-na", app, "--args", f"--app={url}", size])
            break
    else:
        import webbrowser
        webbrowser.open(url)
    print(f"KeroBuddy running at {url}  (Ctrl+C to stop)")
    try:
        while not QUIT.wait(1):
            pass
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------- autostart (Windows)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def startup(install):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if install:
            pyw = Path(sys.executable).with_name("pythonw.exe")
            exe = pyw if pyw.exists() else Path(sys.executable)
            winreg.SetValueEx(k, TITLE, 0, winreg.REG_SZ, f'"{exe}" "{Path(__file__).resolve()}"')
            print("KeroBuddy will start when you log in.")
        else:
            try:
                winreg.DeleteValue(k, TITLE)
            except FileNotFoundError:
                pass
            print("KeroBuddy removed from startup.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-window", action="store_true")
    ap.add_argument("--stop", action="store_true", help="close a running copy")
    ap.add_argument("--sensors", action="store_true", help="print sensor readings and exit")
    ap.add_argument("--install-startup", action="store_true")
    ap.add_argument("--uninstall-startup", action="store_true")
    a = ap.parse_args()

    if a.stop:                            # close a running copy
        import urllib.request
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}/window", data=b'{"cmd": "close"}', method="POST")
            urllib.request.urlopen(req, timeout=3).read()
            print(f"{TITLE} closed.")
        except OSError:
            print(f"{TITLE} isn't running.")
        return

    if a.install_startup or a.uninstall_startup:
        if os.name != "nt":
            sys.exit("Autostart is Windows-only for now.")
        startup(a.install_startup)
        return
    if a.sensors:
        SENSORS.read_once()           # first CPU reading only primes the counter
        time.sleep(1)
        print(json.dumps(SENSORS.read_once(), indent=2))
        return

    try:
        start_server()
    except OSError:
        log(f"port {PORT} busy - is KeroBuddy already running?")
        sys.exit(f"Port {PORT} is busy - KeroBuddy is probably already running.")
    SENSORS.start()
    log(f"server on http://127.0.0.1:{PORT}")

    cfg = load_config()
    if a.no_window:
        print(f"KeroBuddy running at http://127.0.0.1:{PORT}/  (Ctrl+C to stop)")
        try:
            while not QUIT.wait(1):
                pass
        except KeyboardInterrupt:
            return
    elif os.name == "nt":
        run_window_windows(cfg)
    elif sys.platform == "darwin":
        run_window_mac(cfg)
    else:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        try:
            while not QUIT.wait(1):
                pass
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
