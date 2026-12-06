"""The icon Windows shows for a file or folder, as PNG bytes.

Uses the shell's own image factory, so a program gets its own icon, a folder
gets its custom icon if it has one, and every file type gets the icon its
app registered. Standard library only: the PNG is written by hand.
"""

from __future__ import annotations

import ctypes
import os
import struct
import zlib
from ctypes import wintypes as wt

# File types whose icon lives in each file rather than in the type's
# registration. Everything else can share one icon per extension.
OWN_ICON = {".exe", ".ico", ".lnk", ".url", ".cur", ".ani", ".scr", ".cpl", ".msc", ".appref-ms"}

SIIGBF_BIGGERSIZEOK = 0x1
SIIGBF_ICONONLY = 0x4


class _GUID(ctypes.Structure):
    _fields_ = [("a", wt.DWORD), ("b", wt.WORD), ("c", wt.WORD), ("d", ctypes.c_ubyte * 8)]


def _guid(text):
    h = text.replace("-", "")
    return _GUID(int(h[:8], 16), int(h[8:12], 16), int(h[12:16], 16), (ctypes.c_ubyte * 8)(*bytes.fromhex(h[16:])))


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", wt.LONG), ("cy", wt.LONG)]


class _BITMAP(ctypes.Structure):
    _fields_ = [("type", wt.LONG), ("width", wt.LONG), ("height", wt.LONG), ("width_bytes", wt.LONG),
                ("planes", wt.WORD), ("bits_pixel", wt.WORD), ("bits", ctypes.c_void_p)]


IID_IShellItemImageFactory = _guid("bcc18b79-ba16-442f-80c4-8a59c30c463b")

_shell32 = ctypes.windll.shell32
_gdi32 = ctypes.windll.gdi32
_ole32 = ctypes.windll.ole32
_shell32.SHCreateItemFromParsingName.argtypes = [wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(_GUID),
                                                 ctypes.POINTER(ctypes.c_void_p)]
_gdi32.GetObjectW.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p]
_gdi32.GetBitmapBits.argtypes = [wt.HANDLE, wt.LONG, ctypes.c_void_p]
_gdi32.DeleteObject.argtypes = [wt.HANDLE]

# IShellItemImageFactory vtable: QueryInterface, AddRef, Release, GetImage
_GetImage = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, _SIZE, ctypes.c_int, ctypes.POINTER(wt.HANDLE))
_Release = ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)


def cache_key(path, is_dir):
    """Results that are sure to share an icon share a key."""
    if is_dir:
        return path
    ext = os.path.splitext(path)[1].lower()
    return path if ext in OWN_ICON or not ext else ext


def init_thread():
    """Call once on any thread that asks for icons."""
    _ole32.CoInitialize(None)


def png(width, height, rgba):
    """Encodes straight-alpha RGBA rows as a PNG."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    stride = width * 4
    rows = b"".join(b"\0" + rgba[y * stride:(y + 1) * stride] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def _unpremultiply(bgra):
    """The shell hands back premultiplied BGRA; PNG wants straight RGBA."""
    out = bytearray(len(bgra))
    for i in range(0, len(bgra), 4):
        b, g, r, a = bgra[i], bgra[i + 1], bgra[i + 2], bgra[i + 3]
        if 0 < a < 255:
            r, g, b = min(255, r * 255 // a), min(255, g * 255 // a), min(255, b * 255 // a)
        out[i], out[i + 1], out[i + 2], out[i + 3] = r, g, b, a
    return bytes(out)


def icon_png(path, size):
    """PNG bytes of the icon Windows shows for path, size pixels square, or
    None if the shell has no icon for it (for example, it was deleted)."""
    factory = ctypes.c_void_p()
    if _shell32.SHCreateItemFromParsingName(path, None, ctypes.byref(IID_IShellItemImageFactory),
                                            ctypes.byref(factory)) != 0:
        return None
    vtable = ctypes.cast(ctypes.cast(factory, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    hbmp = wt.HANDLE()
    try:
        # restype HRESULT: ctypes raises OSError when it reports a failure
        _GetImage(vtable[3])(factory, _SIZE(size, size), SIIGBF_ICONONLY | SIIGBF_BIGGERSIZEOK, ctypes.byref(hbmp))
    except OSError:
        return None
    finally:
        _Release(vtable[2])(factory)
    try:
        bm = _BITMAP()
        _gdi32.GetObjectW(hbmp, ctypes.sizeof(bm), ctypes.byref(bm))
        width, height = bm.width, abs(bm.height)
        if bm.bits_pixel != 32 or not width or not height:
            return None
        buf = ctypes.create_string_buffer(width * height * 4)
        _gdi32.GetBitmapBits(hbmp, len(buf), buf)
    finally:
        _gdi32.DeleteObject(hbmp)
    return png(width, height, _unpremultiply(buf.raw))
