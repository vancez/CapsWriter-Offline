"""
前台窗口检测器

检测当前前台活动的应用程序信息，用于兼容性配置
"""
import platform
from typing import Optional


def get_work_area(x: Optional[int] = None, y: Optional[int] = None) -> Optional[tuple]:
    """
    获取工作区矩形 (left, top, right, bottom)（不含任务栏/开始按钮区域）

    指定 (x, y) 时返回该点所在显示器的工作区，否则返回主显示器工作区。
    不可用时返回 None。
    """
    if platform.system() != 'Windows':
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32

        if x is not None and y is not None:
            try:
                class _MONITORINFO(ctypes.Structure):
                    _fields_ = [
                        ('cbSize', wintypes.DWORD),
                        ('rcMonitor', wintypes.RECT),
                        ('rcWork', wintypes.RECT),
                        ('dwFlags', wintypes.DWORD),
                    ]

                MONITOR_DEFAULTTONEAREST = 2
                user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
                user32.MonitorFromPoint.restype = wintypes.HMONITOR
                hmon = user32.MonitorFromPoint(wintypes.POINT(x, y), MONITOR_DEFAULTTONEAREST)
                if hmon:
                    info = _MONITORINFO()
                    info.cbSize = ctypes.sizeof(_MONITORINFO)
                    if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                        rc = info.rcWork
                        if rc.right > rc.left and rc.bottom > rc.top:
                            return (rc.left, rc.top, rc.right, rc.bottom)
            except Exception:
                pass

        rect = wintypes.RECT()
        SPI_GETWORKAREA = 0x0030
        if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            if rect.right > rect.left and rect.bottom > rect.top:
                return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    return None


def _get_caret_rect_win32(hwnd: int = 0) -> Optional[tuple]:
    """
    通过 Win32 GetGUIThreadInfo 获取输入光标的屏幕坐标矩形 (left, top, right, bottom)

    适用于记事本等使用标准控件的应用，取不到或数值明显异常时返回 None。
    """
    if platform.system() != 'Windows':
        return None
    try:
        import ctypes
        from ctypes import wintypes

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

        target = hwnd or user32.GetForegroundWindow()
        if not target:
            return None

        # 目标窗口不可见/最小化时，光标信息不可靠（容易得到 (0,0) 之类的无效坐标）
        if not user32.IsWindowVisible(target) or user32.IsIconic(target):
            return None

        tid = user32.GetWindowThreadProcessId(target, None)
        if not tid:
            return None
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if not user32.GetGUIThreadInfo(tid, ctypes.byref(info)):
            return None

        caret_hwnd = info.hwndCaret or info.hwndFocus
        rc = info.rcCaret
        if not caret_hwnd or rc.right <= rc.left or rc.bottom <= rc.top:
            return None

        # 光标尺寸合法性检查（避免异常控件返回离谱矩形）
        if (rc.right - rc.left) > 64 or (rc.bottom - rc.top) > 400:
            return None

        # rcCaret 为相对光标窗口客户区的坐标，转换为屏幕坐标
        p1 = wintypes.POINT(rc.left, rc.top)
        p2 = wintypes.POINT(rc.right, rc.bottom)
        user32.ClientToScreen(caret_hwnd, ctypes.byref(p1))
        user32.ClientToScreen(caret_hwnd, ctypes.byref(p2))

        # 屏幕范围校验（虚拟屏幕，兼容多显示器）
        vx = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
        vy = user32.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
        vw = user32.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
        vh = user32.GetSystemMetrics(79)   # SM_CYVIRTUALSCREEN
        if not (vx - 8 <= p1.x <= vx + vw + 8 and vy - 8 <= p1.y <= vy + vh + 8):
            return None

        # 光标应位于目标窗口范围内（放宽 50px，容忍阴影/边框误差）
        win_rect = wintypes.RECT()
        if user32.GetWindowRect(target, ctypes.byref(win_rect)):
            cx = (p1.x + p2.x) // 2
            cy = (p1.y + p2.y) // 2
            pad = 50
            if not (win_rect.left - pad <= cx <= win_rect.right + pad
                    and win_rect.top - pad <= cy <= win_rect.bottom + pad):
                return None

        return (p1.x, p1.y, p2.x, p2.y)
    except Exception:
        return None


def get_caret_rect(hwnd: int = 0) -> Optional[tuple]:
    """
    获取输入光标的屏幕坐标矩形 (left, top, right, bottom)

    先尝试 Win32 GetGUIThreadInfo（记事本等标准控件）；
    取不到时对 Chromium 内核窗口（Chrome/Edge/Electron）使用 UI Automation 读取；
    都取不到时返回 None（调用方回退到居中显示）。

    Args:
        hwnd: 目标窗口句柄；为 0 时使用当前前台窗口

    Returns:
        光标屏幕矩形 (left, top, right, bottom)，不可用时返回 None
    """
    if platform.system() != 'Windows':
        return None
    rect = _get_caret_rect_win32(hwnd)
    if rect:
        return rect
    try:
        from .uia_caret import get_caret_rect_uia
        return get_caret_rect_uia(hwnd)
    except Exception:
        return None


def get_active_window_info() -> dict:
    """
    获取当前前台窗口信息

    Returns:
        包含窗口信息的字典:
        - title: 窗口标题
        - class_name: 窗口类名
        - process_name: 进程名
        - app_name: 应用名称（推测）
    """
    system = platform.system()

    if system == 'Windows':
        return _get_windows_window_info()
    elif system == 'Darwin':  # macOS
        return _get_macos_window_info()
    elif system == 'Linux':
        return _get_linux_window_info()
    else:
        return {}


