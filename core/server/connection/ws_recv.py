# coding: utf-8
"""
WebSocket 接收处理模块

处理客户端发送的音频数据，进行分段和缓冲，提交到识别队列。
"""

import time

import websockets

from ..state import console
from ..schema import Task
from config_server import ServerConfig as Config
from core.protocol import AudioMessage
from core.constants import AudioFormat
from core.transport import (
    TransportAuthError,
    TransportCodec,
    WS_CLOSE_AUTH_FAILED,
    decode_audio_to_float32_bytes,
)
from core.tools.my_status import Status
from .. import logger


# 麦克风接收状态指示器
status_mic = Status('正在接收音频', spinner='point')


class AudioCache:
    """
    音频缓冲区

    用于缓存接收到的音频数据，直到达到分段阈值后提交处理。
    """
    def __init__(self):
        self.chunks: bytes = b''    # 音频数据缓冲
        self.offset: float = 0.0    # 当前偏移时间（秒）
        self.byte_count: int = 0    # 累计接收字节数

        # 实时中间预览节流状态
        self.partial_last_time: float = 0.0          # 上次提交预览的墙钟时间
        self.partial_last_total_bytes: int = 0       # 上次提交预览时的累计接收字节数

    @property
    def duration(self) -> float:
        """缓冲区音频时长（秒）"""
        return AudioFormat.bytes_to_seconds(len(self.chunks))

    @property
    def total_duration(self) -> float:
        """累计接收的音频总时长（秒）"""
        return AudioFormat.bytes_to_seconds(self.byte_count)

    def reset(self) -> None:
        """重置缓冲区"""
        self.chunks = b''
        self.offset = 0.0
        self.byte_count = 0
        self.partial_last_time = 0.0
        self.partial_last_total_bytes = 0


async def message_handler(websocket, msg: AudioMessage, cache: AudioCache, app) -> None:
    """
    处理客户端发送的音频消息

    根据消息中的分段参数，将音频数据分段后提交到识别队列。
    """
    queue_in = app.state.queue_in

    global status_mic
    is_start = not bool(cache.chunks)
    socket_id = str(websocket.id)

    # 麦克风首次消息 → GPU 加速
    if is_start and msg.source == 'mic' and Config.gpu_boost_enabled:
        queue_in.put(Task(
            type='cmd',
            task_id='gpu_boost',
            data=b'', offset=0, overlap=0,
            socket_id=socket_id, is_final=False,
            time_start=0, time_submit=0,
            command='gpu_boost'
        ))

    # 从消息中获取分段参数
    seg_threshold = msg.seg_duration + msg.seg_overlap * 2

    try:
        # 统一还原为 float32, 16kHz, mono 字节流（兼容 int16 二进制帧与旧版 Base64 float32）
        data = decode_audio_to_float32_bytes(msg)
        cache.chunks += data
        cache.byte_count += len(data)

        if not msg.is_final:
            # 打印状态消息
            if msg.source == 'mic':
                status_mic.start()
            if msg.source == 'file' and is_start:
                console.print('正在接收音频文件...')
                logger.info(f"开始接收音频文件，任务ID: {msg.task_id}")

            # 若缓冲已达到分段阈值，将片段作为任务提交
            segment_bytes = AudioFormat.seconds_to_bytes(msg.seg_duration + msg.seg_overlap)
            stride_bytes = AudioFormat.seconds_to_bytes(msg.seg_duration)

            while cache.duration >= seg_threshold:
                segment_data = cache.chunks[:segment_bytes]
                cache.chunks = cache.chunks[stride_bytes:]

                task = Task(
                    type=msg.source,
                    data=segment_data,
                    offset=cache.offset,
                    task_id=msg.task_id,
                    socket_id=socket_id,
                    overlap=msg.seg_overlap,
                    is_final=False,
                    time_start=msg.time_start,
                    time_submit=time.time(),
                    context=msg.context,
                    language=msg.language,
                )
                cache.offset += msg.seg_duration
                queue_in.put(task)
                # 分段切走后重置预览节流状态，让下一次预览基于新偏移尽快发出
                cache.partial_last_time = 0.0
                cache.partial_last_total_bytes = cache.byte_count
                logger.debug(
                    f"提交音频片段，任务ID: {msg.task_id}, "
                    f"偏移: {cache.offset}s, 缓冲区: {len(cache.chunks)} bytes"
                )

            # 实时中间结果预览：按间隔提交当前缓冲区快照（仅用于展示，不写入会话累积结果）
            if Config.partial_enabled and msg.partial and msg.source == 'mic':
                now = time.time()
                min_growth_bytes = AudioFormat.seconds_to_bytes(Config.partial_min_growth)
                grown_bytes = cache.byte_count - cache.partial_last_total_bytes
                if (cache.duration >= Config.partial_min_audio
                        and now - cache.partial_last_time >= Config.partial_interval
                        and grown_bytes >= min_growth_bytes):
                    partial_task = Task(
                        type=msg.source,
                        data=cache.chunks,
                        offset=cache.offset,
                        task_id=msg.task_id,
                        socket_id=socket_id,
                        overlap=msg.seg_overlap,
                        is_final=False,
                        is_partial=True,
                        time_start=msg.time_start,
                        time_submit=now,
                        context=msg.context,
                        language=msg.language,
                    )
                    queue_in.put(partial_task)
                    cache.partial_last_time = now
                    cache.partial_last_total_bytes = cache.byte_count
                    logger.debug(
                        f"提交中间预览片段，任务ID: {msg.task_id}, "
                        f"缓冲时长: {cache.duration:.2f}s"
                    )

        else:  # is_final
            # 打印状态消息
            if msg.source == 'mic':
                status_mic.stop()
            elif msg.source == 'file':
                print(f'音频文件接收完毕，时长 {cache.total_duration:.2f}s')
                logger.info(f"音频文件接收完毕，任务ID: {msg.task_id}, 时长: {cache.total_duration:.2f}s")

            # 提交最终片段
            task = Task(
                type=msg.source,
                data=cache.chunks,
                offset=cache.offset,
                task_id=msg.task_id,
                socket_id=socket_id,
                overlap=msg.seg_overlap,
                is_final=True,
                time_start=msg.time_start,
                time_submit=time.time(),
                context=msg.context,
                language=msg.language,
            )
            queue_in.put(task)
            logger.debug(f"提交最终片段，任务ID: {msg.task_id}, 数据大小: {len(cache.chunks)} bytes")

            # 重置缓冲区
            cache.reset()

    except Exception as e:
        logger.error(f"音频数据处理错误，任务ID: {msg.task_id}: {e}", exc_info=True)
        raise


