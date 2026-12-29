"""Win32 Shell 檔案拖放。原生回呼只取 HDROP 路徑、排隊，禁止在回呼內操作 Tcl/Tk。"""
import ctypes
from ctypes import wintypes
import logging
import queue
import sys


class NativeDrop:
    def __init__(self, root, callback, widgets=()):
        if sys.platform != "win32":
            raise RuntimeError("原生拖曳目前只支援 Windows")
        self.root, self.callback = root, callback
        self.pending = queue.SimpleQueue()
        self.handles = []
        self.closed = False
        self.timer = None
        self.shell = ctypes.WinDLL("shell32", use_last_error=True)
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.com = ctypes.WinDLL("comctl32", use_last_error=True)
        self.shell.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        self.shell.DragAcceptFiles.restype = None
        self.shell.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        self.shell.DragQueryFileW.restype = wintypes.UINT
        self.shell.DragFinish.argtypes = [wintypes.HANDLE]
        self.shell.DragFinish.restype = None
        self.user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user.GetAncestor.restype = wintypes.HWND
        self.user.IsWindow.argtypes = [wintypes.HWND]
        self.user.IsWindow.restype = wintypes.BOOL
        ptr, signed = ctypes.c_size_t, ctypes.c_ssize_t
        proc_type = ctypes.WINFUNCTYPE(signed, wintypes.HWND, wintypes.UINT, ptr, signed, ptr, ptr)
        self.proc = proc_type(self._proc)
        self.com.SetWindowSubclass.argtypes = [wintypes.HWND, proc_type, ptr, ptr]
        self.com.SetWindowSubclass.restype = wintypes.BOOL
        self.com.RemoveWindowSubclass.argtypes = [wintypes.HWND, proc_type, ptr]
        self.com.RemoveWindowSubclass.restype = wintypes.BOOL
        self.com.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, ptr, signed]
        self.com.DefSubclassProc.restype = signed
        root.update_idletasks()
        # 只掛 Tk 的頂層 HWND 及明確的拖曳區，減少多層子視窗重入。
        hwnd = root.winfo_id()
        wrapper = self.user.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT
        handles = [wrapper] + [w.winfo_id() for w in widgets[:1]]
        for handle in dict.fromkeys(h for h in handles if h):
            if self.com.SetWindowSubclass(handle, self.proc, 1, 0):
                self.handles.append(handle)
                self.shell.DragAcceptFiles(handle, True)
        if not self.handles:
            raise OSError("無法啟用 Windows 拖曳")
        self.timer = root.after(80, self._poll)

    def _proc(self, hwnd, msg, wp, lp, sid, data):
        if msg == 0x0233:  # WM_DROPFILES
            # 此處絕不呼叫 after、messagebox 或任何 Tk 方法。
            paths = []
            try:
                n = min(self.shell.DragQueryFileW(wp, 0xffffffff, None, 0), 10000)
                for i in range(n):
                    size = self.shell.DragQueryFileW(wp, i, None, 0)
                    if size:
                        buf = ctypes.create_unicode_buffer(size + 1)
                        if self.shell.DragQueryFileW(wp, i, buf, size + 1):
                            paths.append(buf.value)
            except Exception:
                self.pending.put(("error", "讀取拖曳路徑失敗"))
            finally:
                self.shell.DragFinish(wp)
            if paths:
                self.pending.put(("paths", paths))
            return 0
        if msg == 0x0082:  # WM_NCDESTROY
            self.shell.DragAcceptFiles(hwnd, False)
            self.com.RemoveWindowSubclass(hwnd, self.proc, sid)
            if hwnd in self.handles:
                self.handles.remove(hwnd)
        return self.com.DefSubclassProc(hwnd, msg, wp, lp)

    def _poll(self):
        if self.closed:
            return
        try:
            while True:
                kind, value = self.pending.get_nowait()
                if kind == "paths":
                    try:
                        self.callback(value)
                    except Exception:
                        logging.exception("Drop handler failed")
                else:
                    logging.warning(value)
        except queue.Empty:
            pass
        if not self.closed:
            self.timer = self.root.after(80, self._poll)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.timer is not None:
            try:
                self.root.after_cancel(self.timer)
            except Exception:
                pass
        for hwnd in self.handles[:]:
            if self.user.IsWindow(hwnd):
                self.shell.DragAcceptFiles(hwnd, False)
                self.com.RemoveWindowSubclass(hwnd, self.proc, 1)
        self.handles.clear()
