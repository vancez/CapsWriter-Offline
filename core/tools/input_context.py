# coding: utf-8
"""
焦点输入框上下文与光标采集模块（Windows）

通过只读、非侵入式方式一次采集当前焦点输入框的编辑态快照：
- 光标/选区的屏幕矩形（用于状态 Toast 精准锚定，修复 Chromium 宽矩形误杀与空框居中问题）
- 光标/选区前文本（text_before）
- 当前选中待替换文本（selected_text，无需模拟 Ctrl+C）
- 光标/选区后文本（text_after）
- 光标/选区字符偏移（cursor_start / cursor_end，可用时提供）

采集优先级：
1. Windows UI Automation（TextPattern / TextPattern2 -> ValuePattern）
   支持 Chrome / Edge / MindFS(Lexical) / Electron / VS Code / Word / 新记事本等；
2. Win32 原生消息（GetGUIThreadInfo + SendMessageTimeoutW(EM_GETSEL / WM_GETTEXT)）
   覆盖经典 Win32 Edit / RichEdit 控件；
3. 全程做密码框拦截、可编辑控件校验、进程黑名单过滤及独立 STA 线程超时保护。
"""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import platform
import queue
import re
import threading
import uuid
from typing import Iterable, Optional, Tuple


# ==================== UIA 常量 ====================

_CLSID_CUIAutomation = 'ff48dba4-60ef-4201-aa87-54103eef594e'
_IID_IUIAutomation = '30cbe57d-d9d0-452a-ab13-7ac5ac4825ee'

# UIA Pattern IDs
_UIA_ValuePatternId = 10002
_UIA_TextPatternId = 10014
_UIA_TextPattern2Id = 10024

# UIA ControlType IDs
_UIA_ComboBoxControlTypeId = 50003
_UIA_EditControlTypeId = 50004
_UIA_DocumentControlTypeId = 50030

# TextPatternRangeEndpoint / TextUnit
_ENDPOINT_START = 0
_ENDPOINT_END = 1
_TEXT_UNIT_CHARACTER = 0

# Chromium 内核窗口类名前缀
_CHROMIUM_CLASS_PREFIXES = ('Chrome_WidgetWin',)

# Win32 常量
_GWL_STYLE = -16
_ES_PASSWORD = 0x0020
_ES_READONLY = 0x0800
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_EM_GETSEL = 0x00B0
_SMTO_ABORTIFHUNG = 0x0002
_MAX_WIN32_TEXT_LEN = 200_000

# 清理富文本内嵌对象占位符（如 Lexical token 占位 U+FFFC）及零宽字符
_CLEAN_SPECIAL_RE = re.compile(r'[\ufffc\u200b\u200c\u200d\ufeff]')
_MULTI_SPACE_RE = re.compile(r'[ \t]+')
_MULTI_NEWLINE_RE = re.compile(r'\n{3,}')
# 过滤可能破坏 Qwen3-ASR / FunASR ChatML 模板的特殊控制标记
_CHATML_SPECIAL_RE = re.compile(r'<\|?(?:im_start|im_end|audio_start|audio_end|asr_text)\|?>')


# ==================== 数据结构 ====================

