# coding: utf-8
"""
系统音频静音工具（Windows）

在听写（正在聆听）期间静音系统默认播放设备，避免背景音乐、视频等声音
影响识别；聆听结束后恢复原有的静音状态（原本就是静音则保持静音）。

基于 Windows Core Audio (WASAPI) COM 接口，直接使用 ctypes 调用，无需额外依赖。
"""
from __future__ import annotations

import ctypes
import platform
import threading
import uuid
from typing import Optional

from core.logger import get_logger

logger = get_logger('client')

_WINDOWS = platform.system() == 'Windows'

# ==================== Core Audio 常量 ====================

_CLSID_MMDeviceEnumerator = 'bcde0395-e52f-467c-8e3d-c4579291692e'
_IID_IMMDeviceEnumerator = 'a95664d2-9614-4f35-a746-de8db63617e6'
_IID_IAudioEndpointVolume = '5cdf2c82-841e-4546-9722-0cf74078229a'

_CLSCTX_ALL = 23        # INPROC_SERVER | INPROC_HANDLER | LOCAL_SERVER | REMOTE_SERVER
_EDATAFLOW_RENDER = 0   # 播放设备
_EROLE_CONSOLE = 0      # 默认播放设备（媒体/系统声音）

_RPC_E_CHANGED_MODE = 0x80010106


class _GUID(ctypes.Structure):
    _fields_ = [('data', ctypes.c_ubyte * 16)]


def _make_guid(guid_str: str) -> _GUID:
    """由标准 GUID 字符串构造内存布局一致的 ctypes 结构"""
    return _GUID.from_buffer_copy(uuid.UUID(guid_str).bytes_le)


def _method(ptr, index: int, restype, *argtypes):
    """获取 COM 对象虚表第 index 个方法的可调用对象（x64/x86 均使用 stdcall 约定）"""
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])


def _check_hr(hr: int, op: str) -> None:
    if hr < 0:
        raise OSError(f'{op} 失败: HRESULT=0x{hr & 0xFFFFFFFF:08X}')


def _release(ptr) -> None:
    """调用 IUnknown::Release"""
    if not ptr:
        return
    try:
        _method(ptr, 2, ctypes.c_ulong)(ptr)
    except Exception:
        pass


