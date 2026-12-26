# coding: utf-8
"""
输入状态 Toast 模块

在听写过程中用悬浮 Toast 展示识别与润色进度，同时充当输入状态指示：
  - 开始录音：正在聆听…
  - 录音中：实时中间识别结果（由服务端按间隔推送，随识别不断更新）
  - 松开按键：正在识别…
  - 最终结果到达：先显示原始识别文本，再随热词/规则修正更新
  - LLM 润色：正在润色…，随流式润色结果实时更新
  - 完成：显示最终文本，停留片刻后自动关闭

最终上屏行为保持不变（结果仍一次性输出到目标窗口）。
"""
from __future__ import annotations

import threading
from typing import Optional, TYPE_CHECKING

from config_client import ClientConfig as Config
from .. import logger

if TYPE_CHECKING:
    from core.client.app import CapsWriterClient


class StatusToast:
    """听写过程输入状态 Toast（线程安全，可从任意线程调用）"""

    # 状态常量
    IDLE = 'idle'                  # 未显示
    LISTENING = 'listening'        # 录音中
    RECOGNIZING = 'recognizing'    # 已松开，等待最终结果
    RECOGNIZED = 'recognized'      # 最终识别文本已到达（可能仍在修正）
    POLISHING = 'polishing'        # LLM 润色中
    DONE = 'done'                  # 已完成（停留后自动关闭）

    # 各状态显示的状态行
    _STATUS_TEXT = {
        LISTENING: '正在聆听…',
        RECOGNIZING: '正在识别…',
        RECOGNIZED: '识别完成',
        POLISHING: '正在润色…',
    }

    def __init__(self, app: CapsWriterClient):
        self.app = app
        self._lock = threading.RLock()
        self._manager = None            # 延迟获取 ToastMessageManager
        self._state = self.IDLE
        self._msg_id: Optional[str] = None
        self._body: str = ''            # 状态行下方的正文（中间结果/识别结果/润色结果）
        self._polish_chunks: list[str] = []

    # ========== 内部工具 ==========

    def _get_manager(self):
        """延迟获取 ToastMessageManager（避免未启用时启动 Tk 线程）"""
        if self._manager is None:
            from core.ui.toast import ToastMessageManager
            self._manager = ToastMessageManager()
        return self._manager

    def _render(self) -> str:
        """根据当前状态与正文拼接显示文本"""
        # 完成后只显示最终文本，不再额外显示“完成”状态行
        if self._state == self.DONE:
            return self._body
        status = self._STATUS_TEXT.get(self._state, '')
        if self._body:
            return f'{status}\n{self._body}' if status else self._body
        return status

    def _push(self) -> None:
        """把当前文本同步到 Toast 窗口"""
        if self._msg_id is not None and self._manager is not None:
            self._manager.replace_toast(self._msg_id, self._render())

    def _open(self, anchor_rect: Optional[tuple] = None) -> None:
        """创建新的状态 Toast 窗口"""
        if self._msg_id is not None and self._manager is not None:
            self._manager.close_toast(self._msg_id)

        from core.ui.toast import ToastMessage
        # 若调用方未传入预采样的光标矩形，则在创建 Tk 窗口之前现场读取（此时前台仍是目标输入窗口）
        if anchor_rect is None:
            try:
                from core.tools.window_detector import get_caret_rect
                anchor_rect = get_caret_rect()
            except Exception as e:
                logger.debug(f"获取输入光标位置失败: {e}")

        manager = self._get_manager()
        msg = ToastMessage(
            text=self._render(),
            font_size=Config.status_toast_font_size,
            font_family=Config.status_toast_font_family,
            bg=Config.status_toast_bg_color,
            fg=Config.status_toast_font_color,
            duration=Config.status_toast_duration,
            initial_width=Config.status_toast_max_width,
            streaming=True,     # 由本类手动控制关闭时机（finish_toast 后按 duration 自动关闭）
            window_type='label',  # Label 按需重算高度，适合整段替换的状态文本
            markdown=False,
            alpha=Config.status_toast_alpha,  # 半透明
            auto_width=True,                  # 背景随内容从小到大自适应，不一次性铺满
            anchor='caret',                   # 显示在输入光标附近
            anchor_rect=anchor_rect,          # 预读取的光标矩形；None 时居中显示
            corner_radius=Config.status_toast_radius,  # 圆角
            pause_on_hover=False,             # 悬停不暂停关闭（显示在光标附近，避免鼠标挡住后一直不消失）
        )
        self._msg_id = manager.add_message(msg)

    def _close_locked(self) -> None:
        """关闭 Toast 并清空状态（调用方需持有锁）"""
        if self._msg_id is not None and self._manager is not None:
            try:
                self._manager.close_toast(self._msg_id)
            except Exception as e:
                logger.debug(f"关闭状态 Toast 失败: {e}")
        self._msg_id = None
        self._state = self.IDLE
        self._body = ''
        self._polish_chunks.clear()

    # ========== 生命周期事件 ==========

    def start_listening(self, anchor_rect: Optional[tuple] = None) -> None:
        """开始聆听：打开状态 Toast（录音超过阈值、真正开始发送音频时调用）"""
        if not Config.status_toast:
            return
        with self._lock:
            self._state = self.LISTENING
            self._body = ''
            self._polish_chunks.clear()
            try:
                self._open(anchor_rect=anchor_rect)
            except Exception as e:
                logger.warning(f"创建状态 Toast 失败: {e}")
                self._msg_id = None
                self._state = self.IDLE

    def update_partial(self, text: str) -> None:
        """更新实时中间识别文本（录音中或等待最终结果时调用）"""
        if not Config.status_toast or not text:
            return
        with self._lock:
            if self._state in (self.POLISHING, self.DONE, self.RECOGNIZED):
                return
            if self._msg_id is None:
                # 兜底：未收到开始事件时自动打开
                self._state = self.LISTENING
                self._body = text
                try:
                    self._open()
                except Exception as e:
                    logger.warning(f"创建状态 Toast 失败: {e}")
                    self._msg_id = None
                    self._state = self.IDLE
                return
            self._body = text
            self._push()

    def on_release(self) -> None:
        """松开快捷键：进入“正在识别”状态（保留已有中间文本）"""
        if not Config.status_toast:
            return
        with self._lock:
            if self._msg_id is None or self._state != self.LISTENING:
                return
            self._state = self.RECOGNIZING
            self._push()

    def show_recognized(self, text: str) -> None:
        """显示最终识别文本（可多次调用，反映热词/规则修正后的变化）"""
        with self._lock:
            if self._msg_id is None or self._state in (self.POLISHING, self.DONE):
                return
            self._state = self.RECOGNIZED
            self._body = text
            self._push()

    def start_polishing(self) -> None:
        """进入润色阶段（保留已识别文本作为占位，首个润色片段到达后替换）"""
        with self._lock:
            if self._msg_id is None or self._state == self.DONE:
                return
            self._state = self.POLISHING
            self._polish_chunks.clear()
            self._push()

    def append_polish(self, chunk: str) -> None:
        """追加 LLM 流式润色片段（可从任意线程调用）"""
        if not chunk:
            return
        with self._lock:
            if self._msg_id is None or self._state == self.DONE:
                return
            if self._state != self.POLISHING:
                self._state = self.POLISHING
                self._polish_chunks.clear()
            self._polish_chunks.append(chunk)
            self._body = ''.join(self._polish_chunks).strip()
            self._push()

    def finish(self, text: str) -> None:
        """完成：展示最终文本，停留 status_toast_duration 后自动关闭"""
        with self._lock:
            if self._msg_id is None:
                return
            if not text:
                self._close_locked()
                return
            self._state = self.DONE
            self._body = text
            self._push()
            if self._manager is not None:
                self._manager.finish_toast(self._msg_id)

    def cancel(self) -> None:
        """取消（录音过短等）：立即关闭尚未完成的状态 Toast"""
        with self._lock:
            if self._state in (self.IDLE, self.DONE):
                return
            self._close_locked()

    def close(self) -> None:
        """立即关闭状态 Toast（无论处于什么状态）"""
        with self._lock:
            self._close_locked()