@dataclass
class InputBoxContext:
    """焦点输入框编辑态快照"""
    caret_rect: Optional[Tuple[int, int, int, int]] = None  # (left, top, right, bottom)
    text_before: str = ''                                   # 光标/选区前文本
    selected_text: str = ''                                 # 当前选中待替换文本
    text_after: str = ''                                    # 光标/选区后文本
    cursor_start: Optional[int] = None                      # 光标/选区起始偏移（可选）
    cursor_end: Optional[int] = None                        # 光标/选区结束偏移（可选）
    has_selection: bool = False                             # 是否存在非空选区
    is_editable: bool = False                               # 焦点是否确认为可编辑控件
    process_name: str = ''                                  # 前台进程名
    source: str = ''                                        # 'uia_text' / 'uia_value' / 'win32' / ''

    @property
    def has_text(self) -> bool:
        """是否采集到任何非空白的有效输入框文本（过滤空编辑器里的孤立换行，如 Lexical <p><br></p>）"""
        return bool(
            self.text_before.strip()
            or self.selected_text.strip()
            or self.text_after.strip()
        )

    @property
    def is_mid_sentence(self) -> bool:
        """光标/选区之后在同一行是否仍有非空文本（说明处于句中插入或替换态）"""
        if not self.text_after:
            return False
        first_line = self.text_after.split('\n', 1)[0]
        return bool(first_line.strip())

    def format_for_asr(
        self,
        max_before: int = 150,
        max_selected: int = 100,
        max_after: int = 100,
    ) -> str:
        """
        格式化为适合 ASR 模型（Qwen3-ASR / Fun-ASR-Nano）的纯文本上下文。

        不添加“光标前：/光标后：/选中待替换：”等人工标签，避免 Qwen3-ASR 在短音频
        或静音起拍时把标签文字一并复读输出；同时清除可能干扰模板的 ChatML 特殊标记。
        """
        if not self.has_text:
            return ''

        before = _compact_single_line(self.text_before, max_before, from_tail=True)
        selected = _compact_single_line(self.selected_text, max_selected, from_tail=False)
        after = _compact_single_line(self.text_after, max_after, from_tail=False)

        parts = [p for p in (before, selected, after) if p]
        merged = ' '.join(parts)
        merged = _CHATML_SPECIAL_RE.sub(' ', merged)
        return _MULTI_SPACE_RE.sub(' ', merged).strip()

    def format_for_llm(
        self,
        max_before: int = 300,
        max_selected: int = 300,
        max_after: int = 200,
    ) -> str:
        """
        格式化为适合 LLM 润色的结构化上下文，使用内联标记标出光标插入点或待替换选区。
        """
        if not self.has_text:
            return ''

        before = self.text_before[-max_before:] if max_before > 0 else ''
        selected = self.selected_text[:max_selected] if max_selected > 0 else ''
        after = self.text_after[:max_after] if max_after > 0 else ''

        if not (before.strip() or selected.strip() or after.strip()):
            return ''

        pos_hint = ''
        if self.cursor_start is not None:
            if self.has_selection and self.cursor_end is not None:
                pos_hint = f'（光标选区位置：{self.cursor_start}..{self.cursor_end}）'
            else:
                pos_hint = f'（光标偏移：{self.cursor_start}）'

        if self.has_selection and selected:
            return (
                f'输入框上下文{pos_hint}（<SELECTION>...</SELECTION> 为当前选中待替换内容；'
                f'请仅输出用于替换该选区的新内容，保持与前后文衔接，严禁重复输出前后文）：\n'
                f'{before}<SELECTION>{selected}</SELECTION>{after}'
            )

        return (
            f'输入框上下文{pos_hint}（<CURSOR> 为当前光标插入位置；'
            f'仅作语境、标点与风格参考，严禁重复输出前后已有内容）：\n'
            f'{before}<CURSOR>{after}'
        )


def _clean_text(text: str) -> str:
    """规范化换行并清理富文本对象占位符"""
    if not text:
        return ''
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = _CLEAN_SPECIAL_RE.sub('', text)
    text = _MULTI_NEWLINE_RE.sub('\n\n', text)
    return text


def _compact_single_line(text: str, max_len: int, from_tail: bool) -> str:
    """压成单行紧凑文本供 ASR 使用"""
    if not text or max_len <= 0:
        return ''
    cleaned = _MULTI_SPACE_RE.sub(' ', text.replace('\n', ' ')).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[-max_len:] if from_tail else cleaned[:max_len]


# ==================== COM / UIA 底层工具 ====================

class _GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', ctypes.c_ulong),
        ('Data2', ctypes.c_ushort),
        ('Data3', ctypes.c_ushort),
        ('Data4', ctypes.c_ubyte * 8),
    ]


def _make_guid(s: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(s).bytes_le)


def _com_call(ptr, index: int, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    func = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])
    return func(ptr, *args)


def _com_release(ptr) -> None:
    if ptr and getattr(ptr, 'value', ptr):
        try:
            _com_call(ptr, 2, ctypes.c_ulong, [])
        except Exception:
            pass


def _bstr_to_str(ptr_val) -> str:
    if not ptr_val:
        return ''
    try:
        return ctypes.wstring_at(ptr_val)
    except Exception:
        return ''
    finally:
        try:
            ctypes.windll.oleaut32.SysFreeString(ctypes.c_void_p(ptr_val))
        except Exception:
            pass


def _read_safearray_doubles(sa) -> list:
    oleaut32 = ctypes.windll.oleaut32
    lo = ctypes.c_long()
    hi = ctypes.c_long()
    if oleaut32.SafeArrayGetLBound(sa, 1, ctypes.byref(lo)) != 0:
        return []
    if oleaut32.SafeArrayGetUBound(sa, 1, ctypes.byref(hi)) != 0:
        return []
    count = hi.value - lo.value + 1
    if count <= 0:
        return []
    data = ctypes.c_void_p()
    if oleaut32.SafeArrayAccessData(sa, ctypes.byref(data)) != 0:
        return []
    try:
        vals = (ctypes.c_double * count).from_address(data.value)
        return list(vals)
    finally:
        oleaut32.SafeArrayUnaccessData(sa)