class _CoreAudioSession:
    """一次 COM 会话：进入时初始化 COM 并创建 MMDeviceEnumerator，退出时释放"""

    def __init__(self) -> None:
        self._com_initialized = False
        self._enumerator = None

    def __enter__(self) -> '_CoreAudioSession':
        if not _WINDOWS:
            raise OSError('仅支持 Windows')

        # 使用独立 WinDLL 实例，避免污染全局 ctypes.windll.ole32 的 argtypes
        # （否则会与 input_context.py 等同样调用 CoCreateInstance 的模块产生 _GUID 类型冲突）
        self._ole32 = ctypes.WinDLL('ole32')
        self._ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._ole32.CoInitializeEx.restype = ctypes.c_long
        self._ole32.CoUninitialize.argtypes = []
        self._ole32.CoUninitialize.restype = None
        self._ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._ole32.CoCreateInstance.restype = ctypes.c_long
        self._ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        self._ole32.CoTaskMemFree.restype = None

        hr = self._ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        if hr < 0 and (hr & 0xFFFFFFFF) != _RPC_E_CHANGED_MODE:
            raise OSError(f'CoInitializeEx 失败: HRESULT=0x{hr & 0xFFFFFFFF:08X}')
        # RPC_E_CHANGED_MODE 表示当前线程已用其他模式初始化过 COM，可直接使用，无需反初始化
        self._com_initialized = hr >= 0

        try:
            clsid = _make_guid(_CLSID_MMDeviceEnumerator)
            iid = _make_guid(_IID_IMMDeviceEnumerator)
            enumerator = ctypes.c_void_p()
            hr = self._ole32.CoCreateInstance(
                ctypes.byref(clsid), None, _CLSCTX_ALL,
                ctypes.byref(iid), ctypes.byref(enumerator),
            )
            _check_hr(hr, '创建 MMDeviceEnumerator')
            self._enumerator = enumerator
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._enumerator is not None:
            _release(self._enumerator)
            self._enumerator = None
        if self._com_initialized:
            try:
                self._ole32.CoUninitialize()
            except Exception:
                pass
            self._com_initialized = False

    # ---------- IMMDeviceEnumerator ----------

    def default_render_device(self):
        """获取默认播放设备（IMMDevice*）"""
        device = ctypes.c_void_p()
        fn = _method(
            self._enumerator, 4, ctypes.c_long,
            ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
        )
        hr = fn(self._enumerator, _EDATAFLOW_RENDER, _EROLE_CONSOLE, ctypes.byref(device))
        _check_hr(hr, '获取默认播放设备')
        return device

    def device_by_id(self, device_id: str):
        """按设备 ID 获取播放设备（IMMDevice*）"""
        device = ctypes.c_void_p()
        fn = _method(
            self._enumerator, 5, ctypes.c_long,
            ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p),
        )
        hr = fn(self._enumerator, device_id, ctypes.byref(device))
        _check_hr(hr, '按 ID 获取播放设备')
        return device

    # ---------- IMMDevice ----------

    def get_device_id(self, device) -> str:
        """IMMDevice::GetId"""
        raw = ctypes.c_void_p()
        fn = _method(device, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        hr = fn(device, ctypes.byref(raw))
        _check_hr(hr, '获取播放设备 ID')
        try:
            return ctypes.wstring_at(raw.value) if raw.value else ''
        finally:
            if raw.value:
                self._ole32.CoTaskMemFree(raw)

    def activate_endpoint_volume(self, device):
        """IMMDevice::Activate 获取 IAudioEndpointVolume*"""
        volume = ctypes.c_void_p()
        iid = _make_guid(_IID_IAudioEndpointVolume)
        fn = _method(
            device, 3, ctypes.c_long,
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = fn(device, ctypes.byref(iid), _CLSCTX_ALL, None, ctypes.byref(volume))
        _check_hr(hr, '获取音量控制接口')
        return volume

    # ---------- IAudioEndpointVolume ----------

    @staticmethod
    def get_mute(volume) -> bool:
        """IAudioEndpointVolume::GetMute"""
        muted = ctypes.c_int()
        fn = _method(volume, 15, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
        hr = fn(volume, ctypes.byref(muted))
        _check_hr(hr, '读取静音状态')
        return bool(muted.value)

    @staticmethod
    def set_mute(volume, muted: bool) -> None:
        """IAudioEndpointVolume::SetMute"""
        fn = _method(volume, 14, ctypes.c_long, ctypes.c_int, ctypes.c_void_p)
        hr = fn(volume, 1 if muted else 0, None)
        _check_hr(hr, '设置静音状态')


# ==================== 对外接口（引用计数，支持嵌套） ====================

_lock = threading.Lock()
_mute_refcount = 0
# 保存静音前的状态：(设备ID, 原本是否已静音)
_saved_state: Optional[tuple[str, bool]] = None


def _restore_state(saved: tuple[str, bool]) -> None:
    """恢复指定设备原本的静音状态（优先按 ID 恢复，设备不存在时回退到默认播放设备）"""
    device_id, prev_muted = saved
    with _CoreAudioSession() as session:
        device = None
        try:
            device = session.device_by_id(device_id)
        except Exception:
            device = None
        if not device:
            device = session.default_render_device()
        try:
            volume = session.activate_endpoint_volume(device)
            try:
                session.set_mute(volume, prev_muted)
            finally:
                _release(volume)
        finally:
            _release(device)


def mute_other_audio() -> bool:
    """开始聆听：静音系统默认播放设备（可重复调用，引用计数配对 restore_other_audio）

    Returns:
        是否已成功静音（失败不抛异常）
    """
    global _mute_refcount, _saved_state
    if not _WINDOWS:
        return False

    with _lock:
        if _mute_refcount > 0:
            _mute_refcount += 1
            return True

        try:
            with _CoreAudioSession() as session:
                device = session.default_render_device()
                try:
                    device_id = session.get_device_id(device)
                    volume = session.activate_endpoint_volume(device)
                    try:
                        prev_muted = session.get_mute(volume)
                        session.set_mute(volume, True)
                    finally:
                        _release(volume)
                finally:
                    _release(device)
        except Exception as e:
            logger.debug(f"静音其他软件声音失败: {e}")
            return False

        _mute_refcount = 1
        _saved_state = (device_id, prev_muted)
        logger.debug(f"已静音默认播放设备（原静音状态: {prev_muted}）")
        return True


def restore_other_audio() -> None:
    """结束聆听：恢复静音前的状态（与 mute_other_audio 配对调用，多余调用无副作用）"""
    global _mute_refcount, _saved_state
    if not _WINDOWS:
        return

    with _lock:
        if _mute_refcount <= 0:
            return
        _mute_refcount -= 1
        if _mute_refcount > 0:
            return

        saved = _saved_state
        _saved_state = None
        if saved is None:
            return

        try:
            _restore_state(saved)
            logger.debug(f"已恢复默认播放设备静音状态（原静音状态: {saved[1]}）")
        except Exception as e:
            logger.debug(f"恢复其他软件声音失败: {e}")


def restore_all_audio() -> None:
    """强制恢复系统音频原状态（退出程序时兜底调用，忽略引用计数）"""
    global _mute_refcount, _saved_state
    if not _WINDOWS:
        return

    with _lock:
        saved = _saved_state
        _mute_refcount = 0
        _saved_state = None
        if saved is None:
            return

        try:
            _restore_state(saved)
            logger.debug(f"退出时恢复默认播放设备静音状态（原静音状态: {saved[1]}）")
        except Exception as e:
            logger.debug(f"退出时恢复其他软件声音失败: {e}")
