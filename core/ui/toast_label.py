"""
Toast Label 窗口模块

基于 Label 组件的浮动消息窗口，适合普通提示消息。
"""
import logging
import tkinter as tk
from tkinter import font
from typing import Optional, Callable, Union

from .toast_base import (
    ToastWindowBase,
    add_zero_width_for_chinese,
)
from .toast_constants import (
    DEFAULT_FONT_FAMILY,
    DEFAULT_PADDING_X,
    DEFAULT_PADDING_Y,
    MIN_WINDOW_HEIGHT,
    LABEL_HEIGHT_PADDING,
)
from .toast_logger import get_toast_logger

# 配置日志（智能检测主程序配置）
logger = get_toast_logger(__name__)


class ToastWindowLabel(ToastWindowBase):
    """基于 Label 组件的浮动消息窗口
    
    适合普通提示消息，支持简单的文本更新。
    
    Features:
        - 简单高效的文本显示
        - 自动换行（使用 wraplength）
        - 支持 Markdown 渲染
    """

    def __init__(
        self,
        parent_root: tk.Tk,
        text: str,
        font_size: int = 14,
        font_family: str = '',
        bg: str = '#075077',
        fg: str = 'white',
        duration: int = 3000,
        initial_width: Union[float, int] = 400,
        initial_height: int = 0,
        streaming: bool = False,
        stop_callback: Optional[Callable[[], None]] = None,
        markdown: bool = False,
        editable: bool = False,
        alpha: float = 1.0,
        auto_width: bool = False,
        anchor: str = 'center',
        anchor_rect: Optional[tuple] = None,
        corner_radius: int = 0,
        pause_on_hover: bool = True
    ) -> None:
        """创建基于 Label 组件的浮动消息窗口

        Args:
            parent_root: 父窗口（Tk 主窗口）
            text: 初始文本内容
            font_size: 字体大小（像素）
            font_family: 字体名称，空字符串使用默认字体
            bg: 背景颜色
            fg: 前景色（文字颜色）
            duration: 自动关闭时长（毫秒）
            initial_width: 初始宽度，0-1 为屏幕比例，>1 为像素值（auto_width=True 时作为最大宽度）
            initial_height: 初始高度，0 表示自动计算
            streaming: 是否为流式输出模式
            stop_callback: 窗口关闭时的回调函数
            markdown: 是否启用 Markdown 渲染
            editable: Markdown 渲染后是否允许编辑
            alpha: 窗口不透明度（0-1，1 为不透明）
            auto_width: 是否按内容自适应宽度
            anchor: 初始定位方式：'center' 屏幕中央，'caret' 输入光标附近
            anchor_rect: 输入光标的屏幕矩形 (left, top, right, bottom)
            corner_radius: 圆角半径（像素，0 为直角）
            pause_on_hover: 鼠标悬停时是否暂停自动关闭
        """
        # 初始化基类
        super().__init__(
            parent_root, text, font_size, font_family, bg, fg,
            duration, initial_width, initial_height, streaming,
            stop_callback, markdown, editable,
            alpha=alpha, auto_width=auto_width, anchor=anchor,
            anchor_rect=anchor_rect, corner_radius=corner_radius,
            pause_on_hover=pause_on_hover
        )

        # 计算实际宽度
        actual_width = self._calculate_actual_width()

        # 用于增量插入
        self.last_char_count = 0

        # 处理文本：在中文字符后添加零宽空格
        processed_text = add_zero_width_for_chinese(text) if text else text

        # 如果未指定字体，使用默认字体
        font_name = font_family if font_family else DEFAULT_FONT_FAMILY
        self._measure_font = font.Font(family=font_name, size=font_size)

        # 创建文字标签
        self.label = tk.Label(
            self.window,
            text=processed_text,
            font=(font_name, font_size),
            fg=fg,
            bg=bg,
            justify=tk.LEFT,
            wraplength=actual_width - (DEFAULT_PADDING_X * 2),
            anchor='nw'
        )

        # 使用 fill=BOTH 和 expand=True 填充窗口
        self.label.pack(
            side=tk.TOP,
            fill=tk.BOTH,
            expand=True,
            padx=DEFAULT_PADDING_X,
            pady=DEFAULT_PADDING_Y
        )

        # 初始化字符计数
        if text:
            self.last_char_count = len(text)

        # 强制更新布局
        self.window.update_idletasks()

        # 设置初始窗口位置
        self._set_window_position(initial=True)

        # 如果是非流式模式且启用了 Markdown，立即转换
        if not streaming and markdown:
            self.window.update()
            self._switch_to_markdown()

    def _compute_window_size(self) -> tuple:
        """根据当前文本计算窗口宽高（auto_width 时按内容自适应，上限为 initial_width）"""
        max_width = self._calculate_actual_width()

        if self.auto_width:
            lines = self.full_text.split('\n') if self.full_text else ['']
            text_width = max((self._measure_font.measure(line) for line in lines), default=0)
            window_width = int(min(max(text_width + DEFAULT_PADDING_X * 2 + 10, 96), max_width))
        else:
            window_width = max_width

        # 按最终宽度设置换行宽度后重新测量高度
        self.label.config(wraplength=max(window_width - DEFAULT_PADDING_X * 2, 40))
        self.window.update_idletasks()
        needed_h = self.label.winfo_reqheight() + LABEL_HEIGHT_PADDING

        # 如果设置了初始高度，使用较大值
        if self.initial_height > 0:
            window_height = max(self.initial_height, needed_h)
        else:
            window_height = needed_h

        # 限制最小高度
        window_height = max(window_height, MIN_WINDOW_HEIGHT)
        return window_width, window_height

    def _get_placement_area(self, screen_width: int, screen_height: int) -> tuple:
        """获取可放置区域（光标所在显示器的工作区，不含任务栏/开始按钮）；取不到时退回整个屏幕"""
        try:
            from core.tools.window_detector import get_work_area
            rect = self.anchor_rect
            if rect:
                cx = (rect[0] + rect[2]) // 2
                cy = (rect[1] + rect[3]) // 2
                area = get_work_area(cx, cy)
            else:
                area = get_work_area()
            if area:
                return area
        except Exception:
            pass
        return (0, 0, screen_width, screen_height)

    def _calc_anchor_position(self, window_width: int, window_height: int,
                              screen_width: int, screen_height: int) -> tuple:
        """根据输入光标矩形计算窗口位置

        - 取不到光标：放到工作区正中央
        - 光标偏低（位于工作区下部）或下方空间不足：显示在光标上方
        - 其余情况显示在光标下方
        - 所有方向都限制在工作区内，避免压住任务栏/开始菜单
        """
        rect = self.anchor_rect
        area_left, area_top, area_right, area_bottom = self._get_placement_area(
            screen_width, screen_height
        )
        area_width = area_right - area_left
        area_height = area_bottom - area_top

        if not rect:
            # 获取不到输入光标：放到工作区中央
            x = area_left + (area_width - window_width) // 2
            y = area_top + (area_height - window_height) // 2
            return int(x), int(y)

        left, top, right, bottom = rect
        margin = 8    # 距工作区边缘留白
        gap = 12      # 距光标间距

        x = left
        if x + window_width > area_right - margin:
            x = area_right - window_width - margin
        x = max(area_left + margin, x)

        # 光标位置偏低（位于工作区下部 1/4）时优先放到上方，避免贴近/压住任务栏、开始菜单
        low_threshold = area_top + area_height * 0.75
        place_above = bottom > low_threshold
        if not place_above:
            y = bottom + gap
            if y + window_height > area_bottom - margin:
                place_above = True
        if place_above:
            y = top - window_height - gap
            if y < area_top + margin:
                # 上方也放不下（例如光标在屏幕顶端）：退回下方并夹紧
                y = min(bottom + gap, area_bottom - window_height - margin)

        y = max(area_top + margin, min(y, area_bottom - window_height - margin))
        return int(x), int(y)

    def _set_window_position(self, initial: bool = False) -> None:
        """设置窗口位置与尺寸

        Args:
            initial: 是否为初始位置
        """
        try:
            screen_width = self.window.winfo_screenwidth()
            screen_height = self.window.winfo_screenheight()

            window_width, window_height = self._compute_window_size()

            if self.anchor == 'caret':
                # 跟随输入光标位置（每次尺寸变化都重新贴靠光标；取不到光标则居中）
                x, y = self._calc_anchor_position(
                    window_width, window_height, screen_width, screen_height
                )
            elif initial:
                # 初始位置：水平居中，顶部在屏幕中间
                x = (screen_width - window_width) // 2
                y = screen_height // 2
            else:
                # 保持当前位置，只更新大小（并夹紧在屏幕内）
                x = max(0, min(self.window.winfo_x(), screen_width - window_width))
                y = max(0, min(self.window.winfo_y(), screen_height - window_height))

            self.window.geometry(f'{window_width}x{int(window_height)}+{x}+{y}')
            # 尺寸变化后重新应用圆角（裁剪区域需要匹配新尺寸）
            self._apply_rounded_corners()
        except tk.TclError as e:
            logger.warning(f"设置窗口位置失败: {e}")

    def update_text(self, new_text: str) -> None:
        """更新文本内容
        
        Label 不支持增量插入，每次更新都会替换全部文本。
        
        Args:
            new_text: 新的完整文本内容
        """
        if not self.streaming:
            return

        # 计算新增的字符
        current_char_count = len(new_text)
        if current_char_count > self.last_char_count:
            # 保存完整文本
            self.full_text = new_text

            # 处理文本：在中文字符后添加零宽空格
            processed_text = add_zero_width_for_chinese(new_text)

            try:
                # Label 不支持增量插入，只能替换全部文本
                self.label.config(text=processed_text)

                # 强制同步布局计算
                self.window.update_idletasks()

                # 计算窗口需要的新高度
                needed_h = self.label.winfo_reqheight() + LABEL_HEIGHT_PADDING
                current_h = self.window.winfo_height()
                current_w = self.window.winfo_width()

                # 如果需要增长高度
                if needed_h > current_h:
                    curr_x = self.window.winfo_x()
                    curr_y = self.window.winfo_y()
                    self.window.geometry(f"{current_w}x{int(needed_h)}+{curr_x}+{curr_y}")

                # 内容变化后刷新圆角分层外壳画面
                self._apply_rounded_corners()
                self.last_char_count = current_char_count
            except tk.TclError:
                # 窗口已被销毁
                self.streaming = False

    def replace_text(self, new_text: str) -> None:
        """整段替换文本内容（可增可减），并自适应窗口高度

        Args:
            new_text: 新的完整文本内容
        """
        try:
            if not self.window.winfo_exists():
                self.streaming = False
                return
        except tk.TclError:
            self.streaming = False
            return

        self.full_text = new_text
        processed_text = add_zero_width_for_chinese(new_text) if new_text else new_text
        try:
            self.label.config(text=processed_text)
            self.last_char_count = len(new_text)
            # 重新计算尺寸与位置（auto_width 时收缩/扩展窗口，anchor='caret' 时重新贴靠光标）
            self._set_window_position(initial=False)
        except tk.TclError:
            self.streaming = False

    def _destroy_content_widget(self) -> None:
        """销毁 Label 组件"""
        if hasattr(self, 'label'):
            try:
                self.label.destroy()
            except tk.TclError:
                pass