def _range_rects(rng) -> list:
    """读取 IUIAutomationTextRange 的屏幕矩形列表 [(left, top, width, height), ...]"""
    oleaut32 = ctypes.windll.oleaut32
    sa = ctypes.c_void_p()
    # IUIAutomationTextRange::GetBoundingRectangles (vtable 10)
    hr = _com_call(rng, 10, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(sa))
    if hr != 0 or not sa:
        return []
    try:
        vals = _read_safearray_doubles(sa)
        return [tuple(vals[i:i + 4]) for i in range(0, len(vals) - 3, 4)]
    finally:
        oleaut32.SafeArrayDestroy(sa)


def _range_text(rng, max_len: int = -1) -> str:
    """读取 IUIAutomationTextRange 文本（vtable 12: GetText）"""
    bstr = ctypes.c_void_p()
    hr = _com_call(
        rng, 12, ctypes.c_long,
        [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
        max_len, ctypes.byref(bstr)
    )
    if hr != 0:
        return ''
    return _bstr_to_str(bstr.value)


def _range_clone(rng) -> ctypes.c_void_p:
    """IUIAutomationTextRange::Clone (vtable 3)"""
    out = ctypes.c_void_p()
    hr = _com_call(rng, 3, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))
    return out if hr == 0 else ctypes.c_void_p()


def _range_compare_endpoints(rng, src_ep: int, other, dst_ep: int) -> Optional[int]:
    """IUIAutomationTextRange::CompareEndpoints (vtable 5)"""
    cmp_val = ctypes.c_int()
    hr = _com_call(
        rng, 5, ctypes.c_long,
        [ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)],
        src_ep, other, dst_ep, ctypes.byref(cmp_val)
    )
    return cmp_val.value if hr == 0 else None


def _range_move_endpoint_by_unit(rng, endpoint: int, unit: int, count: int) -> Optional[int]:
    """IUIAutomationTextRange::MoveEndpointByUnit (vtable 14)"""
    moved = ctypes.c_int()
    hr = _com_call(
        rng, 14, ctypes.c_long,
        [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)],
        endpoint, unit, count, ctypes.byref(moved)
    )
    return moved.value if hr == 0 else None


def _range_move_endpoint_by_range(rng, src_ep: int, other, dst_ep: int) -> bool:
    """IUIAutomationTextRange::MoveEndpointByRange (vtable 15)"""
    hr = _com_call(
        rng, 15, ctypes.c_long,
        [ctypes.c_int, ctypes.c_void_p, ctypes.c_int],
        src_ep, other, dst_ep
    )
    return hr == 0


def _validate_screen_rect(
    rect_xywh: Tuple[float, float, float, float],
    target_hwnd: int,
    allow_wide: bool = True,
) -> Optional[Tuple[int, int, int, int]]:
    """
    校验 (left, top, width, height) 并转换为合法的屏幕矩形 (left, top, right, bottom)。

    对 TextPattern::GetSelection 返回的选区或词级宽矩形（allow_wide=True）不再以 width>64 误杀，
    只要高度在正常行高范围且位于目标窗口内即保留。
    """
    user32 = ctypes.windll.user32
    left, top, width, height = rect_xywh
    if height < 4 or height > 400 or width < 0:
        return None
    if not allow_wide and width > 64:
        return None

    win_rect = wintypes.RECT()
    has_win_rect = bool(user32.GetWindowRect(target_hwnd, ctypes.byref(win_rect)))
    if has_win_rect:
        win_w = max(64, win_rect.right - win_rect.left)
        if width > win_w + 100:
            return None

    left_i = int(round(left))
    top_i = int(round(top))
    right_i = left_i + max(1, int(round(width)))
    bottom_i = top_i + int(round(height))

    # 虚拟屏幕范围校验（兼容多显示器）
    vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    vy = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
    vw = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
    vh = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
    if not (vx - 8 <= left_i <= vx + vw + 8 and vy - 8 <= top_i <= vy + vh + 8):
        return None

    if has_win_rect:
        pad = 50
        if not (win_rect.left - pad <= left_i <= win_rect.right + pad
                and win_rect.top - pad <= top_i <= win_rect.bottom + pad):
            return None

    return (left_i, top_i, right_i, bottom_i)


