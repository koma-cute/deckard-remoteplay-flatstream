#!/usr/bin/env python3
"""Give the nested KDE desktop's host window on gamescope's X display :0 an invisible
cursor. Installed by flatstream, run when the nested desktop starts.

The nested KWin (steamos-nested-desktop) is an X11 client of gamescope's Xwayland :0. With
KWIN_FORCE_SW_CURSOR=1 (kwin-sw-cursor.sh) it draws its cursor into its own image, so the
cursor reaches the Remote Play stream, and stops setting a cursor on its host window. That
window then shows the X server's default "X" cursor, which gamescope draws on top in the
headset. KWin doesn't touch the window's cursor again in this mode, so setting it once sticks.

usage: blank-host-cursor [--wait SECONDS]
"""
import ctypes
import sys
import time

TITLE_PREFIX = b'KDE Wayland Compositor'
X = ctypes.CDLL('libX11.so.6')
c_ul, c_vp, c_uint = ctypes.c_ulong, ctypes.c_void_p, ctypes.c_uint
X.XOpenDisplay.restype = c_vp
X.XOpenDisplay.argtypes = [ctypes.c_char_p]
X.XDefaultRootWindow.restype = c_ul
X.XDefaultRootWindow.argtypes = [c_vp]
X.XQueryTree.argtypes = [c_vp, c_ul, ctypes.POINTER(c_ul), ctypes.POINTER(c_ul),
                         ctypes.POINTER(ctypes.POINTER(c_ul)), ctypes.POINTER(c_uint)]
X.XInternAtom.restype = c_ul
X.XInternAtom.argtypes = [c_vp, ctypes.c_char_p, ctypes.c_int]
X.XGetWindowProperty.argtypes = [c_vp, c_ul, c_ul, ctypes.c_long, ctypes.c_long, ctypes.c_int, c_ul,
                                 ctypes.POINTER(c_ul), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(c_ul),
                                 ctypes.POINTER(c_ul), ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte))]
X.XCreatePixmap.restype = c_ul
X.XCreatePixmap.argtypes = [c_vp, c_ul, c_uint, c_uint, c_uint]
X.XCreateGC.restype = c_vp
X.XCreateGC.argtypes = [c_vp, c_ul, c_ul, c_vp]
X.XFillRectangle.argtypes = [c_vp, c_ul, c_vp, ctypes.c_int, ctypes.c_int, c_uint, c_uint]
X.XSetForeground.argtypes = [c_vp, c_vp, c_ul]
X.XCreatePixmapCursor.restype = c_ul
X.XCreatePixmapCursor.argtypes = [c_vp, c_ul, c_ul, c_vp, c_vp, c_uint, c_uint]
X.XDefineCursor.argtypes = [c_vp, c_ul, c_ul]
X.XFree.argtypes = [c_vp]
X.XCloseDisplay.argtypes = [c_vp]


def net_wm_name(dpy, w):
    # KWin's host window sets only _NET_WM_NAME (UTF8_STRING), no WM_NAME
    atom = X.XInternAtom(dpy, b'_NET_WM_NAME', 0)
    typ, fmt, n, after = c_ul(), ctypes.c_int(), c_ul(), c_ul()
    data = ctypes.POINTER(ctypes.c_ubyte)()
    if X.XGetWindowProperty(dpy, w, atom, 0, 256, 0, 0, typ, fmt, n, after, data) != 0 or not data:
        return b''
    name = ctypes.string_at(data, n.value)
    X.XFree(data)
    return name


def kwin_windows(dpy):
    root, parent, kids, n = c_ul(), c_ul(), ctypes.POINTER(c_ul)(), c_uint()
    if not X.XQueryTree(dpy, X.XDefaultRootWindow(dpy), root, parent, kids, n):
        return []
    found = [kids[i] for i in range(n.value) if net_wm_name(dpy, kids[i]).startswith(TITLE_PREFIX)]
    if n.value:
        X.XFree(kids)
    return found


def main():
    wait = float(sys.argv[2]) if sys.argv[1:2] == ['--wait'] else 0
    dpy = X.XOpenDisplay(b':0')
    if not dpy:
        sys.exit('cannot open :0')
    deadline = time.monotonic() + wait
    while not (wins := kwin_windows(dpy)) and time.monotonic() < deadline:
        time.sleep(0.5)
    if not wins:
        sys.exit('no nested KWin window on :0')
    root = X.XDefaultRootWindow(dpy)
    pix = X.XCreatePixmap(dpy, root, 1, 1, 1)
    gc = X.XCreateGC(dpy, pix, 0, None)
    X.XSetForeground(dpy, gc, 0)
    X.XFillRectangle(dpy, pix, gc, 0, 0, 1, 1)   # all-zero mask: fully transparent
    color = (ctypes.c_char * 16)()               # XColor, unused with an empty mask
    cursor = X.XCreatePixmapCursor(dpy, pix, pix, color, color, 0, 0)
    for w in wins:
        X.XDefineCursor(dpy, w, cursor)
        print(f'blank cursor on {w:#x}')
    X.XCloseDisplay(dpy)   # the cursor stays: the window's attribute holds a reference


if __name__ == '__main__':
    main()
