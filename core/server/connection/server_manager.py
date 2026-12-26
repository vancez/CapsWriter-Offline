# coding: utf-8
"""
WebSocket 管理器 (SocketManager)

负责维护 ASR 服务器的异步通讯层，包括 WebSocket Server 的生命周期管理、
心跳监控、数据发送任务的编排。
"""

import asyncio
import functools
from http import HTTPStatus
import websockets
from config_server import ServerConfig as Config
from core.transport import AUTH_ACK_HEADER, AUTH_HEADER, TransportCodec
from ..state import console
from .ws_recv import ws_recv
from .ws_send import ws_send
from .. import logger # Server module logger


def build_handshake_hooks(codec: TransportCodec):
    """构造 websockets.serve 的握手校验回调（process_request / process_response）。

    在 HTTP Upgrade 握手阶段即完成双向 HMAC 密钥校验：
    密钥不匹配或单边开启加密时，直接返回 HTTP 401 并断开连接，不进入 WebSocket 阶段。
    """
    pending_acks = {}

    def process_request(connection, request):
        auth_header = request.headers.get(AUTH_HEADER, '')
        ok, reason, ack = codec.verify_handshake_request(auth_header)
        if not ok:
            remote = getattr(connection, 'remote_address', None)
            remote_str = f"{remote[0]}:{remote[1]}" if remote else "unknown"
            console.print(f'[bold red]握手拒绝 {remote_str}: {reason}[/bold red]\n')
            logger.warning(f"握手阶段拒绝客户端 {remote_str}: {reason}")
            return connection.respond(HTTPStatus.UNAUTHORIZED, f"{reason}\n")
        if ack:
            pending_acks[connection.id] = ack
        return None

    def process_response(connection, request, response):
        ack = pending_acks.pop(connection.id, None)
        if ack and getattr(response, 'status_code', None) == 101:
            response.headers[AUTH_ACK_HEADER] = ack
        return response

    return process_request, process_response


class SocketManager:
    """
    WebSocket 网络管理器
    
    负责拉起并维护 WebSocket Server 以及识别结果的异步发送任务。
    """
    def __init__(self, app):
        self.app = app
        self._is_running = False
        self._server = None  # websockets.serve 返回的 server 对象

    def _check_port(self):
        """检查端口可用性"""
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((Config.addr, int(Config.port)))
                return True
            except socket.error:
                logger.error(f"端口冲突：{Config.addr}:{Config.port} 已被占用，请检查是否已有服务端正在运行。")
                return False

    async def start(self):
        """
        启动 WebSocket 网络服务
        """
        if self._is_running: return
        
        # 0. 启动前自检环境
        if not self._check_port():
            input("\n按回车键退出...")
            return 

        self._is_running = True

        loop = self.app.loop
        
        # 1. 优化守护线程执行器 (防止阻塞事件循环)
        from core.tools.daemon_executor import SimpleDaemonExecutor
        loop.set_default_executor(SimpleDaemonExecutor())

        # 2. 初始化传输编解码器（如配置了 secret_key，在此一次性派生密钥）
        codec = TransportCodec(getattr(Config, 'secret_key', ''))
        self.app.state.transport = codec
        if codec.enabled:
            logger.info("传输安全: 已启用 AES-256-GCM 加密与鉴权（二进制帧，无 permessage-deflate）")
        else:
            logger.info("传输安全: 未配置 secret_key（明文二进制帧，无 permessage-deflate）")

        # 3. 准备连接处理器 (注入 app 引用)
        handler = functools.partial(ws_recv, app=self.app)

        # 4. 启动服务（在 HTTP Upgrade 握手阶段即校验 secret_key）
        process_request, process_response = build_handshake_hooks(codec)
        logger.info(f"正在拉起 WebSocket 服务 (监听: {Config.addr}:{Config.port})")
        
        async with websockets.serve(
            handler,
            Config.addr,
            Config.port,
            subprotocols=["binary"],
            compression=None,  # 已采用 int16 二进制帧 + 可选 AES-GCM，禁用无效的 permessage-deflate
            process_request=process_request,
            process_response=process_response,
            max_size=None
        ) as server:
            self._server = server  # 保存 server 引用，用于外部关闭

            # 4. 进入识别结果发送循环 (作为主阻塞任务)
            logger.info("WebSocket 发送协程已就绪")
            await ws_send(self.app)
            
        self._is_running = False
        logger.info("SocketManager: WebSocket 服务已退出")

    def stop(self):
        """停止 WebSocket 网络服务"""
        # 主动关闭 WebSocket 服务器，让 ws_send 的 await 尽快返回
        if self._server:
            self._server.close()
        self._is_running = False
