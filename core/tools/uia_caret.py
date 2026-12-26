# coding: utf-8
"""
UI Automation 光标定位模块

部分应用（Chrome / Edge / Electron 等 Chromium 内核窗口，以及部分 UWP / WPF / 现代控件）
使用自绘光标，无法通过 GetGUIThreadInfo 获取光标位置；此模块委托 input_context 通过
Windows UI Automation 读取聚焦可编辑控件的光标/选区屏幕矩形，并在空框/空行时兜底回退
到焦点输入控件起点，避免状态 Toast 误退回到屏幕中央。
"""
from __future__ import annotations

from typing import Optional

from .input_context import capture_input_context


def get_caret_rect_uia(hwnd: int = 0) -> Optional[tuple]:
    """
    通过 UI Automation 获取输入光标的屏幕矩形 (left, top, right, bottom)

    Args:
        hwnd: 目标窗口句柄；为 0 时使用当前前台窗口
    """
    try:
        ctx = capture_input_context(
            hwnd=hwnd,
            need_caret=True,
            need_text=False,
        )
        return ctx.caret_rect
    except Exception:
        return None
