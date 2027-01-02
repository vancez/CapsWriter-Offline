# coding: utf-8
"""
语音识别处理模块

处理音频片段的识别、去重和拼接。支持两种拼接策略：
1. text (简单拼接): 基于文本重叠匹配，不依赖时间戳
2. text_accu (精确拼接): 基于时间戳去重，用于字幕生成
"""

import copy
import re
import time
import numpy as np
from rich.markup import escape as rich_escape
from core.server.state import WorkerState, console
from core.server.schema import Task, Result
from core.server.formatter import TextFormatter
from config_server import ServerConfig as Config
from core.tools.token_sync import sync_tokens_from_text
from core.server.engines.base import EngineCapabilities
from .audio import process_audio_task
from . import logger

# 导入拆分后的算法子包
from core.server.merger import (
    merge_by_text,
    merge_tokens_by_sequence_matcher,
    process_tokens_safely,
    tokens_to_text,
)


# 上下文复读幻觉检测（Qwen3-ASR 等自回归模型在静音/极短音频下可能复读 system 上下文）
_ECHO_NORM_RE = re.compile(r'[\s\u3000，。？！、,.?!:：；;""\'\'（）()\[\]【】\-—…·]+')
_CONTEXT_LABEL_RE = re.compile(r'(?:光标前|光标后|选中待替换)\s*[：:]')


def _normalize_for_echo(text: str) -> str:
    return _ECHO_NORM_RE.sub('', text or '').lower()


def _estimate_speech_units(norm_text: str) -> float:
    """估算归一化文本对应的近似音节/字数（中文按 1 字，英文按约 3.5 字符 1 音节）"""
    if not norm_text:
        return 0.0
    cjk = sum(1 for c in norm_text if '\u4e00' <= c <= '\u9fff')
    other = len(norm_text) - cjk
    return cjk + other / 3.5


def _is_context_echo(text: str, context: str, audio_duration: float) -> bool:
    """判断 ASR 输出是否疑似复读了传入的 system 上下文"""
    if not text or not context:
        return False

    # 1. 兼容旧版客户端：输出中出现与上下文相同的人工标签（如“光标前：”“光标后：”）
    if _CONTEXT_LABEL_RE.search(text) and _CONTEXT_LABEL_RE.search(context):
        return True

    norm_out = _normalize_for_echo(text)
    norm_ctx = _normalize_for_echo(context)
    if not norm_out or not norm_ctx:
        return False

    units = _estimate_speech_units(norm_out)
    rate = units / max(audio_duration, 0.1)

    # 2. 完整复读上下文，或把整段上下文拼在了识别结果最前面
    if len(norm_out) >= 4 and norm_out == norm_ctx:
        return True
    if len(norm_ctx) >= 4 and norm_out.startswith(norm_ctx):
        return True

    # 3. 复读了上下文的前缀（常见于短音频/静音起拍时模型逐字抄写 system 开头）
    if norm_ctx.startswith(norm_out):
        if len(norm_out) >= 6 or (len(norm_out) >= 3 and (rate > 7.0 or audio_duration <= 0.6)):
            return True

    # 4. 复读了上下文中的连续片段且语速物理上不可能（如 0.45s 说了十几个字）
    if norm_out in norm_ctx and len(norm_out) >= 4 and rate > 8.0:
        return True

    return False


def _should_accept_no_context_retry(
    orig_text: str,
    retry_text: str,
    context: str,
    audio_duration: float,
) -> bool:
    """比较带上下文输出与无上下文重解码结果，确认是否确实为上下文幻觉"""
    if _CONTEXT_LABEL_RE.search(orig_text) and _CONTEXT_LABEL_RE.search(context):
        return True

    norm_orig = _normalize_for_echo(orig_text)
    norm_retry = _normalize_for_echo(retry_text)
    norm_ctx = _normalize_for_echo(context)

    # 无上下文重解码为空 -> 原输出基本确定是静音幻觉
    if not norm_retry:
        return True

    # 原输出开头拼进了整段上下文（后面还跟着实际语音），而无上下文重解码没有 -> 明确是上下文前缀泄露
    if (
        len(norm_ctx) >= 4
        and len(norm_orig) > len(norm_ctx)
        and norm_orig.startswith(norm_ctx)
        and not norm_retry.startswith(norm_ctx)
    ):
        return True

    orig_units = _estimate_speech_units(norm_orig)
    retry_units = _estimate_speech_units(norm_retry)
    orig_rate = orig_units / max(audio_duration, 0.1)

    # 原输出语速物理上不可能，或长度远大于无上下文真实音频内容 -> 确认是复读上下文
    if orig_rate > 8.0 and retry_units < orig_units:
        return True
    if orig_units >= retry_units * 1.8 + 2.0:
        return True

    return False