async def ws_recv(websocket, app) -> None:
    """
    WebSocket 接收主函数

    处理单个客户端连接，接收音频数据并分发处理。
    """
    global status_mic

    # 登记 socket 到连接池
    state = app.state
    sockets = state.sockets
    sockets_id = state.sockets_id
    socket_id = str(websocket.id)
    sockets[socket_id] = websocket
    sockets_id.append(socket_id)
    remote = websocket.remote_address
    console.print(f'[bold green]客户端已连接: {remote[0]}:{remote[1]}[/bold green]\n')
    logger.info(f"新客户端连接: {websocket}, ID: {socket_id}")

    # 获取传输编解码器（兜底按配置创建）
    codec = state.transport
    if codec is None:
        codec = TransportCodec(getattr(Config, 'secret_key', ''))
        state.transport = codec

    # 创建音频缓冲区
    cache = AudioCache()

    # 接收并处理消息
    try:
        async for raw_message in websocket:
            # 使用传输层解包（含可选 AES-256-GCM 解密校验与旧版未加密 JSON 兼容）
            try:
                state.socket_legacy[socket_id] = isinstance(raw_message, str)
                msg = codec.unpack_audio(raw_message)
                # 处理音频数据
                await message_handler(websocket, msg, cache, app)
            except TransportAuthError as e:
                console.print(f'[bold red]拒绝客户端 {remote[0]}:{remote[1]}: {e}[/bold red]\n')
                logger.warning(f"拒绝未通过加密校验的客户端 {socket_id} ({remote[0]}:{remote[1]}): {e}")
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="Encryption/Auth mismatch")
                break
            except Exception as e:
                logger.error(f"消息解析失败: {str(e)}")
                continue

        logger.info(f"客户端正常关闭连接: {socket_id}")

    except websockets.ConnectionClosed:
        console.print("ConnectionClosed...")
        logger.warning(f"客户端连接已关闭: {socket_id}")
    except websockets.InvalidState:
        console.print("InvalidState...")
        logger.error(f"WebSocket 状态异常: {socket_id}")
    except Exception as e:
        console.print("Exception:", e)
        logger.error(f"WebSocket 接收异常，客户端ID {socket_id}: {e}", exc_info=True)
    finally:
        # 清理资源
        status_mic.stop()
        status_mic.on = False
        sockets.pop(socket_id, None)
        state.socket_legacy.pop(socket_id, None)
        if socket_id in sockets_id:
            sockets_id.remove(socket_id)

        console.print(f'[bold red]客户端已断开: {remote[0]}:{remote[1]}[/bold red]\n')

        # 注意：session 清理由 TaskHandler 在子进程中定期执行
        # （通过检查 sockets_id 判断客户端是否已断开）
        logger.debug(f"客户端资源已清理: {socket_id}")
