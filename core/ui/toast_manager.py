from __future__ import annotations
"""
Toast 消息管理器模块

提供 ToastMessageManager 单例类，管理所有 Toast 窗口的生命周期。
"""
import logging
import threading
import tkinter as tk
from queue import Queue, Empty
from dataclasses import dataclass
from typing import Literal, Optional, Callable, Union, List, TYPE_CHECKING
import sys
import os

# 直接运行时，将项目根目录添加到 sys.path
if __name__ == "__main__":
    file_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(os.path.dirname(file_dir))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
    from core.ui.toast_text import ToastWindowText
    from core.ui.toast_label import ToastWindowLabel
    from core.ui.toast_constants import (
        QUEUE_POLL_INTERVAL_MS,
        DEFAULT_DURATION_MS,
        DEFAULT_INITIAL_WIDTH,
        TK_SCALING_FACTOR,
    )
    from core.ui.toast_logger import get_toast_logger
else:
    from .toast_text import ToastWindowText
    from .toast_label import ToastWindowLabel
    from .toast_constants import (
        QUEUE_POLL_INTERVAL_MS,
        DEFAULT_DURATION_MS,
        DEFAULT_INITIAL_WIDTH,
        TK_SCALING_FACTOR,
    )
    from .toast_logger import get_toast_logger

# 用于类型注解的前向引用
if TYPE_CHECKING:
    from .toast_base import ToastWindowBase


# 配置日志（智能检测主程序配置）
logger = get_toast_logger(__name__)


# ============================================================
# 焦点保护工具
# ============================================================

def _window_pid(hwnd: int) -> int:
    """获取窗口所属进程 ID"""
    try:
        import ctypes
        pid = ctypes.c_ulong()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value
    except Exception:
        return 0


def _get_foreign_foreground_hwnd() -> int:
    """返回当前前台窗口 HWND；若属于本进程或获取失败则返回 0"""
    try:
        import ctypes
        import os
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if hwnd and _window_pid(hwnd) != os.getpid():
            return int(hwnd)
    except Exception:
        pass
    return 0


# ============================================================
# 数据类
# ============================================================

@dataclass
class ToastMessage:
    """Toast 消息配置数据类

    Attributes:
        text: 消息文本内容
        font_size: 字体大小（像素）
        font_family: 字体名称，空字符串使用系统默认
        bg: 背景颜色（十六进制或颜色名）
        fg: 前景色（文字颜色）
        duration: 显示时长（毫秒）
        initial_width: 初始宽度，0-1 为屏幕比例，>1 为像素值
        initial_height: 初始高度，0 表示自动计算
        streaming: 是否为流式模式
        window_type: 窗口类型 ('text' 或 'label')
        stop_callback: 窗口关闭时的回调函数
        markdown: 是否启用 Markdown 渲染
        editable: Markdown 渲染后是否允许编辑
        alpha: 窗口不透明度（0-1，1 为不透明）
        auto_width: 是否按内容自适应宽度（initial_width 作为最大宽度）
        anchor: 初始定位方式：'center' 屏幕中央，'caret' 输入光标附近
        anchor_rect: 预先读取的输入光标屏幕矩形 (left, top, right, bottom)，anchor='caret' 时使用
        corner_radius: 圆角半径（像素，0 为直角）
        pause_on_hover: 鼠标悬停时是否暂停自动关闭
    """
    text: str
    font_size: int = 14
    font_family: str = ''
    bg: str = '#075077'
    fg: str = 'white'
    duration: int = DEFAULT_DURATION_MS
    initial_width: Union[float, int] = DEFAULT_INITIAL_WIDTH
    initial_height: int = 0
    streaming: bool = False
    window_type: Literal['text', 'label'] = 'text'
    stop_callback: Optional[Callable[[], None]] = None
    markdown: bool = False
    editable: bool = False  # Markdown 渲染后是否允许编辑
    alpha: float = 1.0  # 窗口不透明度（0-1，1 为不透明）
    auto_width: bool = False  # 是否按内容自适应宽度
    anchor: str = 'center'  # 初始定位方式：'center' 屏幕中央，'caret' 输入光标附近
    anchor_rect: Optional[tuple] = None  # 预先读取的输入光标屏幕矩形 (left, top, right, bottom)
    corner_radius: int = 0  # 圆角半径（像素，0 为直角）
    pause_on_hover: bool = True  # 鼠标悬停时是否暂停自动关闭


