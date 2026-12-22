"""Writes text to the Windows clipboard. There is nothing here to read it."""

import logging
import sys
import time

logger = logging.getLogger("eddb2")

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def copy(text: str) -> bool:
    """Puts text in the clipboard; whether that worked."""
    if sys.platform != "win32":
        logger.warning("copying only works on Windows")
        return False
    try:
        _copy_windows(text)
        return True
    except OSError:
        logger.exception("couldn't copy to the clipboard")
        return False


def _copy_windows(text: str) -> None:
    import ctypes
    from ctypes import wintypes as w

    user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]

    def declare(dll, name, result, *args):  # handles are 64 bits wide: ctypes assumes 32 unless told
        f = getattr(dll, name)
        f.restype, f.argtypes = result, args
        return f

    open_clipboard = declare(user32, "OpenClipboard", w.BOOL, w.HWND)
    empty = declare(user32, "EmptyClipboard", w.BOOL)
    set_data = declare(user32, "SetClipboardData", w.HANDLE, w.UINT, w.HANDLE)
    close = declare(user32, "CloseClipboard", w.BOOL)
    create_window = declare(
        user32, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID,
    )  # fmt: skip
    destroy_window = declare(user32, "DestroyWindow", w.BOOL, w.HWND)
    alloc = declare(kernel32, "GlobalAlloc", w.HGLOBAL, w.UINT, ctypes.c_size_t)
    lock = declare(kernel32, "GlobalLock", w.LPVOID, w.HGLOBAL)
    unlock = declare(kernel32, "GlobalUnlock", w.BOOL, w.HGLOBAL)
    free = declare(kernel32, "GlobalFree", w.HGLOBAL, w.HGLOBAL)

    def check(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined,unused-ignore]
        return ok

    # The clipboard needs an owner while it's being filled: a window that's never shown.
    window = check(create_window(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None))
    try:
        for attempt in range(10):  # another program may have it open for a moment
            if open_clipboard(window):
                break
            if attempt == 9:
                check(False)
            time.sleep(0.05)
        try:
            data = text.encode("utf-16-le") + b"\0\0"
            handle = check(alloc(GMEM_MOVEABLE, len(data)))
            try:
                ctypes.memmove(check(lock(handle)), data, len(data))
                unlock(handle)
                check(empty())
                check(set_data(CF_UNICODETEXT, handle))  # now it's the clipboard's
            except OSError:
                free(handle)
                raise
        finally:
            close()
    finally:
        destroy_window(window)
