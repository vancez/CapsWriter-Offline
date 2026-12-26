# coding: utf-8
"""
前后端传输编解码与加密模块

负责：
1. 音频轻量无损感压缩：16kHz float32 <-> int16 PCM（节省 50% 音频字节，叠加二进制帧总计省 62.5% 带宽）
2. 二进制帧封装：去除 Base64 膨胀与无效的 WebSocket permessage-deflate 压缩
3. 可选应用层对称加密：基于预共享密钥（secret_key）的 AES-256-GCM 认证加密（同时提供机密性、防篡改与简易鉴权）

帧格式：
- 外层：
  - 未加密：[0x00 (1B)] + [inner_payload]
  - 加密：  [0x01 (1B)] + [nonce (12B)] + [AES-256-GCM ciphertext + 16B tag]
            其中首字节 b'\\x01' 作为 AAD 参与认证
- 内层（inner_payload）：
  - [version=0x01 (1B)] + [msg_type (1B)] + [meta_len (4B uint32 BE)] + [meta_json (UTF-8)] + [binary_body]
  - msg_type == 0x01: AudioMessage（binary_body 为原始音频字节）
  - msg_type == 0x02: RecognitionMessage（binary_body 为空）
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import os
import struct
import threading
import time
from typing import Dict, Optional, Tuple, Union

import numpy as np

from core.protocol import AudioMessage, RecognitionMessage


# 音频传输格式常量
AUDIO_FORMAT_PCM_S16LE = 'pcm_s16le'
AUDIO_FORMAT_PCM_F32LE = 'pcm_f32le'

# 外层加密标志位
FRAME_FLAG_PLAIN = 0x00
FRAME_FLAG_AES_GCM = 0x01

# 内层协议常量
PROTOCOL_VERSION = 0x01
MSG_TYPE_AUDIO = 0x01
MSG_TYPE_RECOGNITION = 0x02

_INNER_HEADER = struct.Struct('>BBI')   # version(1B), msg_type(1B), meta_len(4B)
_NONCE_STRUCT = struct.Struct('>4sQ')   # 4B 随机前缀 + 8B 单调递增计数 = 12B Nonce
_NONCE_SIZE = 12
_GCM_TAG_SIZE = 16

# 密钥派生参数（PBKDF2-HMAC-SHA256，启动/首次初始化时计算一次并缓存）
_KEY_DERIVE_SALT = b'CapsWriter-Offline-Transport-v1'
_KEY_DERIVE_ITERATIONS = 100_000

# WebSocket 自定义关闭码：加密/密钥配置不匹配
WS_CLOSE_AUTH_FAILED = 4001

# WebSocket HTTP 握手鉴权头（不传输明文密钥，采用双向 HMAC-SHA256 校验）
AUTH_HEADER = 'X-CW-Auth'
AUTH_ACK_HEADER = 'X-CW-Auth-Ack'
AUTH_VERSION = 'v1'
AUTH_MAX_SKEW_SECONDS = 300  # 允许两端系统时间偏差 ±5 分钟


class TransportError(Exception):
    """传输层通用错误（帧格式非法等）"""


class TransportAuthError(TransportError):
    """加密/鉴权不匹配或密文校验失败"""


def float32_to_pcm16_bytes(samples: np.ndarray) -> bytes:
    """
    将归一化 [-1.0, 1.0] 的 float32 采样数组量化为小端 int16 PCM 字节流。

    采用标准 WAV / FFmpeg s16le 映射（× 32768 并四舍五入裁剪到 [-32768, 32767]），
    保留约 96 dB 动态范围，对 ASR 识别精度几乎无损。
    """
    if samples.size == 0:
        return b''
    scaled = np.rint(np.asarray(samples, dtype=np.float32) * 32768.0)
    pcm16 = np.clip(scaled, -32768.0, 32767.0).astype('<i2')
    return pcm16.tobytes()


def pcm16_bytes_to_float32_bytes(data: bytes) -> bytes:
    """将小端 int16 PCM 字节流还原为标准小端 float32 字节流。"""
    if not data:
        return b''
    usable_len = len(data) - (len(data) % 2)
    if usable_len <= 0:
        return b''
    if usable_len != len(data):
        data = data[:usable_len]
    samples = np.frombuffer(data, dtype='<i2').astype(np.float32) * (1.0 / 32768.0)
    return samples.astype('<f4', copy=False).tobytes()


@functools.lru_cache(maxsize=8)
def derive_aes256_key(secret_key: str) -> bytes:
    """从用户配置的文本密钥派生 32 字节（256-bit）AES 密钥（带缓存，避免重复开销）。"""
    return hashlib.pbkdf2_hmac(
        'sha256',
        secret_key.encode('utf-8'),
        _KEY_DERIVE_SALT,
        _KEY_DERIVE_ITERATIONS,
        dklen=32,
    )


class TransportCodec:
    """
    前后端统一消息编解码器（二进制帧 + 可选 AES-256-GCM 加密）。

    每个连接或管理器持有一个实例；启用加密时使用「4 字节随机前缀 + 8 字节单调递增计数器」
    生成 12 字节 Nonce，保证同一密钥下 Nonce 永不复用。
    """

    def __init__(self, secret_key: str = ''):
        self._secret_key = (secret_key or '').strip()
        self.enabled: bool = bool(self._secret_key)
        self._key: Optional[bytes] = None
        self._aesgcm = None
        self._nonce_prefix = os.urandom(4)
        self._nonce_counter = 0
        self._lock = threading.Lock()

        if self.enabled:
            try:
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            except ImportError as e:
                raise RuntimeError(
                    "已配置 secret_key 启用传输加密，但未安装 cryptography 库。"
                    "请执行 `uv add cryptography` 或 `pip install cryptography`。"
                ) from e
            self._key = derive_aes256_key(self._secret_key)
            self._aesgcm = AESGCM(self._key)

    def _compute_handshake_mac(self, role: str, ts: str, nonce: str) -> str:
        assert self._key is not None
        msg = f'{role}:{ts}:{nonce}'.encode('utf-8')
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()

    def build_handshake_headers(self) -> Tuple[Dict[str, str], Optional[str]]:
        """
        客户端构造 WebSocket 握手请求头与期望的服务端响应证明。

        Returns:
            (headers_dict, expected_ack):
            未启用加密时返回 ({}, None)；
            启用加密时返回 ({'X-CW-Auth': 'v1:<ts>:<nonce>:<proof>'}, 'v1:<server_proof>')。
        """
        if not self.enabled:
            return {}, None
        ts = str(int(time.time()))
        nonce = os.urandom(16).hex()
        client_proof = self._compute_handshake_mac('client', ts, nonce)
        server_proof = self._compute_handshake_mac('server', ts, nonce)
        return (
            {AUTH_HEADER: f'{AUTH_VERSION}:{ts}:{nonce}:{client_proof}'},
            f'{AUTH_VERSION}:{server_proof}',
        )

    def verify_handshake_request(self, auth_header: Optional[str]) -> Tuple[bool, str, Optional[str]]:
        """
        服务端在 WebSocket 握手阶段校验客户端鉴权头。

        Returns:
            (ok, reason, ack_header_value)
        """
        header_val = (auth_header or '').strip()

        if not self.enabled:
            if header_val:
                return False, '服务端未配置 secret_key，但客户端启用了加密', None
            return True, '', None

        if not header_val:
            return False, '服务端已启用加密，客户端未配置 secret_key', None

        parts = header_val.split(':')
        if len(parts) != 4:
            return False, '握手鉴权头格式无效', None

        ver, ts_str, nonce, client_proof = parts
        if ver != AUTH_VERSION or not nonce or not client_proof:
            return False, '握手鉴权版本或参数无效', None

        try:
            ts_int = int(ts_str)
        except ValueError:
            return False, '握手鉴权时间戳无效', None

        if abs(time.time() - ts_int) > AUTH_MAX_SKEW_SECONDS:
            return False, '客户端与服务端系统时间偏差超过 5 分钟，握手鉴权失败', None

        expected_proof = self._compute_handshake_mac('client', ts_str, nonce)
        if not hmac.compare_digest(client_proof, expected_proof):
            return False, '加密密钥 secret_key 不匹配', None

        server_proof = self._compute_handshake_mac('server', ts_str, nonce)
        return True, '', f'{AUTH_VERSION}:{server_proof}'

    @staticmethod
    def verify_handshake_ack(ack_header: Optional[str], expected_ack: Optional[str]) -> bool:
        """客户端校验服务端 101 握手响应头中的密钥证明。"""
        if expected_ack is None:
            return True
        actual = (ack_header or '').strip()
        return bool(actual) and hmac.compare_digest(actual, expected_ack)

    def _next_nonce(self) -> bytes:
        """线程安全地生成下一个 12 字节唯一 Nonce。"""
        with self._lock:
            counter = self._nonce_counter
            self._nonce_counter += 1
            # 极端防御：64 位计数器溢出时自动轮换随机前缀
            if self._nonce_counter >= (1 << 64):
                self._nonce_prefix = os.urandom(4)
                self._nonce_counter = 0
            prefix = self._nonce_prefix
        return _NONCE_STRUCT.pack(prefix, counter)

    def _wrap(self, inner_payload: bytes) -> bytes:
        """对外层添加明文/加密头并按需执行 AES-256-GCM 加密。"""
        if not self.enabled:
            return bytes((FRAME_FLAG_PLAIN,)) + inner_payload

        aad = bytes((FRAME_FLAG_AES_GCM,))
        nonce = self._next_nonce()
        ciphertext = self._aesgcm.encrypt(nonce, inner_payload, aad)
        return aad + nonce + ciphertext

    def _unwrap(self, raw: bytes) -> bytes:
        """校验外层标志并按需执行 AES-256-GCM 解密。"""
        if not raw:
            raise TransportError("收到空的二进制消息")

        flag = raw[0]

        if self.enabled:
            if flag != FRAME_FLAG_AES_GCM:
                raise TransportAuthError(
                    "本端已启用加密，拒绝未加密或未知格式的消息（请检查两端 secret_key 配置）"
                )
            min_len = 1 + _NONCE_SIZE + _GCM_TAG_SIZE
            if len(raw) < min_len:
                raise TransportAuthError("加密帧长度异常，可能已损坏")
            aad = raw[:1]
            nonce = raw[1:1 + _NONCE_SIZE]
            ciphertext = raw[1 + _NONCE_SIZE:]
            try:
                return self._aesgcm.decrypt(nonce, ciphertext, aad)
            except Exception as e:
                raise TransportAuthError(
                    "消息解密失败：两端 secret_key 不一致或数据被篡改"
                ) from e

        # 未启用加密
        if flag == FRAME_FLAG_AES_GCM:
            raise TransportAuthError(
                "对端已启用加密，但本端未配置 secret_key（请保持两端配置一致）"
            )
        if flag != FRAME_FLAG_PLAIN:
            raise TransportError(f"未知的传输帧标志位: 0x{flag:02x}")
        return raw[1:]

    @staticmethod
    def _pack_inner(msg_type: int, meta: dict, body: bytes = b'') -> bytes:
        meta_bytes = json.dumps(meta, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return _INNER_HEADER.pack(PROTOCOL_VERSION, msg_type, len(meta_bytes)) + meta_bytes + body

    @staticmethod
    def _unpack_inner(inner: bytes, expected_type: int) -> tuple[dict, bytes]:
        if len(inner) < _INNER_HEADER.size:
            raise TransportError("内部帧头长度不足")
        version, msg_type, meta_len = _INNER_HEADER.unpack_from(inner, 0)
        if version != PROTOCOL_VERSION:
            raise TransportError(f"不支持的协议版本: {version}")
        if msg_type != expected_type:
            raise TransportError(f"消息类型不匹配: 期望 {expected_type}, 实际 {msg_type}")
        meta_end = _INNER_HEADER.size + meta_len
        if len(inner) < meta_end:
            raise TransportError("内部帧元数据长度越界")
        try:
            meta = json.loads(inner[_INNER_HEADER.size:meta_end].decode('utf-8'))
        except Exception as e:
            raise TransportError(f"元数据 JSON 解析失败: {e}") from e
        body = inner[meta_end:]
        return meta, body

    def pack_audio(self, msg: AudioMessage) -> bytes:
        """将 AudioMessage 打包为二进制帧（去除 Base64，按需加密）。"""
        if msg.audio_bytes is not None:
            raw_audio = msg.audio_bytes
            audio_format = msg.audio_format
        elif msg.data:
            raw_audio = base64.b64decode(msg.data)
            audio_format = msg.audio_format
        else:
            raw_audio = b''
            audio_format = msg.audio_format

        meta = {
            'task_id': msg.task_id,
            'source': msg.source,
            'is_final': msg.is_final,
            'time_start': msg.time_start,
            'seg_duration': msg.seg_duration,
            'seg_overlap': msg.seg_overlap,
            'context': msg.context,
            'language': msg.language,
            'partial': msg.partial,
            'audio_format': audio_format,
        }
        inner = self._pack_inner(MSG_TYPE_AUDIO, meta, raw_audio)
        return self._wrap(inner)

    def unpack_audio(self, raw: Union[bytes, str]) -> AudioMessage:
        """解包客户端发送的 AudioMessage（未加密时兼容旧版明文 JSON 文本帧）。"""
        if isinstance(raw, str):
            if self.enabled:
                raise TransportAuthError(
                    "服务端已启用加密，拒绝旧版明文 JSON 客户端连接（请配置相同的 secret_key）"
                )
            try:
                data = json.loads(raw)
                return AudioMessage.from_dict(data)
            except Exception as e:
                raise TransportError(f"明文 JSON 消息解析失败: {e}") from e

        inner = self._unwrap(bytes(raw))
        meta, audio_bytes = self._unpack_inner(inner, MSG_TYPE_AUDIO)
        return AudioMessage(
            task_id=meta['task_id'],
            source=meta['source'],
            data='',
            is_final=meta['is_final'],
            time_start=meta['time_start'],
            seg_duration=meta.get('seg_duration', 15.0),
            seg_overlap=meta.get('seg_overlap', 2.0),
            context=meta.get('context', ''),
            language=meta.get('language', 'auto'),
            partial=meta.get('partial', False),
            audio_bytes=audio_bytes,
            audio_format=meta.get('audio_format', AUDIO_FORMAT_PCM_F32LE),
        )

    def pack_recognition(self, msg: RecognitionMessage, legacy_json: bool = False) -> Union[bytes, str]:
        """将 RecognitionMessage 打包为二进制帧（或对未加密旧客户端回发文本 JSON）。"""
        if legacy_json and not self.enabled:
            return msg.to_json()
        inner = self._pack_inner(MSG_TYPE_RECOGNITION, msg.to_dict())
        return self._wrap(inner)

    def unpack_recognition(self, raw: Union[bytes, str]) -> RecognitionMessage:
        """解包服务端返回的 RecognitionMessage（未加密时兼容旧版文本 JSON 服务端）。"""
        if isinstance(raw, str):
            if self.enabled:
                raise TransportAuthError(
                    "客户端已启用加密，拒绝服务端返回的未加密明文消息（请检查两端 secret_key 配置）"
                )
            try:
                data = json.loads(raw)
                return RecognitionMessage.from_dict(data)
            except Exception as e:
                raise TransportError(f"识别结果 JSON 解析失败: {e}") from e

        inner = self._unwrap(bytes(raw))
        meta, _ = self._unpack_inner(inner, MSG_TYPE_RECOGNITION)
        return RecognitionMessage.from_dict(meta)


def decode_audio_to_float32_bytes(msg: AudioMessage) -> bytes:
    """将 AudioMessage 内的音频数据统一还原为 16kHz mono float32 字节流供服务端推理。"""
    if msg.audio_bytes is not None:
        raw_audio = msg.audio_bytes
    elif msg.data:
        raw_audio = base64.b64decode(msg.data)
    else:
        return b''

    if not raw_audio:
        return b''

    if msg.audio_format == AUDIO_FORMAT_PCM_S16LE:
        return pcm16_bytes_to_float32_bytes(raw_audio)
    if msg.audio_format == AUDIO_FORMAT_PCM_F32LE:
        return raw_audio
    raise TransportError(f"不支持的音频传输格式: {msg.audio_format}")
