# coding: utf-8
"""
WebSocket 连接管理模块

提供 WebSocketManager 类用于管理与服务端的 WebSocket 连接，
包括连接建立、重连、消息发送和连接状态检查。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Optional, Union
from urllib.parse import urlsplit

import websockets
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK, InvalidStatus

from config_client import ClientConfig as Config
from core.protocol import AudioMessage, RecognitionMessage
from core.transport import (
    AUTH_ACK_HEADER,
    TransportAuthError,
    TransportCodec,
    TransportError,
    WS_CLOSE_AUTH_FAILED,
)
from ..state import console
from .. import logger


if TYPE_CHECKING:
    from core.client.state import ClientState
    from ..app import CapsWriterClient


class CommunicationError(Exception):
    """通信层通用异常"""
    pass


class AuthenticationError(CommunicationError):
    """密钥/加密鉴权失败异常（不可通过重连自愈）"""
    pass


class WebSocketManager:
    """
    WebSocket 连接管理器

    负责管理与识别服务端的 WebSocket 连接，提供自动重连和
    错误处理功能。

    Attributes:
        app: 客户端 App 实例
        max_retries: 最大重试次数
    """

    def __init__(self, app: CapsWriterClient):
        """
        初始化 WebSocket 管理器

        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self._connect_fail_logged = False  # 断联后只记一次失败日志
        self.auth_failed = False           # 密钥校验失败后置 True，禁止继续重连
        self.auth_error_msg = ''
        self._codec = TransportCodec(getattr(Config, 'secret_key', ''))

    def _mark_auth_failed(self, msg: str) -> None:
        self.auth_failed = True
        self.auth_error_msg = msg
        console.print(f'[bold red]{msg}[/bold red]\n')
        logger.error(msg)

    @staticmethod
    def _get_close_code(exc: Exception) -> Optional[int]:
        rcvd = getattr(exc, 'rcvd', None)
        if rcvd is not None and getattr(rcvd, 'code', None) is not None:
            return rcvd.code
        return getattr(exc, 'code', None)

    @staticmethod
    def _resolve_proxy() -> Union[str, bool, None]:
        """解析客户端配置的代理参数。

        返回值对应 websockets.connect(proxy=...)：
        - None: 不使用代理（默认，避免本地回环被系统代理劫持）
        - True: 使用系统/环境变量代理（当配置为 'system' 或 True 时）
        - str : 指定代理 URL（支持 http/https/socks4/socks4a/socks5/socks5h）
        """
        raw = getattr(Config, 'proxy', '')
        if raw is True:
            return True
        if not raw:
            return None
        proxy_str = str(raw).strip()
        if not proxy_str:
            return None
        if proxy_str.lower() == 'system':
            return True
        return proxy_str

    @staticmethod
    def _mask_proxy_for_log(proxy: Union[str, bool, None]) -> str:
        """格式化代理信息供日志和控制台显示（隐藏认证密码）"""
        if proxy is None:
            return ''
        if proxy is True:
            return '系统代理'
        try:
            parsed = urlsplit(proxy)
            if parsed.password is not None:
                user = parsed.username or ''
                host = parsed.hostname or ''
                port = f':{parsed.port}' if parsed.port else ''
                return f'{parsed.scheme}://{user}:***@{host}{port}'
        except Exception:
            pass
        return proxy

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state
    
    @property
    def is_connected(self) -> bool:
        """检查是否已连接"""
        return self.state.is_connected
    
    async def connect(self) -> bool:
        """
        建立 WebSocket 连接

        尝试连接到配置的服务端地址，如果失败会自动重试。

        Returns:
            连接是否成功
        """
        # 密钥校验已失败时，禁止继续重连
        if self.auth_failed:
            return False

        # 如果已连接，直接返回
        if self.is_connected:
            return True

        # 清理旧连接
        if self.state.websocket is not None:
            self.state.websocket = None

        url = f"ws://{Config.addr}:{Config.port}"

        try:
            if not self._connect_fail_logged:
                logger.debug(f"正在连接服务端 {url}")

            # 每次建连刷新 codec 实例（重新生成连接级 Nonce 随机前缀，复用已缓存的派生密钥）
            codec = TransportCodec(getattr(Config, 'secret_key', ''))
            auth_headers, expected_ack = codec.build_handshake_headers()

            kwargs = dict(
                uri=url,
                subprotocols=["binary"],
                compression=None,  # 已采用 int16 二进制帧 + 可选 AES-GCM，禁用无效的 permessage-deflate 省 CPU
                max_size=None,
                max_queue=None,  # 防止文件过大时，只发送，来不及消费结果，接收队列填满导致 pause_reading
            )
            if auth_headers:
                kwargs["additional_headers"] = auth_headers

            proxy_opt = self._resolve_proxy()
            ws_ver = tuple(int(v) for v in websockets.__version__.split(".")[:2])
            if ws_ver >= (14,):
                kwargs["proxy"] = proxy_opt
            elif proxy_opt is not None:
                logger.warning(f"当前 websockets 版本 ({websockets.__version__}) 过低，不支持 proxy 参数，请升级 websockets>=15")

            ws = await websockets.connect(**kwargs)

            # 客户端启用了加密时，验证服务端 101 响应头中的密钥证明（防连到未加密/旧版服务端）
            if expected_ack is not None:
                resp = getattr(ws, 'response', None)
                resp_headers = getattr(resp, 'headers', None)
                ack_val = resp_headers.get(AUTH_ACK_HEADER, '') if resp_headers is not None else ''
                if not codec.verify_handshake_ack(ack_val, expected_ack):
                    await ws.close(code=WS_CLOSE_AUTH_FAILED, reason="Server auth ack mismatch")
                    self._mark_auth_failed(
                        "服务端握手鉴权校验失败：服务端未启用加密或版本不兼容，请检查 config_server.py 的 secret_key 配置（已停止重连）"
                    )
                    return False

            self._codec = codec
            self.state.websocket = ws

            tags = []
            if self._codec.enabled:
                tags.append("AES-256-GCM 加密")
            if proxy_opt is not None:
                tags.append(f"代理: {self._mask_proxy_for_log(proxy_opt)}")
            extra_tip = f" ({', '.join(tags)})" if tags else ""

            console.print(f'[bold green]已连接服务端: {url}{extra_tip}[/bold green]\n')
            logger.info(f"WebSocket 建立成功: {url}{extra_tip}")
            self._connect_fail_logged = False
            return True

        except InvalidStatus as e:
            resp = getattr(e, 'response', None)
            status_code = getattr(resp, 'status_code', None)
            if status_code == 401:
                body = getattr(resp, 'body', b'') or b''
                detail = body.decode('utf-8', errors='replace').strip() if isinstance(body, (bytes, bytearray)) else str(body).strip()
                reason = f"握手密钥校验失败（HTTP 401）：{detail or '请检查两端 secret_key 配置'}（已停止重连）"
                self._mark_auth_failed(reason)
                return False
            if not self._connect_fail_logged:
                logger.debug(f"连接服务端 {url} 被拒绝 (HTTP {status_code}): {e}")
                self._connect_fail_logged = True
        except (ConnectionRefusedError, TimeoutError):
            if not self._connect_fail_logged:
                logger.debug(f"连接服务端 {url} 被拒绝或超时")
                self._connect_fail_logged = True
        except Exception as e:
            if not self._connect_fail_logged:
                logger.debug(f"连接服务端 {url} 失败: {e}")
                self._connect_fail_logged = True
        
        return False
    
    async def send(self, message: AudioMessage) -> bool:
        """
        发送消息到服务端
        
        Args:
            message: 要发送的 AudioMessage 对象
            
        Returns:
            发送是否成功
        """
        if not self.is_connected:
            logger.warning("无法发送消息：WebSocket 未连接")
            return False
        
        try:
            payload = self._codec.pack_audio(message)
            await self.state.websocket.send(payload)
            return True
            
        except (websockets.exceptions.ConnectionClosedError, websockets.exceptions.ConnectionClosedOK) as e:
            self.state.websocket = None
            if self._get_close_code(e) == WS_CLOSE_AUTH_FAILED:
                msg = "服务端拒绝连接：加密密钥配置不一致，请检查 config_client.py 与 config_server.py 中的 secret_key（已停止重连）"
                self._mark_auth_failed(msg)
                raise AuthenticationError(msg)
            raise CommunicationError("发送失败：连接已断开")
            
        except Exception as e:
            raise CommunicationError(f"发送消息时发生未知错误: {e}")
    
    async def receive(self) -> Optional[RecognitionMessage]:
        """
        接收服务端消息
        
        Returns:
            解析后的 RecognitionMessage 对象，如果失败返回 None
        """
        if not self.is_connected:
            logger.warning("无法接收消息：WebSocket 未连接")
            return None
        
        try:
            raw_message = await self.state.websocket.recv()
            return self._codec.unpack_recognition(raw_message)
            
        except (websockets.exceptions.ConnectionClosedError, websockets.exceptions.ConnectionClosedOK) as e:
            self.state.websocket = None
            if self._get_close_code(e) == WS_CLOSE_AUTH_FAILED:
                msg = "服务端拒绝连接：加密密钥配置不一致，请检查 config_client.py 与 config_server.py 中的 secret_key（已停止重连）"
                self._mark_auth_failed(msg)
                raise AuthenticationError(msg)
            raise CommunicationError("接收失败：连接已断开")

        except TransportAuthError as e:
            msg = f"传输加密校验失败: {e}（已停止重连）"
            self._mark_auth_failed(msg)
            await self.close()
            raise AuthenticationError(msg)

        except TransportError as e:
            raise CommunicationError(f"消息解析失败: {e}")
            
        except Exception as e:
            raise CommunicationError(f"接收消息时发生未知错误: {e}")
    
    async def close(self) -> None:
        """关闭 WebSocket 连接"""
        if self.state.websocket is not None:
            await self.state.websocket.close()
            self.state.websocket = None
            logger.info("WebSocket 连接已关闭")

    def close_sync(self) -> None:
        """
        从同步上下文（如 teardown）关闭连接
        
        使用 run_coroutine_threadsafe 安全地将关闭操作调度到已有的事件循环。
        如果事件循环未运行，则直接置空连接引用。
        """
        if self.state.websocket is None:
            return

        loop = self.app.loop
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(self.close(), loop)
            logger.debug("已调度 WebSocket 关闭（threadsafe）")
        else:
            # 事件循环已停止，直接清空引用
            self.state.websocket = None
            logger.debug("事件循环已停，直接置空 WebSocket 引用")