class TaskPipeline:
    """
    语音识别处理流水线
    
    统筹核心 ASR 引擎、标点模型和对齐器插件的协作。
    基于任务源（mic/file）和引擎能力（Capabilities）自适应调整流水线深度。
    """

    def __init__(self, recognizer, punc_model=None, aligner=None, state: WorkerState = None):
        self.recognizer = recognizer
        self.punc_model = punc_model
        self.aligner = aligner
        self.formatter = TextFormatter(punc_model)
        self.state = state or WorkerState()

        # 中间预览解码耗时观测：(音频时长, 解码耗时) 采样点，用于估算后续预览成本
        self._partial_points = []

    # ========== 实时中间预览 ==========

    def _record_decode_sample(self, audio_duration: float, decode_time: float) -> None:
        """记录有效解码耗时采样点（仅保留音频 >= 0.8s 的点，避免短音频挤掉有效样本）"""
        if audio_duration < 0.8 or decode_time < 0:
            return
        self._partial_points.append((audio_duration, decode_time))
        if len(self._partial_points) > 8:
            self._partial_points.pop(0)

    def _estimate_partial_cost(self, audio_duration: float) -> float:
        """估算给定音频时长下预览解码的耗时（秒）

        用最近的有效采样点（音频时长 >= 0.8s）估计耗时：
        - 样本时长跨度足够（>= 0.8s）时做线性拟合 `intercept + slope * d`；
        - 若截距为负或样本时长过于聚集（跨度 < 0.8s，如 1.50s 与 1.55s），
          退化为过原点的最小二乘拟合 `rtf * d`，避免微小抖动被放大成极端斜率并锁死后续预览。
        """
        valid = [(d, c) for d, c in self._partial_points if d >= 0.8]
        if len(valid) < 2:
            # 有效采样不足，暂不限制（先多跑几次预览收集数据）
            return 0.0

        def _origin_slope(points) -> float:
            denom_sq = sum(d * d for d, _ in points)
            return sum(d * c for d, c in points) / denom_sq if denom_sq > 1e-6 else 0.0

        span = max(d for d, _ in valid) - min(d for d, _ in valid)
        if span < 0.8:
            # 样本时长几乎重合，不做截距自由的线性回归，直接用过原点实时率估算
            return _origin_slope(valid) * audio_duration

        n = len(valid)
        mean_d = sum(d for d, _ in valid) / n
        mean_c = sum(c for _, c in valid) / n
        denom = sum((d - mean_d) ** 2 for d, _ in valid)
        slope = (
            sum((d - mean_d) * (c - mean_c) for d, c in valid) / denom
            if denom > 1e-6 else 0.0
        )
        if slope <= 0:
            # 耗时基本不随时长增长（固定开销为主），按实测最大耗时保守估计
            return max(c for _, c in valid)

        raw_intercept = mean_c - slope * mean_d
        if raw_intercept < 0:
            # 截距为负时直接 clamp 到 0 会凭空抬高整条直线，改为过原点重新拟合
            return _origin_slope(valid) * audio_duration

        return raw_intercept + slope * audio_duration

    def should_run_partial(self, task: Task) -> bool:
        """判断是否值得执行中间预览：预计耗时过长则跳过，保护最终结果延迟"""
        audio_duration = len(task.data) / (task.samplerate * 4)  # float32 每采样 4 字节
        est_cost = self._estimate_partial_cost(audio_duration)
        if est_cost > Config.partial_max_cost:
            logger.debug(
                f"预览预计耗时 {est_cost:.2f}s 超过阈值 {Config.partial_max_cost}s，"
                f"跳过（音频 {audio_duration:.2f}s）"
            )
            return False
        return True

    def _process_partial(self, task: Task) -> Result:
        """处理中间预览任务：只做解码预览，不写入会话累积状态"""
        session = self.state.get_session(task.task_id, task.socket_id, task.type)
        base = session.result

        # 浅拷贝一份用于返回，避免污染会话累积结果
        preview = copy.copy(base)
        preview.tokens = []
        preview.timestamps = []
        preview.text_accu = ''
        preview.is_final = False
        preview.is_partial = True
        preview.time_start, preview.time_submit = task.time_start, task.time_submit

        samples = np.frombuffer(task.data, dtype=np.float32)
        if len(samples) < 1600:
            preview.time_complete = time.time()
            return preview

        try:
            t_start = time.perf_counter()
            stream = self.recognizer.create_stream()
            stream.accept_waveform(task.samplerate, samples)
            self.recognizer.decode_stream(stream, context=task.context, language=task.language)
            decode_time = time.perf_counter() - t_start

            # 合并已提交片段的文本与当前快照的预览文本
            segment_text = stream.result.text.replace('@@', '').strip()
            segment_text = re.sub(r'\s+', ' ', segment_text)
            audio_duration = len(samples) / task.samplerate
            if task.context and _is_context_echo(segment_text, task.context, audio_duration):
                logger.debug(
                    f"中间预览疑似复读上下文，已忽略: 时长={audio_duration:.2f}s, 文本={segment_text[:40]}"
                )
                preview.text = base.text
            else:
                preview.text = merge_by_text(base.text, segment_text)

            preview.duration = base.duration + audio_duration

            # 记录实测耗时，供自适应跳过逻辑使用（仅保留 >= 0.8s 的有效采样点）
            self._record_decode_sample(audio_duration, decode_time)

            logger.debug(
                f"中间预览: 时长={audio_duration:.2f}s, 解码={decode_time:.3f}s, "
                f"文本={preview.text[:30]}{'...' if len(preview.text) > 30 else ''}"
            )
        except Exception as e:
            logger.warning(f"中间预览解码失败: {e}")

        preview.time_complete = time.time()
        return preview

    def _process_simple_merge(self, result: Result, stream_result_text: str) -> None:
        """ 处理简单文本拼接（主要输出，用于语音输入） """
        try:
            segment_text = stream_result_text.replace('@@', '').strip()
            segment_text = re.sub(r'\s+', ' ', segment_text)
            
            prev_len = len(result.text)
            result.text = merge_by_text(result.text, segment_text)
            added_chars = len(result.text) - prev_len
            
            logger.debug(f"简单拼接: +{added_chars} 字符, 片段={len(segment_text)}, 总={len(result.text)}")
        except Exception as e:
            logger.warning(f"简单文本拼接失败: {e}")

    def process(self, task: Task) -> Result:
        """
        处理单个音频任务片段并返回识别结果
        """
        # 中间预览任务走独立分支，不写入会话累积状态
        if task.is_partial:
            return self._process_partial(task)

        try:
            logger.info(f"任务 {task.task_id[:8]}, 语言={task.language}, 类型={task.type}")
            is_first_segment = task.task_id not in self.state.sessions
            session = self.state.get_session(task.task_id, task.socket_id, task.type)
            result = session.result

            # GPU 加速活跃时间更新（只要有任务进来就刷新）
            if Config.gpu_boost_enabled and self.state.gpu_boosted:
                self.state.gpu_last_active = time.time()

            # 2. 预处理音频并获取采样点
            samples = process_audio_task(task, result)

            # 空音频或极短音频，跳过推理直接返回
            if samples is None:
                result.time_start, result.time_submit = task.time_start, task.time_submit
                result.time_complete = time.time()
                result.is_final = task.is_final
                return result

            # 3. 执行识别推理
            t_decode_start = time.perf_counter()
            stream = self.recognizer.create_stream()
            stream.accept_waveform(task.samplerate, samples)
            self.recognizer.decode_stream(stream, context=task.context, language=task.language)
            self._record_decode_sample(len(samples) / task.samplerate, time.perf_counter() - t_decode_start)

            # 打印完整发到 ASR 模型的数据（Prompt / 上下文）
            asr_prompt = getattr(stream.result, 'prompt', '')
            if asr_prompt:
                logger.info(f"ASR 模型完整输入:\n{'-' * 40}\n{asr_prompt}\n{'-' * 40}")
                indented_prompt = '\n'.join(f'    {line}' for line in asr_prompt.splitlines())
                console.print(f'\033[0G  模型输入：\n[dim]{rich_escape(indented_prompt)}[/dim]', soft_wrap=True)
            elif task.context:
                logger.info(f"收到上下文（当前引擎未拼入 Prompt）：{task.context}")
                console.print(f'\033[0G  收到上下文：[dim]{rich_escape(task.context)}[/dim]', soft_wrap=True)

            # 更新基础时序
            result.time_start, result.time_submit = task.time_start, task.time_submit
            result.time_complete = time.time()

            # 4. 路径 A: 简单文本拼接 (主要用于实时回显)
            asr_raw_text = stream.result.text
            audio_duration = len(samples) / task.samplerate
            if task.context and _is_context_echo(asr_raw_text, task.context, audio_duration):
                retry_stream = self.recognizer.create_stream()
                retry_stream.accept_waveform(task.samplerate, samples)
                self.recognizer.decode_stream(retry_stream, context="", language=task.language)
                retry_text = retry_stream.result.text
                if _should_accept_no_context_retry(asr_raw_text, retry_text, task.context, audio_duration):
                    logger.warning(
                        f"检测到 ASR 复读上下文（{asr_raw_text!r}），"
                        f"已去掉上下文重解码 -> {retry_text!r}"
                    )
                    console.print(
                        f'\033[0G  [yellow]去上下文重解码[/yellow]：'
                        f'[dim]{rich_escape(asr_raw_text)}[/dim] -> [cyan]{rich_escape(retry_text)}[/cyan]',
                        soft_wrap=True,
                    )
                    stream = retry_stream
                    asr_raw_text = retry_text

            logger.info(f'模型输出：{asr_raw_text}')
            console.print(f'\033[0G  模型输出：[cyan]{rich_escape(asr_raw_text)}', soft_wrap=True)
            self._process_simple_merge(result, asr_raw_text)

            # 5. 路径 B: 对齐增强 (仅针对文件任务)
            # 门控：仅在“文件任务”且“引擎不支持时间戳”时，才调用外部 Aligner
            caps = self.recognizer.capabilities
            if (task.type == 'file'
                and EngineCapabilities.TIMESTAMPS not in caps 
                and self.aligner 
                and stream.result.text.strip()):
                
                logger.debug(f"🚩 [Pipeline] 正在对文件分片执行对齐补齐...")
                align_res = self.aligner.align(audio=samples, text=stream.result.text, language=task.language, offset_sec=0.0)
                if align_res and align_res.items:
                    stream.result.tokens = [it.text for it in align_res.items]
                    stream.result.timestamps = [it.start_time for it in align_res.items]


            # 6. 精确 Token 级拼接 (即便没有对齐器，原生支持时间戳的模型也会走这里)
            new_tokens = process_tokens_safely(stream.result.tokens)
            new_timestamps = list(stream.result.timestamps)
            
            result.tokens, result.timestamps = merge_tokens_by_sequence_matcher(
                prev_tokens=result.tokens,
                prev_timestamps=result.timestamps,
                new_tokens=new_tokens,
                new_timestamps=new_timestamps,
                offset=task.offset,
                overlap=task.overlap,
                is_first_segment=is_first_segment
            )
            
            # 7. 生成精确文本结果 (text_accu)
            result.text_accu = tokens_to_text(result.tokens)

            # 8. 最终阶段处理 (任务结束时的格式化)
            if not task.is_final:
                return result

            # 任务结束清理与最终格式化
            raw_text = result.text
            result.text = self.formatter.format(result.text)
            result.text_accu = self.formatter.format(result.text_accu)
            console.print(f'  片段拼接：[purple]{raw_text}', soft_wrap=True)
            console.print(f'  格式化后：[green]{result.text}\n', soft_wrap=True)

            logger.debug(f'格式调整：{raw_text} --> {result.text}')

            # 将格式化引入的标点同步回 token 序列
            if result.tokens and result.text_accu:
                result.tokens, result.timestamps = sync_tokens_from_text(
                    result.tokens, result.timestamps, result.text_accu
                )
            
            # 如果依然没有 tokens (麦克风跳过了对齐)，则用 text 回退
            if not result.tokens and result.text:
                result.text_accu = result.text
                chars = list(result.text_accu.replace(' ', ''))
                if chars and result.duration > 0:
                    t_per_char = result.duration / len(chars)
                    result.tokens, result.timestamps = chars, [i * t_per_char for i in range(len(chars))]
            
            result.is_final = True
            
            # 打印统计
            process_time = result.time_complete - task.time_submit
            rtf = process_time / result.duration if result.duration > 0 else 0
            logger.info(f"任务完成: {task.task_id[:8]}, 时长={result.duration:.2f}s, 耗时={process_time:.3f}s, RTF={rtf:.3f}")

            return result

        except Exception as e:
            logger.error(f"推理管线错误: {e}", exc_info=True)
            raise