def _element_anchor_rect(el, target_hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """
    当精确光标矩形取不到（例如 Lexical / contenteditable 空框或空行）时，
    回退到焦点可编辑控件自身的输入起点矩形，避免 Toast 跳回屏幕正中央。
    """
    er = wintypes.RECT()
    # IUIAutomationElement::get_CurrentBoundingRectangle (vtable 43)
    hr = _com_call(el, 43, ctypes.c_long, [ctypes.POINTER(wintypes.RECT)], ctypes.byref(er))
    if hr != 0:
        return None
    ew = er.right - er.left
    eh = er.bottom - er.top
    if ew < 16 or eh < 10:
        return None
    # 输入起点：控件左上偏内，高度限制为单行高度以便 Toast 紧贴输入框上方/下方
    anchor_left = er.left + min(14, ew // 4)
    anchor_top = er.top + min(8, eh // 4)
    anchor_h = min(eh, 42)
    return _validate_screen_rect((anchor_left, anchor_top, 2, anchor_h), target_hwnd, allow_wide=True)


def _get_process_name(hwnd: int) -> str:
    """获取窗口对应的进程名（例如 chrome.exe）"""
    try:
        user32 = ctypes.windll.user32
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ''
        import psutil
        return psutil.Process(pid.value).name()
    except Exception:
        return ''


def _is_chromium_window(hwnd: int) -> bool:
    user32 = ctypes.windll.user32
    cls_buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls_buf, 256)
    return any(cls_buf.value.startswith(p) for p in _CHROMIUM_CLASS_PREFIXES)


# ==================== Win32 兜底读取 ====================

def _capture_win32_edit(
    hwnd: int,
    max_before: int,
    max_selected: int,
    max_after: int,
) -> Optional[Tuple[str, str, str, int, int]]:
    """
    通过 Win32 GetGUIThreadInfo + SendMessageTimeoutW 读取经典 Edit/RichEdit 的
    (text_before, selected_text, text_after, sel_start, sel_end)。
    """
    try:
        user32 = ctypes.windll.user32

        class _GUITHREADINFO(ctypes.Structure):
            _fields_ = [
                ('cbSize', wintypes.DWORD),
                ('flags', wintypes.DWORD),
                ('hwndActive', wintypes.HWND),
                ('hwndFocus', wintypes.HWND),
                ('hwndCapture', wintypes.HWND),
                ('hwndMenuOwner', wintypes.HWND),
                ('hwndMoveSize', wintypes.HWND),
                ('hwndCaret', wintypes.HWND),
                ('rcCaret', wintypes.RECT),
            ]

        tid = user32.GetWindowThreadProcessId(hwnd, None)
        if not tid:
            return None
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if not user32.GetGUIThreadInfo(tid, ctypes.byref(info)):
            return None
        focus_hwnd = info.hwndFocus or info.hwndCaret
        if not focus_hwnd:
            return None

        # 密码框 / 只读框直接拦截
        style = user32.GetWindowLongW(focus_hwnd, _GWL_STYLE)
        if (style & _ES_PASSWORD) or (style & _ES_READONLY):
            return None

        # 确认是 Edit / RichEdit 类控件，避免误读非输入框窗口标题
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(focus_hwnd, cls_buf, 128)
        cls_lower = cls_buf.value.lower()
        if not any(k in cls_lower for k in ('edit', 'richedit', 'scintilla')):
            return None

        # 读取选区范围 EM_GETSEL
        start = ctypes.c_ulong(0)
        end = ctypes.c_ulong(0)
        res = ctypes.c_size_t(0)
        ok_sel = user32.SendMessageTimeoutW(
            focus_hwnd, _EM_GETSEL,
            ctypes.byref(start), ctypes.byref(end),
            _SMTO_ABORTIFHUNG, 50, ctypes.byref(res)
        )
        if not ok_sel:
            return None

        # 读取文本长度
        ok_len = user32.SendMessageTimeoutW(
            focus_hwnd, _WM_GETTEXTLENGTH, 0, 0,
            _SMTO_ABORTIFHUNG, 50, ctypes.byref(res)
        )
        if not ok_len:
            return None
        text_len = int(res.value)
        if text_len <= 0 or text_len > _MAX_WIN32_TEXT_LEN:
            return ('', '', '', 0, 0) if text_len == 0 else None

        buf = ctypes.create_unicode_buffer(text_len + 1)
        ok_txt = user32.SendMessageTimeoutW(
            focus_hwnd, _WM_GETTEXT, text_len + 1, ctypes.byref(buf),
            _SMTO_ABORTIFHUNG, 50, ctypes.byref(res)
        )
        if not ok_txt:
            return None

        full_text = buf.value
        # Win32 Edit 内部偏移按 \r\n 计数，先在原文切分再做换行规范化
        s_idx = max(0, min(int(start.value), len(full_text)))
        e_idx = max(s_idx, min(int(end.value), len(full_text)))

        raw_before = full_text[max(0, s_idx - max_before):s_idx]
        raw_sel = full_text[s_idx:e_idx][:max_selected]
        raw_after = full_text[e_idx:e_idx + max_after]

        return (
            _clean_text(raw_before),
            _clean_text(raw_sel),
            _clean_text(raw_after),
            s_idx,
            e_idx,
        )
    except Exception:
        return None


# ==================== UIA 核心采集逻辑 ====================

def _extract_before_after_from_range(
    sel_rng,
    doc_rng,
    max_before: int,
    max_after: int,
) -> Tuple[str, str]:
    """
    基于选区/光标 range 与文档边界 doc_rng 提取 (text_before, text_after)。
    优先使用 MoveEndpointByUnit 并夹紧在 doc_rng 内，避免在大文档里读全文或越界读网页。
    """
    text_before = ''
    text_after = ''

    # 1. 光标/选区前文本
    if max_before > 0:
        b_rng = _range_clone(sel_rng)
        if b_rng:
            try:
                if _range_move_endpoint_by_range(b_rng, _ENDPOINT_END, sel_rng, _ENDPOINT_START):
                    moved = _range_move_endpoint_by_unit(
                        b_rng, _ENDPOINT_START, _TEXT_UNIT_CHARACTER, -max_before
                    )
                    if moved is not None:
                        if doc_rng:
                            cmp_start = _range_compare_endpoints(
                                b_rng, _ENDPOINT_START, doc_rng, _ENDPOINT_START
                            )
                            if cmp_start is not None and cmp_start < 0:
                                _range_move_endpoint_by_range(
                                    b_rng, _ENDPOINT_START, doc_rng, _ENDPOINT_START
                                )
                        text_before = _range_text(b_rng, max_before)
            finally:
                _com_release(b_rng)

        # 回退：部分控件不支持 MoveEndpointByUnit，改用 doc_rng 截断到 sel.Start
        if not text_before and doc_rng:
            cmp_sel = _range_compare_endpoints(sel_rng, _ENDPOINT_START, doc_rng, _ENDPOINT_START)
            if cmp_sel is not None and cmp_sel > 0:
                d_before = _range_clone(doc_rng)
                if d_before:
                    try:
                        if _range_move_endpoint_by_range(d_before, _ENDPOINT_END, sel_rng, _ENDPOINT_START):
                            full_before = _range_text(d_before, 8192)
                            if full_before:
                                text_before = full_before[-max_before:]
                    finally:
                        _com_release(d_before)

    # 2. 光标/选区后文本
    if max_after > 0:
        a_rng = _range_clone(sel_rng)
        if a_rng:
            try:
                if _range_move_endpoint_by_range(a_rng, _ENDPOINT_START, sel_rng, _ENDPOINT_END):
                    moved = _range_move_endpoint_by_unit(
                        a_rng, _ENDPOINT_END, _TEXT_UNIT_CHARACTER, max_after
                    )
                    if moved is not None:
                        if doc_rng:
                            cmp_end = _range_compare_endpoints(
                                a_rng, _ENDPOINT_END, doc_rng, _ENDPOINT_END
                            )
                            if cmp_end is not None and cmp_end > 0:
                                _range_move_endpoint_by_range(
                                    a_rng, _ENDPOINT_END, doc_rng, _ENDPOINT_END
                                )
                        text_after = _range_text(a_rng, max_after)
            finally:
                _com_release(a_rng)

        # 回退：用 doc_rng 从 sel.End 读起
        if not text_after and doc_rng:
            cmp_sel = _range_compare_endpoints(sel_rng, _ENDPOINT_END, doc_rng, _ENDPOINT_END)
            if cmp_sel is not None and cmp_sel < 0:
                d_after = _range_clone(doc_rng)
                if d_after:
                    try:
                        if _range_move_endpoint_by_range(d_after, _ENDPOINT_START, sel_rng, _ENDPOINT_END):
                            text_after = _range_text(d_after, max_after)
                    finally:
                        _com_release(d_after)

    return _clean_text(text_before), _clean_text(text_after)


def _query_uia_sync(
    uia,
    target_hwnd: int,
    need_caret: bool,
    need_text: bool,
    max_before: int,
    max_selected: int,
    max_after: int,
) -> InputBoxContext:
    """在已初始化 STA 的线程上执行单次 UIA 采集"""
    ctx = InputBoxContext()
    is_chromium = _is_chromium_window(target_hwnd)

    # IUIAutomation::GetFocusedElement (vtable 8)
    el = ctypes.c_void_p()
    hr = _com_call(uia, 8, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(el))
    if hr != 0 or not el:
        return ctx

    try:
        # 1. 密码框强拦截：IUIAutomationElement::get_CurrentIsPassword (vtable 35, BOOL=c_int)
        is_pwd = ctypes.c_int(0)
        if _com_call(el, 35, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(is_pwd)) == 0:
            if is_pwd.value:
                return ctx

        # 2. 控件类型校验：get_CurrentControlType (vtable 21)
        ctrl_type = ctypes.c_int(0)
        _com_call(el, 21, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ctrl_type))
        ct = ctrl_type.value

        # 检查 ValuePattern（用来判断只读状态，以及作为文本回退源）
        vp = ctypes.c_void_p()
        has_vp = (
            _com_call(el, 16, ctypes.c_long, [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                      _UIA_ValuePatternId, ctypes.byref(vp)) == 0
            and bool(vp.value)
        )
        is_read_only = False
        try:
            if has_vp:
                ro = ctypes.c_int(0)
                if _com_call(vp, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ro)) == 0:
                    is_read_only = bool(ro.value)

            # 判定焦点是否属于可编辑输入控件：
            # - Edit / ComboBox：绝大多数输入框（含 Chrome <input>/<textarea>/contenteditable）
            # - 非 Chromium 的 Document（如 Word / 新版记事本 / 富文本编辑器）：非只读时允许
            # - Chromium 的 Document (50030) 通常是整个浏览网页，严禁当作输入框读取
            is_editable = (
                (ct in (_UIA_EditControlTypeId, _UIA_ComboBoxControlTypeId) and not is_read_only)
                or (ct == _UIA_DocumentControlTypeId and not is_chromium and not is_read_only)
            )
            ctx.is_editable = is_editable

            # 如果既不需要光标又不可编辑，直接结束
            if not is_editable and not need_caret:
                return ctx

            # 3. 尝试 TextPattern2（仅用于拿最精确的 1px 光标矩形和回退 range）
            caret_rng = ctypes.c_void_p()
            pat2 = ctypes.c_void_p()
            if _com_call(el, 16, ctypes.c_long, [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                         _UIA_TextPattern2Id, ctypes.byref(pat2)) == 0 and pat2:
                try:
                    is_active = ctypes.c_int(0)
                    rng = ctypes.c_void_p()
                    if _com_call(pat2, 10, ctypes.c_long,
                                 [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_void_p)],
                                 ctypes.byref(is_active), ctypes.byref(rng)) == 0 and rng:
                        if is_active.value:
                            caret_rng = rng
                        else:
                            _com_release(rng)
                finally:
                    _com_release(pat2)

            # 4. 尝试 TextPattern（拿完整选区 GetSelection + 文档范围 DocumentRange）
            sel_rng = ctypes.c_void_p()
            doc_rng = ctypes.c_void_p()
            pat = ctypes.c_void_p()
            if _com_call(el, 16, ctypes.c_long, [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                         _UIA_TextPatternId, ctypes.byref(pat)) == 0 and pat:
                try:
                    # DocumentRange (vtable 7)
                    dr = ctypes.c_void_p()
                    if _com_call(pat, 7, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(dr)) == 0 and dr:
                        doc_rng = dr

                    # GetSelection (vtable 5)
                    arr = ctypes.c_void_p()
                    if _com_call(pat, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(arr)) == 0 and arr:
                        try:
                            count = ctypes.c_int(0)
                            _com_call(arr, 3, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(count))
                            if count.value > 0:
                                r0 = ctypes.c_void_p()
                                if _com_call(arr, 4, ctypes.c_long,
                                             [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                                             0, ctypes.byref(r0)) == 0 and r0:
                                    sel_rng = r0
                        finally:
                            _com_release(arr)
                finally:
                    _com_release(pat)

            try:
                # 5. 提取文本上下文（仅当确认是可编辑控件）
                if need_text and is_editable:
                    active_rng = sel_rng if sel_rng else caret_rng
                    if active_rng:
                        raw_sel = _range_text(active_rng, max_selected)
                        cleaned_sel = _clean_text(raw_sel)
                        ctx.selected_text = cleaned_sel
                        ctx.has_selection = bool(cleaned_sel)

                        ctx.text_before, ctx.text_after = _extract_before_after_from_range(
                            active_rng, doc_rng, max_before, max_after
                        )
                        # 空富文本框（如 Lexical / Chromium contenteditable）的占位提示文字常以
                        # text_after 形式暴露；若与控件自身 Name / HelpText 完全一致则过滤
                        if (
                            not ctx.text_before.strip()
                            and not ctx.selected_text.strip()
                            and ctx.text_after.strip()
                        ):
                            after_s = ctx.text_after.strip()
                            for prop_idx in (23, 31):  # CurrentName / CurrentHelpText
                                bptr = ctypes.c_void_p()
                                if _com_call(
                                    el, prop_idx, ctypes.c_long,
                                    [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(bptr)
                                ) == 0 and bptr.value:
                                    prop_val = _clean_text(_bstr_to_str(bptr.value)).strip()
                                    if prop_val and prop_val == after_s:
                                        ctx.text_after = ''
                                        break
                        ctx.source = 'uia_text'
                    elif doc_rng:
                        doc_text = _clean_text(_range_text(doc_rng, 4096))
                        if doc_text:
                            ctx.text_before = doc_text[-max_before:] if max_before > 0 else ''
                            ctx.source = 'uia_text'

                    # 如果 TextPattern 没拿到任何文本，尝试 ValuePattern 兜底
                    if not ctx.has_text and has_vp:
                        vptr = ctypes.c_void_p()
                        if _com_call(vp, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(vptr)) == 0:
                            val = _clean_text(_bstr_to_str(vptr.value))
                            if val:
                                ctx.text_before = val[-max_before:] if max_before > 0 else ''
                                ctx.source = 'uia_value'

                # 6. 提取光标/选区锚定矩形（供状态 Toast 定位）
                if need_caret:
                    # 6a. 优先精确的 TextPattern2::GetCaretRange（已通过 is_active 校验）
                    if caret_rng:
                        rects = _range_rects(caret_rng)
                        if rects:
                            ctx.caret_rect = _validate_screen_rect(rects[-1], target_hwnd, allow_wide=True)

                    # 6b. 次选 TextPattern::GetSelection（仅可编辑控件，放宽宽度限制，不再误杀 MindFS 82px 宽矩形）
                    if ctx.caret_rect is None and is_editable and sel_rng:
                        rects = _range_rects(sel_rng)
                        if rects:
                            # 有多行选区时取末行矩形，单行直接取 rects[0]
                            ctx.caret_rect = _validate_screen_rect(rects[-1], target_hwnd, allow_wide=True)

                    # 6c. 兜底：若焦点明确是可编辑输入控件（如空 Lexical 输入框/空行），退回输入框自身起点
                    if ctx.caret_rect is None and is_editable:
                        ctx.caret_rect = _element_anchor_rect(el, target_hwnd)
            finally:
                _com_release(sel_rng)
                _com_release(doc_rng)
                _com_release(caret_rng)
        finally:
            if has_vp:
                _com_release(vp)
    finally:
        _com_release(el)

    return ctx


# ==================== 独立 COM STA 工作线程（防卡死 / 复用 UIA 实例） ====================

class _UIAWorker:
    """
    专用 STA 线程执行 UIA 采集：
    - 复用单个 CUIAutomation 实例，降低每次录音开销；
    - 支持调用方硬超时，前台应用假死时绝不阻塞主循环或录音线程。
    """

    def __init__(self) -> None:
        self._req_queue: queue.Queue = queue.Queue(maxsize=4)
        self._busy_lock = threading.Lock()
        self._busy = False
        self._thread = threading.Thread(target=self._run, daemon=True, name='UIAContextWorker')
        self._thread.start()

    def _run(self) -> None:
        uia = None
        try:
            # 使用独立 WinDLL 实例，避免与 audio_mute 等模块共享 ctypes.windll.ole32 的 argtypes
            ole32 = ctypes.WinDLL('ole32')
            ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            ole32.CoInitializeEx.restype = ctypes.c_long
            ole32.CoCreateInstance.argtypes = [
                ctypes.POINTER(_GUID),
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(_GUID),
                ctypes.POINTER(ctypes.c_void_p),
            ]
            ole32.CoCreateInstance.restype = ctypes.c_long

            ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
            clsid = _make_guid(_CLSID_CUIAutomation)
            iid = _make_guid(_IID_IUIAutomation)
            uia_ptr = ctypes.c_void_p()
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(uia_ptr)
            )
            if hr == 0 and uia_ptr:
                uia = uia_ptr
        except Exception:
            uia = None

        while True:
            item = self._req_queue.get()
            if item is None:
                break
            fn, done_ev, result_box = item
            try:
                if uia is not None:
                    result_box['value'] = fn(uia)
            except Exception as e:
                result_box['error'] = e
            finally:
                with self._busy_lock:
                    self._busy = False
                done_ev.set()

    def run(self, fn, timeout: float = 0.15):
        with self._busy_lock:
            if self._busy:
                return None
            self._busy = True
        done_ev = threading.Event()
        result_box = {}
        try:
            self._req_queue.put_nowait((fn, done_ev, result_box))
        except queue.Full:
            with self._busy_lock:
                self._busy = False
            return None
        if not done_ev.wait(timeout=timeout):
            return None
        return result_box.get('value')


_worker_lock = threading.Lock()
_worker: Optional[_UIAWorker] = None


def _get_worker() -> _UIAWorker:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = _UIAWorker()
        return _worker


# ==================== 对外统一 API ====================

_dpi_initialized = False


def _ensure_dpi_aware() -> None:
    """确保进程已开启系统 DPI 感知，使 Win32 窗口坐标与 UIA 物理像素坐标一致"""
    global _dpi_initialized
    if _dpi_initialized:
        return
    _dpi_initialized = True
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def capture_input_context(
    hwnd: int = 0,
    need_caret: bool = True,
    need_text: bool = True,
    max_before: int = 300,
    max_selected: int = 300,
    max_after: int = 200,
    blacklist: Optional[Iterable[str]] = None,
    timeout: float = 0.15,
) -> InputBoxContext:
    """
    采集当前前台焦点输入框的光标矩形与前后文/选中文本快照（同步，带硬超时）。

    Args:
        hwnd: 目标窗口句柄；为 0 时使用当前前台窗口
        need_caret: 是否采集光标锚定矩形
        need_text: 是否采集光标前后与选中文本
        max_before: 光标前最多读取字符数
        max_selected: 选中文本最多读取字符数
        max_after: 光标后最多读取字符数
        blacklist: 禁止读取输入框文本的进程名列表（大小写不敏感）
        timeout: UIA 查询硬超时（秒）
    """
    if platform.system() != 'Windows':
        return InputBoxContext()

    _ensure_dpi_aware()

    try:
        user32 = ctypes.windll.user32
        fg = user32.GetForegroundWindow()
        target = hwnd or fg
        if not target:
            return InputBoxContext()
        if hwnd and fg and fg != hwnd:
            return InputBoxContext()
        if not user32.IsWindowVisible(target) or user32.IsIconic(target):
            return InputBoxContext()

        process_name = _get_process_name(target)
        if need_text and blacklist and process_name:
            proc_lower = process_name.lower()
            if any(b.lower() == proc_lower for b in blacklist):
                need_text = False

        # 1. 先尝试极快的 Win32 GetGUIThreadInfo 拿光标矩形（标准控件 <0.5ms）
        win32_caret = None
        if need_caret:
            try:
                from .window_detector import _get_caret_rect_win32
                win32_caret = _get_caret_rect_win32(target)
            except Exception:
                win32_caret = None

        # 2. 如果还需要文本，或 Win32 没拿到光标，则走 UIA 单次采集
        need_uia_caret = need_caret and (win32_caret is None)
        ctx = InputBoxContext(caret_rect=win32_caret, process_name=process_name)

        if need_text or need_uia_caret:
            uia_ctx = _get_worker().run(
                lambda uia: _query_uia_sync(
                    uia,
                    target_hwnd=target,
                    need_caret=need_uia_caret,
                    need_text=need_text,
                    max_before=max_before,
                    max_selected=max_selected,
                    max_after=max_after,
                ),
                timeout=timeout,
            )
            if isinstance(uia_ctx, InputBoxContext):
                if win32_caret is not None:
                    uia_ctx.caret_rect = win32_caret
                uia_ctx.process_name = process_name
                ctx = uia_ctx

        # 3. 若 UIA 未取到文本（例如经典 Win32 Edit），走 Win32 SendMessageTimeoutW 兜底
        if need_text and not ctx.has_text and not _is_chromium_window(target):
            win32_res = _capture_win32_edit(target, max_before, max_selected, max_after)
            if win32_res is not None:
                before, selected, after, s_idx, e_idx = win32_res
                ctx.text_before = before
                ctx.selected_text = selected
                ctx.text_after = after
                ctx.cursor_start = s_idx
                ctx.cursor_end = e_idx
                ctx.has_selection = bool(selected)
                ctx.is_editable = True
                ctx.source = 'win32'

        return ctx
    except Exception:
        return InputBoxContext()


async def capture_input_context_async(**kwargs) -> InputBoxContext:
    """异步包装：在后台线程执行采集，不阻塞 asyncio 事件循环"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: capture_input_context(**kwargs))
