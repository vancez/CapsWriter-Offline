# coding: utf-8
"""
音频录制模块

提供 AudioRecorder 类用于管理录音会话，包括开始录音、
发送音频数据到服务端、结束录音等功能。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING, Optional

import numpy as np
import websockets

from rich.markup import escape as rich_escape
from config_client import ClientConfig as Config
from core.client.state import console
from core.client.audio.file_manager import AudioFileManager
from core.client.connection import WebSocketManager
from core.protocol import AudioMessage
from core.transport import AUDIO_FORMAT_PCM_S16LE, float32_to_pcm16_bytes
from core.tools.audio_mute import mute_other_audio, restore_other_audio
from core.tools.input_context import InputBoxContext, capture_input_context_async
from . import logger

if TYPE_CHECKING:
    from core.client.state import ClientState
    from core.client.app import CapsWriterClient

# 日志记录器


class AudioRecorder:
    """
    音频录制器
    
    管理一次完整的录音会话，包括：
    - 从音频流接收数据
    - 可选地保存到本地文件
    - 将音频数据发送到识别服务端
    """
    
    def __init__(self, app: CapsWriterClient):
        """
        初始化录制器
        
        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self.task_id: Optional[str] = None
        self._file_manager: Optional[AudioFileManager] = None
        self._start_time: float = 0.0
        self._duration: float = 0.0
        self._cache: list = []
        self._listening_shown: bool = False   # 本次录音是否已显示“正在聆听”状态 Toast
        self._muted: bool = False             # 本次聆听是否已静音其他软件的声音
        self._ctx_task: Optional[asyncio.Task] = None
        self._input_ctx: Optional[InputBoxContext] = None
        self._session_context: str = Config.context
        self._context_ready: bool = False

    def _start_context_capture(self) -> None:
        """按下录音键时立即异步采集焦点输入框内容与光标（与 0.3s 阈值并行，零感知延迟）"""
        need_text = bool(getattr(Config, 'auto_input_context', True))
        need_caret = bool(getattr(Config, 'status_toast', False))
        if not need_text and not need_caret:
            return

        max_before = max(int(getattr(Config, 'auto_input_context_before', 150)), 400)
        max_selected = max(int(getattr(Config, 'auto_input_context_selected', 100)), 400)
        max_after = max(int(getattr(Config, 'auto_input_context_after', 100)), 300)
        blacklist = getattr(Config, 'auto_input_context_blacklist', None)

        self._ctx_task = asyncio.create_task(
            capture_input_context_async(
                need_caret=need_caret,
                need_text=need_text,
                max_before=max_before,
                max_selected=max_selected,
                max_after=max_after,
                blacklist=blacklist,
                timeout=0.15,
            )
        )

    @staticmethod
    def _merge_asr_context(manual_context: str, input_ctx: Optional[InputBoxContext]) -> str:
        """合并手动上下文与本次焦点输入框上下文（不修改 Config.context）"""
        manual = (manual_context or '').strip()
        if not getattr(Config, 'auto_input_context', True) or input_ctx is None:
            return manual

        auto_part = input_ctx.format_for_asr(
            max_before=int(getattr(Config, 'auto_input_context_before', 150)),
            max_selected=int(getattr(Config, 'auto_input_context_selected', 100)),
            max_after=int(getattr(Config, 'auto_input_context_after', 100)),
        )
        if not auto_part:
            return manual
        if manual:
            return f'{manual}\n{auto_part}'
        return auto_part

    async def _ensure_session_context(self) -> None:
        """确保本次录音会话的输入框快照与合并上下文已就绪"""
        if self._context_ready:
            return
        self._context_ready = True

        snapshot: Optional[InputBoxContext] = None
        if self._ctx_task is not None:
            try:
                snapshot = await asyncio.wait_for(self._ctx_task, timeout=0.18)
            except Exception as e:
                logger.debug(f"异步采集输入框上下文未完成: {e}")
                if not self._ctx_task.done():
                    self._ctx_task.cancel()
            finally:
                self._ctx_task = None

        # Chromium 首次唤醒无障碍树时第一次查询可能返回空；经过 0.3s 阈值后再补采一次
        need_text = bool(getattr(Config, 'auto_input_context', True))
        need_caret = bool(getattr(Config, 'status_toast', False))
        if (need_caret or need_text) and (
            snapshot is None
            or (need_caret and snapshot.caret_rect is None and not snapshot.has_text)
        ):
            try:
                max_before = max(int(getattr(Config, 'auto_input_context_before', 150)), 400)
                max_selected = max(int(getattr(Config, 'auto_input_context_selected', 100)), 400)
                max_after = max(int(getattr(Config, 'auto_input_context_after', 100)), 300)
                blacklist = getattr(Config, 'auto_input_context_blacklist', None)
                retry_ctx = await asyncio.wait_for(
                    capture_input_context_async(
                        need_caret=need_caret,
                        need_text=need_text,
                        max_before=max_before,
                        max_selected=max_selected,
                        max_after=max_after,
                        blacklist=blacklist,
                        timeout=0.12,
                    ),
                    timeout=0.15,
                )
                if retry_ctx and (retry_ctx.caret_rect or retry_ctx.has_text):
                    snapshot = retry_ctx
            except Exception as e:
                logger.debug(f"补采输入框上下文失败: {e}")

        self._input_ctx = snapshot
        self._session_context = self._merge_asr_context(Config.context, snapshot)
        if snapshot is not None:
            self.state.register_input_context(self.task_id, snapshot)
            if snapshot.has_text:
                logger.info(
                    f"已采集输入框上下文 [source={snapshot.source}, proc={snapshot.process_name}, "
                    f"cursor={snapshot.cursor_start}..{snapshot.cursor_end}, caret={snapshot.caret_rect}]\n"
                    f"  光标前({len(snapshot.text_before)}): {snapshot.text_before!r}\n"
                    f"  选中({len(snapshot.selected_text)}): {snapshot.selected_text!r}\n"
                    f"  光标后({len(snapshot.text_after)}): {snapshot.text_after!r}"
                )
            else:
                logger.debug(
                    f"未采集到输入框文本 [editable={snapshot.is_editable}, source={snapshot.source}, "
                    f"proc={snapshot.process_name}, caret={snapshot.caret_rect}]"
                )
        if self._session_context:
            logger.info(f"发送给 ASR 的上下文:\n{self._session_context}")

    def _start_mute(self) -> None:
        """聆听开始：按配置静音其他软件的声音"""
        if self._muted or not getattr(Config, 'mute_other_audio', False):
            return
        try:
            if mute_other_audio():
                self._muted = True
        except Exception as e:
            logger.debug(f"静音其他软件声音失败: {e}")

    def _stop_mute(self) -> None:
        """停止聆听：恢复被静音的其他软件声音"""
        if not self._muted:
            return
        self._muted = False
        try:
            restore_other_audio()
        except Exception as e:
            logger.debug(f"恢复其他软件声音失败: {e}")

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def _ws_manager(self) -> WebSocketManager:
        """快捷访问桥接到 app.ws"""
        return self.app.ws
    
    async def _send_message(self, message: AudioMessage) -> None:
        """发送消息到服务端"""
        if not self._ws_manager.is_connected:
            if message.is_final:
                self.state.pop_audio_file(message.task_id)
                console.print('    服务端未连接，无法发送\n')
                logger.warning("服务端未连接，无法发送音频数据")
            return
        
        # 使用 WebSocketManager 发送协议消息
        success = await self._ws_manager.send(message)
        if not success and message.is_final:
            self.state.pop_audio_file(message.task_id)
            # 具体错误日志由 WebSocketManager 记录
    
    async def record_and_send(self) -> None:
        """
        录音并发送数据

        从队列中读取音频数据，保存到文件（如果启用），
        并发送到服务端进行识别。
        """
        try:
            self._stop_mute()
            # 生成唯一任务 ID
            self.task_id = str(uuid.uuid1())
            logger.debug(f"创建录音任务，任务ID: {self.task_id}")

            self._start_time = 0.0
            self._duration = 0.0
            self._cache = []
            self._listening_shown = False
            self._ctx_task = None
            self._input_ctx = None
            self._session_context = Config.context
            self._context_ready = False
            
            # 音频文件管理
            file_path = None
            if Config.save_audio:
                self._file_manager = AudioFileManager()
            
            # 从队列读取数据
            while task := await self.state.queue_in.get():
                self.state.queue_in.task_done()
                
                if task['type'] == 'begin':
                    self._start_time = task['time']
                    logger.debug(f"录音开始，时间戳: {self._start_time}")
                    self._start_context_capture()
                    
                elif task['type'] == 'data':
                    # 在阈值之前积攒音频数据
                    if task['time'] - self._start_time < Config.threshold:
                        self._cache.append(task['data'])
                        continue

                    # 超过阈值，收集本次会话的输入框快照与合并上下文
                    await self._ensure_session_context()
                    
                    # 创建音频文件
                    if Config.save_audio and self._file_manager and file_path is None:
                        file_path, _ = self._file_manager.create(
                            task['data'].shape[1],
                            self._start_time
                        )
                        self.state.register_audio_file(self.task_id, file_path)
                        logger.debug(f"创建音频文件: {file_path}")
                    
                    # 获取音频数据
                    if self._cache:
                        data = np.concatenate(self._cache)
                        self._cache.clear()
                    else:
                        data = task['data']
                    
                    # 保存音频至本地文件
                    self._duration += len(data) / 48000
                    if Config.save_audio and self._file_manager:
                        self._file_manager.write(data)
                    
                    # 发送音频数据用于识别（降采样至 16kHz 单声道并转为 int16 PCM 二进制帧）
                    message = AudioMessage(
                        task_id=self.task_id,
                        source='mic',
                        data='',
                        audio_bytes=float32_to_pcm16_bytes(np.mean(data[::3], axis=1)),
                        audio_format=AUDIO_FORMAT_PCM_S16LE,
                        is_final=False,
                        time_start=self._start_time,
                        seg_duration=Config.mic_seg_duration,
                        seg_overlap=Config.mic_seg_overlap,
                        context=self._session_context,
                        language=Config.language,
                        partial=Config.status_toast,
                    )
                    asyncio.create_task(self._send_message(message))

                    # 首个音频块发出后，显示“正在聆听”输入状态 Toast（复用本次已采样的光标矩形）
                    if not self._listening_shown:
                        self._listening_shown = True
                        # 真正进入聆听状态时静音其他软件的声音（松开按键或取消时恢复）
                        self._start_mute()
                        if self._ws_manager.is_connected:
                            caret_rect = self._input_ctx.caret_rect if self._input_ctx else None
                            self.app.status_toast.start_listening(anchor_rect=caret_rect)

                elif task['type'] == 'finish':
                    self._stop_mute()
                    await self._ensure_session_context()

                    # 如果有缓存的数据未发送，先发送缓存
                    if self._cache:
                        data = np.concatenate(self._cache)
                        self._cache.clear()
                        
                        self._duration += len(data) / 48000
                        if Config.save_audio and self._file_manager:
                            self._file_manager.write(data)

                        message = AudioMessage(
                            task_id=self.task_id,
                            source='mic',
                            data='',
                            audio_bytes=float32_to_pcm16_bytes(np.mean(data[::3], axis=1)),
                            audio_format=AUDIO_FORMAT_PCM_S16LE,
                            is_final=False,
                            time_start=self._start_time,
                            seg_duration=Config.mic_seg_duration,
                            seg_overlap=Config.mic_seg_overlap,
                            context=self._session_context,
                            language=Config.language,
                            partial=Config.status_toast,
                        )
                        asyncio.create_task(self._send_message(message))

                    # 完成写入本地文件
                    if Config.save_audio and self._file_manager:
                        self._file_manager.finish()
                        logger.debug("完成音频文件写入")
                    
                    console.print(f'任务标识：{self.task_id}')
                    console.print(f'    录音时长：{self._duration:.2f}s')
                    if self._session_context:
                        src_tag = ''
                        if self._input_ctx and self._input_ctx.has_text:
                            proc = self._input_ctx.process_name or 'unknown'
                            src_tag = f' [{self._input_ctx.source}/{proc}]'
                        console.print(
                            f'    读取上下文{rich_escape(src_tag)}：[dim]{rich_escape(self._session_context)}[/dim]'
                        )
                    logger.info(f"录音任务完成，任务ID: {self.task_id}, 时长: {self._duration:.2f}s")
                    
                    # 告诉服务端音频片段结束了
                    message = AudioMessage(
                        task_id=self.task_id,
                        source='mic',
                        data='',
                        audio_bytes=b'',
                        audio_format=AUDIO_FORMAT_PCM_S16LE,
                        is_final=True,
                        time_start=self._start_time,
                        seg_duration=Config.mic_seg_duration,
                        seg_overlap=Config.mic_seg_overlap,
                        context=self._session_context,
                        language=Config.language,
                    )
                    asyncio.create_task(self._send_message(message))
                    break

        except asyncio.CancelledError:
            self._stop_mute()
            if self._ctx_task is not None and not self._ctx_task.done():
                self._ctx_task.cancel()
            self._ctx_task = None
            self.state.pop_input_context(self.task_id)
            # 录音被取消（短按时间过短 / 单击模式超时取消）。
            # 此时本会话的 begin 以及阈值前积攒的 data 可能还残留在全局
            # queue_in 中，而该队列由所有录音会话共用。若不清理，下一次
            # record_and_send() 会读到带旧 task_id 语义的脏数据，导致
            # 「前文丢失 / 旧结果混入」的串线问题。
            drained = 0
            while True:
                try:
                    self.state.queue_in.get_nowait()
                    self.state.queue_in.task_done()
                    drained += 1
                except asyncio.QueueEmpty:
                    break
            logger.debug(
                f"录音任务被取消，已排空队列残留 {drained} 条，任务ID: {self.task_id}"
            )
            raise

        except Exception as e:
            self._stop_mute()
            logger.error(f"录音任务错误: {e}", exc_info=True)
    
    def get_file_manager(self) -> Optional[AudioFileManager]:
        """获取当前的文件管理器"""
        return self._file_manager
