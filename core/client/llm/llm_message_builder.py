
# coding: utf-8
"""
LLM 消息构建模块

负责组装 LLM 请求的完整上下文，包括：
1. System Prompt（系统提示词）
2. 对话历史
3. 热词列表（RAG 检索）
4. 用户输入
5. 图片数据（可选）
"""

from __future__ import annotations

import json
from typing import List, Dict, Optional, Tuple, Any

from rich.markup import escape as rich_escape
from core.client.state import console
from .llm_role_config import RoleConfig
from .llm_constants import estimate_tokens
from . import logger


def _sanitize_messages_for_log(messages: List[Dict]) -> List[Dict]:
    """生成用于日志与控制台打印的消息副本，避免巨型 base64 图片刷屏"""
    sanitized = []
    for msg in messages:
        content = msg.get('content')
        if isinstance(content, list):
            new_parts = []
            for item in content:
                if isinstance(item, dict) and item.get('type') == 'image_url':
                    url = (item.get('image_url') or {}).get('url', '')
                    if isinstance(url, str) and len(url) > 200:
                        new_parts.append({
                            'type': 'image_url',
                            'image_url': {'url': f'<image_url: {len(url)} chars>'}
                        })
                        continue
                new_parts.append(item)
            sanitized.append({**msg, 'content': new_parts})
        else:
            sanitized.append(msg)
    return sanitized


class MessageBuilder:
    """LLM 消息构建器"""

    def __init__(self, app):
        """
        初始化消息构建器
        """
        self.app = app

    def build_messages(
        self,
        role_config: RoleConfig,
        user_content: str,
        context_manager: Any = None,
        image_data: Optional[str] = None,
        hotwords: Optional[List[Tuple[str, float]]] = None,
        selection_text: str = "",
        input_box_text: str = ""
    ) -> List[Dict]:
        """
        构建 LLM 请求消息

        Args:
            role_config: 角色配置
            user_content: 用户输入内容
            context_manager: 上下文管理器（历史记录）
            image_data: 图片数据（base64 编码）
            hotwords: 匹配的热词列表 [(热词, 分数), ...]
            selection_text: 用户选中的文字
            input_box_text: 焦点输入框的结构化上下文（含光标位置 / 选区与前后文）

        Returns:
            完整的消息列表
        """
        messages = []

        # 1. System Prompt
        if role_config.system_prompt:
            messages.append({
                "role": "system",
                "content": role_config.system_prompt
            })

        # 2. 对话历史
        if context_manager:
            if hasattr(context_manager, 'history') and isinstance(context_manager.history, list):
                messages.extend(context_manager.history)
            elif isinstance(context_manager, list):
                messages.extend(context_manager)

        # 3. 用户内容构建 (集中式构建，方便管理格式)
        context_parts = []

        # 3.1 热词列表
        if role_config.enable_hotwords and hotwords:
            try:
                # hotwords 结构为 [(source, match, score), ...]
                words = [item[1] for item in hotwords]
                        
                if words:
                    context_parts.append(f"{role_config.prompt_prefix_hotwords}[{', '.join(words)}]")
                    logger.debug(f"[消息构建] 已添加热词列表")
            except Exception as e:
                logger.error(f"[ERROR] Failed to process hotwords: {e}")
                logger.error(f"[ERROR] hotwords details: {[(type(hw), hw) for hw in hotwords[:5]]}")
                raise

        # 3.2 焦点输入框上下文（光标前/选中待替换/光标后）
        if input_box_text:
            context_parts.append(input_box_text)
            logger.debug("[消息构建] 已添加输入框上下文")

        # 3.3 选中文字
        if selection_text:
            context_parts.append(f"{role_config.prompt_prefix_selection}{selection_text}")
            logger.debug(f"[消息构建] 已添加选中文字")

        # 3.4 最终组装
        context_str = "\n\n".join(context_parts)
        context_str = context_str + "\n\n" if context_str else ""

        user_content = f"{context_str}{role_config.prompt_prefix_input}{user_content}"

        # 构建最终用户消息
        final_user_msg = {"role": "user", "content": user_content}

        # 处理图片数据（注意：有图片时会将 content 改为列表格式）
        if image_data:
             final_user_msg["content"] = [
                 {"type": "text", "text": user_content},
                 {"type": "image_url", "image_url": {"url": image_data}}
             ]

        messages.append(final_user_msg)

        # 打印完整的上下文 JSON
        self._debug_print_messages(role_config.name, role_config, messages)

        return messages

    def _debug_print_messages(
        self,
        role_name: str,
        role_config: RoleConfig,
        messages: List[Dict]
    ):
        """打印调试信息（上下文统计和完整消息）"""
        try:
            # 计算上下文统计信息
            def _extract_text(content) -> str:
                if isinstance(content, list):
                    return "\n".join(
                        item.get('text', '') for item in content
                        if isinstance(item, dict) and item.get('type') == 'text'
                    )
                return content if isinstance(content, str) else str(content)

            total_tokens = sum(
                estimate_tokens(_extract_text(msg.get('content', '')))
                for msg in messages
            )
            history_count = len([m for m in messages if m['role'] in ['user', 'assistant']])
            max_context = role_config.max_context_length
            usage_percent = (total_tokens / max_context * 100) if max_context > 0 else 0

            debug_msg = [
                f"\n{'='*70}",
                f"[LLM 请求] 角色: {role_name if role_name else '默认'}",
                f"  上下文统计:",
                f"    历史消息数: {history_count} 条",
                f"    总 Token 数: {total_tokens} / {max_context} ({usage_percent:.1f}%)",
                f"    剩余空间: {max_context - total_tokens} tokens",
                f"    清理阈值: 80% (约 {int(max_context * 0.8)} tokens)"
            ]

            if usage_percent > 80:
                debug_msg.append(f"    ⚠️  警告: 上下文超过 80%，已触发自动清理")
            elif usage_percent > 60:
                debug_msg.append(f"    ⚡ 提示: 上下文使用超过 60%")

            debug_msg.append(f"{'='*70}")
            
            # 1. 首先用 DEBUG 级别打印详细统计信息
            logger.debug("\n".join(debug_msg))

            # 2. 完整打印发给 LLM 的全部消息数据（含 system、历史、热词、输入框上下文、选区与用户输入）
            display_role = role_name if role_name else '默认'
            sanitized_messages = _sanitize_messages_for_log(messages)
            full_messages_json = json.dumps(sanitized_messages, ensure_ascii=False, indent=2)

            info_msg = [
                f"\n{'='*70}",
                f"[LLM 请求完整数据] 角色: {display_role} | 提供商: {role_config.provider} | 模型: {role_config.model}",
                full_messages_json,
                f"{'='*70}\n"
            ]
            logger.info("\n".join(info_msg))

            indented_json = "\n".join(f"      {line}" for line in full_messages_json.splitlines())
            console.print(
                f"    模型输入[{rich_escape(display_role)}] "
                f"({rich_escape(role_config.provider)}/{rich_escape(role_config.model)})：\n"
                f"[dim]{rich_escape(indented_json)}[/dim]"
            )

        except Exception as e:
            logger.error(f"消息日志输出失败: {e}")