def _get_windows_window_info() -> dict:
    """Windows 平台窗口检测"""
    try:
        import win32gui
        import win32process

        hwnd = win32gui.GetForegroundWindow()

        # 获取窗口标题
        title = win32gui.GetWindowText(hwnd)

        # 获取窗口类名
        class_name = win32gui.GetClassName(hwnd)

        # 获取进程 ID 和进程名
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            import psutil
            process = psutil.Process(pid)
            process_name = process.name()
        except:
            process_name = ""

        # 推测应用名称
        app_name = _guess_app_name(title, class_name, process_name)

        return {
            'title': title,
            'class_name': class_name,
            'process_name': process_name,
            'app_name': app_name
        }
    except ImportError:
        # 如果没有安装依赖，返回空信息
        return {}
    except Exception:
        return {}


def _get_macos_window_info() -> dict:
    """macOS 平台窗口检测"""
    try:
        import subprocess
        from plistlib import loads

        # 使用 AppleScript 获取前台窗口信息
        script = '''
        tell application "System Events"
            set frontApp to name of first application process whose frontmost is true
            if frontApp contains "Safari" then
                tell application frontApp
                    if (count of windows) > 0 then
                        set windowTitle to name of front window
                    else
                        set windowTitle to ""
                    end if
                end tell
            else if frontApp contains "Terminal" then
                tell application frontApp
                    if (count of windows) > 0 then
                        set windowTitle to name of front window
                    else
                        set windowTitle to ""
                    end if
                end tell
            else
                set windowTitle to ""
            end if
        end tell
        return frontApp & "||" & windowTitle
        '''

        result = subprocess.run(
            ['osascript', '-e', script],
            capture_output=True,
            text=True
        )

        if result.returncode == 0:
            parts = result.stdout.strip().split('||')
            app_name = parts[0] if len(parts) > 0 else ""
            title = parts[1] if len(parts) > 1 else ""

            return {
                'title': title,
                'class_name': '',
                'process_name': app_name,
                'app_name': app_name
            }
    except Exception:
        pass

    return {}


def _get_linux_window_info() -> dict:
    """Linux 平台窗口检测"""
    try:
        import subprocess

        # 使用 wmctrl 获取活动窗口
        result = subprocess.run(
            ['wmctrl', '-G', '-a', ':ACTIVE:'],
            capture_output=True,
            text=True
        )

        if result.returncode == 0:
            parts = result.stdout.strip().split()
            if len(parts) >= 5:
                title = ' '.join(parts[5:])
                return {
                    'title': title,
                    'class_name': '',
                    'process_name': '',
                    'app_name': title.split()[0] if title else ''
                }
    except Exception:
        pass

    return {}


def _guess_app_name(title: str, class_name: str, process_name: str) -> str:
    """
    根据窗口信息推测应用名称

    Args:
        title: 窗口标题
        class_name: 窗口类名
        process_name: 进程名

    Returns:
        推测的应用名称
    """
    # 优先使用进程名
    if process_name:
        # 去除 .exe 后缀
        name = process_name.replace('.exe', '').lower()
        return name

    # 其次使用类名
    if class_name:
        # Windows 常见类名映射
        class_mappings = {
            'chrome': 'Chrome',
            'msedge': 'Edge',
            'firefox': 'Firefox',
            'notepad': 'Notepad',
            'notepad++': 'Notepad++',
            'vscode': 'VSCode',
            'winword': 'Word',
            'xlmain': 'Excel',
            'pptmain': 'PowerPoint',
            'wndclass_desktop_glass': 'Desktop',
        }

        class_lower = class_name.lower()
        for key, value in class_mappings.items():
            if key in class_lower:
                return value

    # 最后使用标题的第一个词
    if title:
        first_word = title.split()[0]
        return first_word

    return ''


def is_likely_editor(window_info: dict) -> bool:
    """
    判断当前窗口是否可能是编辑器

    Args:
        window_info: 窗口信息字典

    Returns:
        True 表示可能是编辑器
    """
    if not window_info:
        return True  # 默认安全起见

    title = window_info.get('title', '').lower()
    class_name = window_info.get('class_name', '').lower()
    process_name = window_info.get('process_name', '').lower()

    # 编辑器关键词
    editor_keywords = [
        'visual studio', 'vscode', 'vim', 'nano', 'emacs',
        'notepad', 'sublime', 'atom', 'intellij', 'pycharm',
        'webstorm', 'idea', 'editor'
    ]

    # 检查标题
    for keyword in editor_keywords:
        if keyword in title or keyword in class_name or keyword in process_name:
            return True

    return False


def is_likely_browser(window_info: dict) -> bool:
    """
    判断当前窗口是否可能是浏览器

    Args:
        window_info: 窗口信息字典

    Returns:
        True 表示可能是浏览器
    """
    if not window_info:
        return False

    class_name = window_info.get('class_name', '').lower()
    process_name = window_info.get('process_name', '').lower()

    browser_keywords = ['chrome', 'firefox', 'edge', 'safari', 'opera', 'brave']

    for keyword in browser_keywords:
        if keyword in class_name or keyword in process_name:
            return True

    return False
