# coding: utf-8
"""
Toast 圆角分层外壳（Windows）

Tk 在 Windows 上只能通过 SetWindowRgn 裁剪窗口形状，边缘是 1bit 硬裁剪，
圆角会出现明显锯齿（Win11 的 DWM 原生圆角对无边框窗口也未必生效）。

本模块用 ctypes 创建一个独立的分层弹出窗口（WS_EX_LAYERED + WS_EX_TRANSPARENT）
作为“外壳”：
  - 宿主 Tk 窗口设为全透明（-alpha 0），只负责布局与接收鼠标/键盘事件；
  - 外壳窗口通过 PrintWindow 抓取宿主内容，用解析式抗锯齿圆角蒙版生成
    预乘 alpha 的 32 位位图，再通过 UpdateLayeredWindow 显示；
  - 外壳带 WS_EX_TRANSPARENT，鼠标事件会穿透到下方宿主 Tk 窗口，
    因此拖动、悬停、复制等原有交互不受影响。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Optional

import numpy as np

from . import logger

_user32 = ctypes.WinDLL('user32', use_last_error=True)
_gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)

# ============================================================
# Win32 常量与结构
# ============================================================

_GWL_EXSTYLE = -20
_WS_POPUP = 0x80000000
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOPMOST = 0x00000008

_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_NOZORDER = 0x0004

_SW_SHOWNOACTIVATE = 4
_PW_RENDERFULLCONTENT = 2
_SRCCOPY = 0x00CC0020
_ULW_ALPHA = 2
_AC_SRC_OVER = 0
_AC_SRC_ALPHA = 1
_HWND_TOPMOST = -1


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ('biSize', wintypes.DWORD),
        ('biWidth', wintypes.LONG),
        ('biHeight', wintypes.LONG),
        ('biPlanes', wintypes.WORD),
        ('biBitCount', wintypes.WORD),
        ('biCompression', wintypes.DWORD),
        ('biSizeImage', wintypes.DWORD),
        ('biXPelsPerMeter', wintypes.LONG),
        ('biYPelsPerMeter', wintypes.LONG),
        ('biClrUsed', wintypes.DWORD),
        ('biClrImportant', wintypes.DWORD),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ('BlendOp', ctypes.c_ubyte),
        ('BlendFlags', ctypes.c_ubyte),
        ('SourceConstantAlpha', ctypes.c_ubyte),
        ('AlphaFormat', ctypes.c_ubyte),
    ]


# 函数签名（显式声明，避免 64 位句柄被截断）
_user32.GetParent.argtypes = [wintypes.HWND]
_user32.GetParent.restype = wintypes.HWND
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindow.restype = wintypes.BOOL
_user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
_user32.PrintWindow.restype = wintypes.BOOL
_user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC,
    ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.SIZE),
    wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    wintypes.DWORD, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
]
_user32.UpdateLayeredWindow.restype = wintypes.BOOL
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int

_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL
_gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL
_gdi32.BitBlt.argtypes = [
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
]
_gdi32.BitBlt.restype = wintypes.BOOL


def get_wrapper_hwnd(window) -> int:
    """获取 Tk Toplevel 对应的顶层包装窗口 HWND（无装饰窗口下与内层窗口重合）"""
    inner = window.winfo_id()
    parent = _user32.GetParent(inner)
    return int(parent or inner)


def _rounded_mask(w: int, h: int, radius: int) -> np.ndarray:
    """解析式抗锯齿圆角矩形覆盖率蒙版（float32，0..1）

    用像素中心到圆角矩形边界的有符号距离计算覆盖率（1px 过渡），
    等效于高倍超采样但计算量很小。
    """
    if radius <= 0:
        return np.ones((h, w), dtype=np.float32)

    r = float(min(radius, w / 2.0, h / 2.0))
    xs = np.arange(w, dtype=np.float32) + 0.5
    ys = np.arange(h, dtype=np.float32) + 0.5
    # 到圆角矩形中心区域的距离（>0 表示已在圆角区域）
    qx = np.abs(xs - w / 2.0) - (w / 2.0 - r)
    qy = np.abs(ys - h / 2.0) - (h / 2.0 - r)

    qx_pos = np.maximum(qx, 0.0)[None, :]
    qy_pos = np.maximum(qy, 0.0)[:, None]
    outside = np.sqrt(qx_pos * qx_pos + qy_pos * qy_pos)
    inside = np.minimum(np.maximum(qx[None, :], qy[:, None]), 0.0)
    # 有符号距离：内部为负，外部为正
    sdf = outside + inside - r

    coverage = np.clip(0.5 - sdf, 0.0, 1.0)
    return coverage.astype(np.float32)


class LayeredShell:
    """展示带抗锯齿圆角内容的分层外壳窗口"""

    def __init__(self, host_hwnd: int) -> None:
        self.host_hwnd = host_hwnd
        self._screen_dc = _user32.GetDC(None)
        if not self._screen_dc:
            raise OSError('GetDC 失败')

        self._cap_dc = None
        self._out_dc = None
        self._cap_bmp = None
        self._out_bmp = None
        self._cap_bits: Optional[ctypes.c_void_p] = None
        self._out_bits: Optional[ctypes.c_void_p] = None
        self._buf_size = (0, 0)
        self._mask = None
        self._mask_key = (0, 0, 0)

        ex_style = (
            _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW
            | _WS_EX_NOACTIVATE | _WS_EX_TOPMOST
        )
        hwnd = _user32.CreateWindowExW(
            ex_style, 'STATIC', '', _WS_POPUP,
            0, 0, 1, 1, host_hwnd, None, None, None,
        )
        if not hwnd:
            err = ctypes.get_last_error()
            self._release_buffers()
            _user32.ReleaseDC(None, self._screen_dc)
            raise OSError(f'创建分层外壳窗口失败: err={err}')
        self.hwnd = int(hwnd)

    # ---------- GDI 资源管理 ----------

    def _release_buffers(self) -> None:
        for attr in ('_cap_bmp', '_out_bmp'):
            bmp = getattr(self, attr)
            if bmp:
                _gdi32.DeleteObject(bmp)
            setattr(self, attr, None)
        for attr in ('_cap_dc', '_out_dc'):
            dc = getattr(self, attr)
            if dc:
                _gdi32.DeleteDC(dc)
            setattr(self, attr, None)
        self._cap_bits = None
        self._out_bits = None
        self._buf_size = (0, 0)

    def _ensure_buffers(self, w: int, h: int) -> None:
        if self._buf_size == (w, h) and self._cap_dc and self._out_dc:
            return
        self._release_buffers()

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h      # 负数表示自顶向下位图，内存顺序与屏幕坐标一致
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        self._cap_dc = _gdi32.CreateCompatibleDC(self._screen_dc)
        self._out_dc = _gdi32.CreateCompatibleDC(self._screen_dc)
        if not self._cap_dc or not self._out_dc:
            self._release_buffers()
            raise OSError('CreateCompatibleDC 失败')

        cap_bits = ctypes.c_void_p()
        out_bits = ctypes.c_void_p()
        self._cap_bmp = _gdi32.CreateDIBSection(
            self._cap_dc, ctypes.byref(bmi), 0, ctypes.byref(cap_bits), None, 0
        )
        self._out_bmp = _gdi32.CreateDIBSection(
            self._out_dc, ctypes.byref(bmi), 0, ctypes.byref(out_bits), None, 0
        )
        if not self._cap_bmp or not self._out_bmp:
            self._release_buffers()
            raise OSError('CreateDIBSection 失败')

        _gdi32.SelectObject(self._cap_dc, self._cap_bmp)
        _gdi32.SelectObject(self._out_dc, self._out_bmp)
        self._cap_bits = cap_bits
        self._out_bits = out_bits
        self._buf_size = (w, h)

    def _ensure_mask(self, w: int, h: int, radius: int) -> np.ndarray:
        key = (w, h, radius)
        if self._mask is None or self._mask_key != key:
            self._mask = _rounded_mask(w, h, radius)
            self._mask_key = key
        return self._mask

    # ---------- 对外接口 ----------

    def update(self, host_hwnd: int, w: int, h: int, radius: int, alpha: float) -> bool:
        """抓取宿主窗口内容并更新外壳显示（抗锯齿圆角 + 全局不透明度）"""
        if not self.hwnd or not _user32.IsWindow(self.hwnd):
            return False
        if w <= 1 or h <= 1:
            return False

        try:
            self._ensure_buffers(w, h)
        except Exception as e:
            logger.debug(f"创建外壳位图失败: {e}")
            return False

        # 抓取宿主窗口内容：优先 BitBlt 读取窗口当前 GDI 画面（同步、无延迟）；
        # PrintWindow(PW_RENDERFULLCONTENT) 读的是 DWM 合成表面，窗口刚映射或
        # 改尺寸时可能滞后一帧，抓到空白/旧画面，仅作为兜底
        ctypes.memset(self._cap_bits, 0, w * h * 4)
        ok = False
        host_dc = _user32.GetDC(host_hwnd)
        if host_dc:
            ok = bool(_gdi32.BitBlt(self._cap_dc, 0, 0, w, h, host_dc, 0, 0, _SRCCOPY))
            _user32.ReleaseDC(host_hwnd, host_dc)
        if not ok:
            ctypes.memset(self._cap_bits, 0, w * h * 4)
            ok = bool(_user32.PrintWindow(host_hwnd, self._cap_dc, _PW_RENDERFULLCONTENT))
        if not ok:
            return False

        mask = self._ensure_mask(w, h, radius)

        cap = np.frombuffer(
            (ctypes.c_ubyte * (w * h * 4)).from_address(self._cap_bits.value),
            dtype=np.uint8,
        ).reshape(h, w, 4)
        out = np.frombuffer(
            (ctypes.c_ubyte * (w * h * 4)).from_address(self._out_bits.value),
            dtype=np.uint8,
        ).reshape(h, w, 4)

        # 每像素 alpha = 圆角覆盖率 × 全局不透明度
        a = np.clip(mask * float(alpha), 0.0, 1.0)
        out[:, :, 3] = np.rint(a * 255.0).astype(np.uint8)
        # UpdateLayeredWindow 使用预乘 alpha：RGB × alpha
        rgb = cap[:, :, :3].astype(np.float32) * a[:, :, None]
        out[:, :, :3] = np.clip(np.rint(rgb), 0.0, 255.0).astype(np.uint8)

        rc = wintypes.RECT()
        if not _user32.GetWindowRect(host_hwnd, ctypes.byref(rc)):
            return False

        pt_dst = wintypes.POINT(rc.left, rc.top)
        size = wintypes.SIZE(w, h)
        pt_src = wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
        res = _user32.UpdateLayeredWindow(
            self.hwnd, None, ctypes.byref(pt_dst), ctypes.byref(size),
            self._out_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), _ULW_ALPHA,
        )
        if not res:
            logger.debug(f"UpdateLayeredWindow 失败: err={ctypes.get_last_error()}")
            return False

        _user32.ShowWindow(self.hwnd, _SW_SHOWNOACTIVATE)
        # 确保外壳位于宿主（同为置顶窗口）之上
        _user32.SetWindowPos(
            self.hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
        )
        return True

    def sync_position(self, host_hwnd: int) -> None:
        """仅同步外壳位置（拖动/滚动窗口时使用，无需重新抓取内容）"""
        if not self.hwnd or not _user32.IsWindow(self.hwnd):
            return
        rc = wintypes.RECT()
        if not _user32.GetWindowRect(host_hwnd, ctypes.byref(rc)):
            return
        # 不改变 Z 序（外壳在刷新时已置于宿主之上），只跟随宿主移动
        _user32.SetWindowPos(
            self.hwnd, None, rc.left, rc.top, 0, 0,
            _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE,
        )

    def destroy(self) -> None:
        """销毁外壳窗口并释放 GDI 资源"""
        hwnd, self.hwnd = getattr(self, 'hwnd', 0), 0
        if hwnd and _user32.IsWindow(hwnd):
            try:
                _user32.DestroyWindow(hwnd)
            except Exception:
                pass
        self._release_buffers()
        screen_dc = getattr(self, '_screen_dc', None)
        if screen_dc:
            try:
                _user32.ReleaseDC(None, screen_dc)
            except Exception:
                pass
            self._screen_dc = None
        self._mask = None