# ============================================================
# Toast 消息管理器
# ============================================================

class ToastMessageManager:
    """Toast 消息管理器（单例模式）

    在独立的线程中运行 Tkinter 主循环，管理所有 Toast 窗口的生命周期。

    Features:
        - 单例模式，确保只有一个 Tkinter 主循环
        - 消息队列，支持并发添加消息
        - 活动窗口跟踪，支持流式输出更新
        - UUID 消息标识，精确匹配和操作
    """

    _instance: Optional[ToastMessageManager] = None
    _lock = threading.Lock()

    def __new__(cls) -> ToastMessageManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return

        self._initialized = True
        self.message_queue: Queue[ToastMessage] = Queue()
        # 更新/完成/关闭等操作命令队列（统一在 Tk 线程中执行，避免跨线程操作控件）
        self._command_queue: Queue[tuple] = Queue()
        # 文本整段替换请求（高频调用时只保留最新文本，由 Tk 线程轮询应用）
        self._replace_texts: dict = {}
        self._pending_lock = threading.Lock()
        self.is_running = False
        self.active_windows: List = []  # 运行时类型，避免循环导入
        self.root: Optional[tk.Tk] = None

        # 最近一次的外部前台窗口：Tk 窗口弹出可能抢走焦点，需把焦点还给它
        self._foreign_foreground_hwnd: int = _get_foreign_foreground_hwnd()

        # 在子线程中启动 Tkinter
        self.manager_thread = threading.Thread(
            target=self._run_manager,
            daemon=True,
            name="ToastManagerThread"
        )
        self.manager_thread.start()

    def _enforce_tk_scaling(self) -> None:
        """确保 Tk 缩放保持设定值

        系统显示变更（锁屏/灭屏唤醒、分辨率或缩放调整、显示器插拔等）后，
        Tk 会把 tk scaling 重置为系统 DPI 对应的默认值（例如 200% 缩放下为 2.667），
        导致之后新建的 Toast 字体与窗口明显变大。这里在每次轮询时检测并重新应用。
        """
        if self.root is None:
            return
        try:
            current = float(self.root.tk.call('tk', 'scaling'))
            # 设置后的回读值因像素换算有微小误差，留 0.05 容差
            if abs(current - TK_SCALING_FACTOR) > 0.05:
                self.root.tk.call('tk', 'scaling', TK_SCALING_FACTOR)
                logger.debug(f"Tk 缩放被重置为 {current:.3f}，已重新设为 {TK_SCALING_FACTOR}")
        except Exception as e:
            logger.debug(f"校准 Tk 缩放失败: {e}")

    def _run_manager(self) -> None:
        """在子线程中运行 Tkinter 主循环"""
        # 创建隐藏的主窗口
        self.root = tk.Tk()
        self.root.withdraw()
        self._enforce_tk_scaling()

        # 设置窗口关闭时的行为
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # 刚创建的隐藏根窗口也可能短暂激活，启动焦点看门狗
        self.root.after(30, lambda: self._restore_focus_soon(600))

        # 开始处理队列
        self.is_running = True
        self._process_queue()

        # 启动 Tkinter 主循环
        self.root.mainloop()

    def _restore_focus_soon(self, remaining_ms: int = 600) -> None:
        """窗口映射后的短时间内把焦点还给外部前台窗口，防止 Toast 抢走输入焦点

        Tk 顶层窗口在真正映射时才会激活窗口，可能发生在创建之后的事件循环中，
        因此需要在创建后持续检查一小段时间。只在本进程窗口持有焦点时才恢复，
        不会干扰用户主动切换到其他窗口。
        """
        target = self._foreign_foreground_hwnd
        if target:
            try:
                import ctypes
                import os
                user32 = ctypes.windll.user32
                cur = user32.GetForegroundWindow()
                if cur and cur != target and _window_pid(cur) == os.getpid():
                    user32.SetForegroundWindow(target)
            except Exception:
                pass
        if remaining_ms > 0 and self.root is not None:
            try:
                self.root.after(30, lambda: self._restore_focus_soon(remaining_ms - 30))
            except Exception:
                pass

    def _on_close(self) -> None:
        """关闭所有窗口并退出"""
        self.is_running = False

        for window in self.active_windows[:]:
            try:
                window.window.destroy()
            except tk.TclError:
                pass

        self.active_windows.clear()

        if self.root:
            self.root.quit()

    def _process_queue(self) -> None:
        """处理队列中的消息与更新命令"""
        try:
            # 显示变更后 Tk 会重置缩放，先校准回设定值再处理窗口
            self._enforce_tk_scaling()

            # 记录外部前台窗口（外部窗口获得焦点时更新，供焦点恢复和光标定位使用）
            fg = _get_foreign_foreground_hwnd()
            if fg:
                self._foreign_foreground_hwnd = fg

            # 1. 处理新增消息
            while True:
                try:
                    msg = self.message_queue.get_nowait()
                except Empty:
                    break
                self._create_window(msg)

            # 2. 应用文本整段替换（每个窗口只取最新文本）
            with self._pending_lock:
                pending = self._replace_texts
                self._replace_texts = {}
            for msg_id, new_text in pending.items():
                window = self._find_window(msg_id)
                if window is not None:
                    try:
                        window.replace_text(new_text)
                    except Exception as e:
                        logger.warning(f"替换 Toast 文本时出错: {e}")
                else:
                    # 窗口可能尚未创建，放回待下一轮再应用（若已有更新值则保留更新值）
                    with self._pending_lock:
                        self._replace_texts.setdefault(msg_id, new_text)

            # 3. 处理更新/完成/关闭命令
            while True:
                try:
                    cmd = self._command_queue.get_nowait()
                except Empty:
                    break
                self._apply_command(cmd)

            # 清理已销毁的窗口
            self.active_windows = [
                w for w in self.active_windows
                if self._window_exists(w)
            ]

        except Exception as e:
            logger.warning(f"处理队列消息时出错: {e}")

        # 继续处理队列
        if self.is_running and self.root:
            self.root.after(QUEUE_POLL_INTERVAL_MS, self._process_queue)

    def _create_window(self, msg: ToastMessage) -> None:
        """根据 ToastMessage 创建窗口并登记到活动窗口列表"""
        msg_id = getattr(msg, '_id', 'unknown')

        # 刷新外部前台窗口记录
        fg = _get_foreign_foreground_hwnd()
        if fg:
            self._foreign_foreground_hwnd = fg

        # 输入光标附近定位：使用调用方在窗口创建前预先读取的光标矩形（为 None 时由窗口居中显示）
        anchor_rect = msg.anchor_rect if msg.anchor == 'caret' else None

        # 根据 window_type 选择窗口类
        WindowClass = ToastWindowLabel if msg.window_type == 'label' else ToastWindowText

        toast_window = WindowClass(
            self.root,
            msg.text,
            msg.font_size,
            msg.font_family,
            msg.bg,
            msg.fg,
            msg.duration,
            msg.initial_width,
            msg.initial_height,
            streaming=msg.streaming,
            stop_callback=msg.stop_callback,
            markdown=msg.markdown,
            editable=msg.editable,
            alpha=msg.alpha,
            auto_width=msg.auto_width,
            anchor=msg.anchor,
            anchor_rect=anchor_rect,
            corner_radius=msg.corner_radius,
            pause_on_hover=msg.pause_on_hover
        )

        # 窗口映射后把焦点还给外部前台窗口，避免上屏输入被 Toast 抢走
        self._restore_focus_soon(600)

        # 保存消息ID到窗口对象
        toast_window._msg_id = msg_id
        self.active_windows.append(toast_window)

        # 设置窗口销毁时的回调（add='+' 保留窗口自身绑定的销毁清理）
        # 注意：子控件销毁事件也会冒泡到顶层绑定，需要按 event.widget 过滤
        toast_window.window.bind(
            '<Destroy>',
            lambda event, w=toast_window: (
                self._remove_window(w) if event.widget is w.window else None
            ),
            add='+'
        )

    def _find_window(self, msg_id: str):
        """按消息 ID 查找活动窗口"""
        for window in self.active_windows:
            if getattr(window, '_msg_id', None) == msg_id:
                return window
        return None

    def _apply_command(self, cmd: tuple) -> None:
        """在 Tk 线程中执行一条更新命令"""
        if not cmd:
            return
        action = cmd[0]
        msg_id = cmd[1]

        if action == 'close':
            with self._pending_lock:
                self._replace_texts.pop(msg_id, None)
            for window in self.active_windows[:]:
                if getattr(window, '_msg_id', None) == msg_id:
                    try:
                        window.window.destroy()
                        self.active_windows.remove(window)
                    except (tk.TclError, ValueError):
                        pass
                    return
            return

        window = self._find_window(msg_id)
        if window is None:
            logger.debug(f"未找到消息 ID: {msg_id[:8]}")
            return

        if action == 'update':
            window.update_text(cmd[2])
        elif action == 'finish':
            if window.streaming:
                window.finish()

    def _window_exists(self, window) -> bool:
        """检查窗口是否存在"""
        try:
            return window.window.winfo_exists()
        except tk.TclError:
            return False

    def _remove_window(self, window) -> None:
        """从活动窗口列表中移除窗口"""
        # 释放窗口关联的圆角分层外壳（若有）
        try:
            destroy_shell = getattr(window, '_destroy_shell', None)
            if destroy_shell:
                destroy_shell()
        except Exception:
            pass
        if window in self.active_windows:
            self.active_windows.remove(window)

    def add_message(self, msg: ToastMessage) -> Optional[str]:
        """添加 ToastMessage 对象到队列

        Args:
            msg: Toast 消息配置对象

        Returns:
            消息唯一标识符（用于后续更新、完成、关闭操作）
        """
        import uuid
        msg_id = str(uuid.uuid4())
        msg._id = msg_id  # 添加唯一标识符
        # 入队时顺手刷新外部前台窗口，供光标定位和焦点恢复使用
        fg = _get_foreign_foreground_hwnd()
        if fg:
            self._foreign_foreground_hwnd = fg
        self.message_queue.put(msg)
        return msg_id

    def update_toast(self, msg_id: str, new_text: str) -> None:
        """更新指定 ID 的 Toast 文字（流式追加，仅当文本变长时生效）

        Args:
            msg_id: 消息唯一标识符
            new_text: 新的完整文本内容
        """
        self._command_queue.put(('update', msg_id, new_text))

    def replace_toast(self, msg_id: str, new_text: str) -> None:
        """整段替换指定 ID 的 Toast 文字（可增可减，适用于状态类 Toast）

        高频调用时只会保留最新文本，在 Tk 线程下一轮轮询时应用。

        Args:
            msg_id: 消息唯一标识符
            new_text: 新的完整文本内容
        """
        with self._pending_lock:
            self._replace_texts[msg_id] = new_text

    def finish_toast(self, msg_id: str) -> None:
        """完成指定 ID 的 Toast 的流式输出

        Args:
            msg_id: 消息唯一标识符
        """
        self._command_queue.put(('finish', msg_id))

    def close_toast(self, msg_id: str) -> None:
        """关闭指定 ID 的 Toast

        Args:
            msg_id: 消息唯一标识符
        """
        self._command_queue.put(('close', msg_id))

    async def wait_for_window(self, msg_id: str, timeout: float = 1.0) -> Optional[ToastWindowBase]:
        """异步等待指定 ID 的窗口创建完成

        Args:
            msg_id: 消息唯一标识符
            timeout: 超时时间（秒）

        Returns:
            窗口对象，如果超时则返回 None
        """
        import asyncio
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < timeout:
            for window in self.active_windows:
                if getattr(window, '_msg_id', None) == msg_id:
                    return window
            await asyncio.sleep(0.01)  # 10ms 轮询间隔
        logger.warning(f"等待窗口超时: {msg_id[:8]}")
        return None
