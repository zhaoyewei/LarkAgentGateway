from collections import OrderedDict
import json
import logging
import os
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

import lark_oapi as lark
from lark_oapi.api.application.v6 import P2ApplicationBotMenuV6
from lark_oapi.api.cardkit.v1 import (
    ContentCardElementRequest,
    ContentCardElementRequestBody,
    CreateCardRequest,
    CreateCardRequestBody,
    SettingsCardRequest,
    SettingsCardRequestBody,
)
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from backends import (
    AgentAbortedError,
    AgentBackendError,
    BackendManager,
    BaseAgentBackend,
)
from config import AppConfig, LarkConfig, load_app_config

MAX_SEEN_MESSAGES = 2048
CARDKIT_MARKDOWN_ELEMENT_ID = "markdown_1"
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


class SeenMessageCache:
    """Thread-safe bounded cache to deduplicate retried Feishu message events."""

    def __init__(self, max_size: int = MAX_SEEN_MESSAGES) -> None:
        self._max_size = max_size
        self._lock = threading.Lock()
        self._seen: "OrderedDict[str, None]" = OrderedDict()

    def add_if_new(self, message_id: Optional[str]) -> bool:
        if not message_id:
            return True
        with self._lock:
            if message_id in self._seen:
                return False
            self._seen[message_id] = None
            while len(self._seen) > self._max_size:
                self._seen.popitem(last=False)
            return True


def split_text_chunks(text: str, max_chars: int = 4000) -> List[str]:
    """Split long replies cleanly on line boundaries where possible."""
    if not text:
        return [""]
    if len(text) <= max_chars:
        return [text]

    chunks: List[str] = []
    remaining = text
    while len(remaining) > max_chars:
        split_at = remaining.rfind("\n", 0, max_chars + 1)
        if split_at <= 0:
            split_at = max_chars
        chunks.append(remaining[:split_at].rstrip("\n"))
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def _find_unclosed_fence(chunk: str) -> Optional[str]:
    """Return the opening fence line (e.g. '```python') if a fenced code block is left open."""
    open_fence: Optional[str] = None
    for line in chunk.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            open_fence = stripped if open_fence is None else None
    return open_fence


def split_markdown_chunks(text: str, max_chars: int = 4000) -> List[str]:
    """Split long markdown into chunks while keeping fenced code blocks balanced."""
    raw_chunks = split_text_chunks(text, max_chars=max_chars)
    if len(raw_chunks) <= 1:
        return raw_chunks

    balanced: List[str] = []
    carry_fence: Optional[str] = None
    for chunk in raw_chunks:
        current = f"{carry_fence}\n{chunk}" if carry_fence else chunk
        open_fence = _find_unclosed_fence(current)
        if open_fence is not None:
            current = f"{current}\n```"
        balanced.append(current)
        carry_fence = open_fence
    return balanced


def _callback_button(
    label: str,
    value: Dict[str, Any],
    btn_type: str = "default",
    size: str = "small",
) -> Dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": btn_type,
        "size": size,
        "behaviors": [{"type": "callback", "value": value}],
    }


def build_markdown_card_dict(
    content: str,
    include_footer: bool = False,
    streaming_mode: bool = False,
    markdown_element_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a Feishu Schema 2.0 interactive card dictionary containing markdown."""
    md_element: Dict[str, Any] = {
        "tag": "markdown",
        "content": content,
        "text_align": "left",
        "text_size": "normal",
        "margin": "0px 0px 0px 0px",
    }
    if markdown_element_id:
        md_element["element_id"] = markdown_element_id

    elements: List[Dict[str, Any]] = [md_element]
    if include_footer:
        elements.extend(
            [
                {"tag": "hr"},
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "horizontal_spacing": "small",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [
                                _callback_button(
                                    "控制菜单",
                                    {"action": "open_menu", "source": "reply"},
                                )
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [
                                _callback_button(
                                    "新建会话",
                                    {"action": "new_session", "source": "reply"},
                                )
                            ],
                        },
                    ],
                },
            ]
        )

    config: Dict[str, Any] = {
        "update_multi": True,
        "streaming_mode": streaming_mode,
    }
    if streaming_mode:
        config["streaming_config"] = {
            "print_frequency_ms": {"default": 40, "android": 40, "ios": 40, "pc": 40},
            "print_step": {"default": 2, "android": 2, "ios": 2, "pc": 2},
            "print_strategy": "fast",
        }

    return {
        "schema": "2.0",
        "config": config,
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "elements": elements,
        },
    }


def build_markdown_card(content: str, include_footer: bool = False) -> str:
    """Serialize a Feishu Schema 2.0 markdown card to JSON."""
    return json.dumps(
        build_markdown_card_dict(content, include_footer=include_footer),
        ensure_ascii=False,
    )


def _select_static_element(
    placeholder: str,
    options: List[Tuple[str, str]],
    action_name: str,
    current_value: Optional[str] = None,
    session_key: str = "global",
) -> Dict[str, Any]:
    formatted_options = [
        {"text": {"tag": "plain_text", "content": label}, "value": val}
        for val, label in options
    ]
    element: Dict[str, Any] = {
        "tag": "select_static",
        "placeholder": {"tag": "plain_text", "content": placeholder},
        "options": formatted_options,
        "behaviors": [
            {
                "type": "callback",
                "value": {"action": action_name, "session_key": session_key},
            }
        ],
    }
    valid_values = {val for val, _ in options}
    if current_value and current_value in valid_values:
        element["initial_option"] = current_value
    return element


def _format_session_label(backend: BaseAgentBackend, session_key: str) -> str:
    conv_id = backend.get_conversation_id(session_key)
    if not conv_id:
        return "尚未创建（发送任意消息后自动创建）"
    alias = backend.get_session_alias(conv_id)
    if alias:
        return f"{alias} (`{conv_id}`)"
    return f"`{conv_id}`"


def build_menu_card_dict(
    manager: BackendManager,
    lark_cfg: LarkConfig,
    session_key: str = "global",
) -> Dict[str, Any]:
    """Build an interactive Schema 2.0 control card for backends, sessions, models, and rename."""
    backend = manager.get_active()
    conv_id = backend.get_conversation_id(session_key)
    current_model = backend.model or "__default__"
    current_mode = backend.mode or "__default__"
    proxy = backend.http_proxy or "未设置"
    prompt_info = (
        f"{backend.default_prompt[:28]}... ({backend.default_prompt_mode})"
        if backend.default_prompt and len(backend.default_prompt) > 28
        else (
            f"{backend.default_prompt} ({backend.default_prompt_mode})"
            if backend.default_prompt
            else "未设置"
        )
    )

    if lark_cfg.stream_mode == "off":
        stream_label = "关闭"
    elif lark_cfg.stream_mode == "cardkit":
        stream_label = "CardKit 打字机"
    else:
        stream_label = "Patch 节流"

    status_md = (
        f"**当前工具**: `{backend.name}` (`{backend.backend_type}`)\n"
        f"**当前会话**: {_format_session_label(backend, session_key)}\n"
        f"**当前模型**: `{backend.model or '默认'}` | **执行模式**: `{backend.mode or '默认'}`\n"
        f"**流式输出**: `{stream_label}` | **HTTP 代理**: `{proxy}`\n"
        f"**默认 Prompt**: `{prompt_info}` | **作用域**: `{manager.app_config.session_scope}`"
    )

    elements: List[Dict[str, Any]] = [
        {"tag": "markdown", "content": status_md, "text_align": "left", "text_size": "normal"},
        {"tag": "hr"},
    ]

    backends_list = manager.list_backends()
    if len(backends_list) > 1:
        elements.append(
            _select_static_element(
                "选择 / 切换 Agent 工具",
                backends_list,
                "set_backend",
                backend.name,
                session_key=session_key,
            )
        )

    model_options = [("__default__", "默认模型 (cli default)"), *backend.get_cached_models()]
    elements.append(
        _select_static_element(
            "选择 / 切换模型",
            model_options,
            "set_model",
            current_model,
            session_key=session_key,
        )
    )
    elements.append(
        _select_static_element(
            "选择 / 切换执行模式",
            backend.available_modes(),
            "set_mode",
            current_mode,
            session_key=session_key,
        )
    )

    conversations = backend.list_conversations(limit=10)
    if conversations:
        elements.append(
            _select_static_element(
                "切换 / 恢复历史会话",
                conversations,
                "set_conversation",
                conv_id,
                session_key=session_key,
            )
        )

    elements.append(
        {
            "tag": "form",
            "name": "rename_form",
            "direction": "horizontal",
            "horizontal_spacing": "small",
            "elements": [
                {
                    "tag": "input",
                    "name": "session_title",
                    "required": True,
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "输入当前会话新名称...",
                    },
                },
                {
                    "tag": "button",
                    "name": "rename_submit_btn",
                    "text": {"tag": "plain_text", "content": "重命名"},
                    "type": "default",
                    "form_action_type": "submit",
                },
            ],
        }
    )

    elements.append(
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "small",
            "columns": [
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        _callback_button(
                            "新建会话",
                            {"action": "new_session", "source": "menu", "session_key": session_key},
                            btn_type="primary",
                            size="medium",
                        )
                    ],
                },
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        _callback_button(
                            "刷新菜单",
                            {"action": "refresh_menu", "source": "menu", "session_key": session_key},
                            btn_type="default",
                            size="medium",
                        )
                    ],
                },
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        _callback_button(
                            "重载配置",
                            {"action": "reload_config", "source": "menu", "session_key": session_key},
                            btn_type="default",
                            size="medium",
                        )
                    ],
                },
            ],
        }
    )

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "streaming_mode": False},
        "header": {
            "title": {"tag": "plain_text", "content": "🤖 Lark Agent 控制台"},
            "template": "wathet",
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "elements": elements,
        },
    }


def extract_user_text(message_type: Optional[str], raw_content: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Extract cleaned text from a Feishu message payload, returning (text, error_reply)."""
    if message_type != "text":
        return (
            None,
            "解析消息失败，请发送文本消息\nparse message failed, please send text message",
        )
    try:
        parsed = json.loads(raw_content or "{}")
    except json.JSONDecodeError:
        return (
            None,
            "解析消息失败，请发送文本消息\nparse message failed, please send text message",
        )

    text = parsed.get("text", "")
    # Remove Feishu group @mention placeholders such as "@_user_1 ".
    cleaned = re.sub(r"@_user_\d+\s*", "", text).strip()
    if not cleaned:
        return None, None
    return cleaned, None


def is_authorized(lark_cfg: LarkConfig, open_id: Optional[str], chat_id: Optional[str]) -> bool:
    """Check whether sender open_id or chat_id is permitted by allowlists."""
    if not lark_cfg.allowed_open_ids and not lark_cfg.allowed_chat_ids:
        return True
    if open_id and open_id in lark_cfg.allowed_open_ids:
        return True
    if chat_id and chat_id in lark_cfg.allowed_chat_ids:
        return True
    return False


def is_stale_message(create_time_raw: Any, stale_seconds: int) -> bool:
    """Return True if a Feishu message timestamp predates the allowed backlog window."""
    if stale_seconds <= 0 or not create_time_raw:
        return False
    try:
        created_ms = int(create_time_raw)
    except (TypeError, ValueError):
        return False
    age_seconds = time.time() - (created_ms / 1000.0)
    return age_seconds > stale_seconds


def resolve_session_key(session_scope: str, chat_id: str, open_id: Optional[str]) -> str:
    """Map Feishu chat/user context into a session isolation key."""
    if session_scope == "chat" and chat_id:
        return f"chat:{chat_id}"
    if session_scope == "user" and open_id:
        return f"user:{open_id}"
    return "global"


def _send_message_payload(
    lark_client: lark.Client,
    chat_type: str,
    chat_id: str,
    message_id: str,
    msg_type: str,
    content: str,
    receive_id_type: str = "chat_id",
) -> Optional[str]:
    """Send a single message payload to Feishu via create (p2p/open_id) or reply (group)."""
    if chat_type == "p2p" or not message_id:
        request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        response = lark_client.im.v1.message.create(request)
        if not response.success():
            raise RuntimeError(
                f"client.im.v1.message.create failed, code: {response.code}, "
                f"msg: {response.msg}, log_id: {response.get_log_id()}"
            )
        return getattr(getattr(response, "data", None), "message_id", None)

    request = (
        ReplyMessageRequest.builder()
        .message_id(message_id)
        .request_body(
            ReplyMessageRequestBody.builder()
            .content(content)
            .msg_type(msg_type)
            .build()
        )
        .build()
    )
    response = lark_client.im.v1.message.reply(request)
    if not response.success():
        raise RuntimeError(
            f"client.im.v1.message.reply failed, code: {response.code}, "
            f"msg: {response.msg}, log_id: {response.get_log_id()}"
        )
    return getattr(getattr(response, "data", None), "message_id", None)


def _patch_card_message(lark_client: lark.Client, message_id: str, card_json: str) -> None:
    """Update an existing interactive card message in place."""
    request = (
        PatchMessageRequest.builder()
        .message_id(message_id)
        .request_body(PatchMessageRequestBody.builder().content(card_json).build())
        .build()
    )
    response = lark_client.im.v1.message.patch(request)
    if not response.success():
        raise RuntimeError(
            f"client.im.v1.message.patch failed, code: {response.code}, "
            f"msg: {response.msg}, log_id: {response.get_log_id()}"
        )


def send_text_message(
    lark_client: lark.Client,
    chat_type: str,
    chat_id: str,
    message_id: str,
    text: str,
    reply_format: Optional[str] = None,
    include_footer: bool = False,
    max_chars: int = 4000,
) -> None:
    """Send a reply back to Feishu as a markdown interactive card (default) or plain text."""
    fmt = (reply_format or app_config.lark.reply_format).strip().lower()
    chunks = (
        split_markdown_chunks(text, max_chars=max_chars)
        if fmt == "markdown"
        else split_text_chunks(text, max_chars=max_chars)
    )
    total = len(chunks)
    for idx, chunk in enumerate(chunks):
        show_footer = include_footer and (idx == total - 1)
        if fmt == "markdown":
            try:
                _send_message_payload(
                    lark_client,
                    chat_type,
                    chat_id,
                    message_id,
                    "interactive",
                    build_markdown_card(chunk, include_footer=show_footer),
                )
                continue
            except RuntimeError as exc:
                logger.warning("Failed to send interactive markdown card, falling back to text: %s", exc)
        _send_message_payload(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            "text",
            json.dumps({"text": chunk}, ensure_ascii=False),
        )


def send_menu_card(
    lark_client: lark.Client,
    manager: BackendManager,
    lark_cfg: LarkConfig,
    chat_type: str,
    chat_id: str,
    message_id: str = "",
    receive_id_type: str = "chat_id",
    session_key: str = "global",
) -> None:
    """Send the interactive control menu card."""
    manager.get_active().refresh_models_async()
    card_json = json.dumps(
        build_menu_card_dict(manager, lark_cfg, session_key=session_key),
        ensure_ascii=False,
    )
    _send_message_payload(
        lark_client,
        chat_type,
        chat_id,
        message_id,
        "interactive",
        card_json,
        receive_id_type=receive_id_type,
    )


def _format_stream_preview(partial_text: str, max_chars: int = 4000, with_cursor: bool = True) -> str:
    """Keep live streaming card markdown valid and within single-card limits."""
    max_preview = max(max_chars - 80, 200)
    if len(partial_text) > max_preview:
        preview = partial_text[:max_preview].rstrip()
        if _find_unclosed_fence(preview) is not None:
            preview = f"{preview}\n```"
        return f"{preview}\n\n> ⏳ 输出较长，完成后将自动分段补全…"

    preview = partial_text
    if _find_unclosed_fence(preview) is not None:
        return f"{preview}\n```"
    return f"{preview} ▍" if with_cursor else preview


def _create_cardkit_card(lark_client: lark.Client, card_dict: Dict[str, Any]) -> str:
    """Create a CardKit card entity and return its card_id."""
    request = (
        CreateCardRequest.builder()
        .request_body(
            CreateCardRequestBody.builder()
            .type("card_json")
            .data(json.dumps(card_dict, ensure_ascii=False))
            .build()
        )
        .build()
    )
    response = lark_client.cardkit.v1.card.create(request)
    if not response.success():
        raise RuntimeError(
            f"client.cardkit.v1.card.create failed, code: {response.code}, "
            f"msg: {response.msg}, log_id: {response.get_log_id()}"
        )
    card_id = getattr(getattr(response, "data", None), "card_id", None)
    if not card_id:
        raise RuntimeError("client.cardkit.v1.card.create returned empty card_id")
    return card_id


def _stream_cardkit_content(
    lark_client: lark.Client,
    card_id: str,
    element_id: str,
    content: str,
    sequence: int,
) -> None:
    """Push cumulative markdown text to a CardKit streaming card element."""
    request = (
        ContentCardElementRequest.builder()
        .card_id(card_id)
        .element_id(element_id)
        .request_body(
            ContentCardElementRequestBody.builder()
            .content(content)
            .sequence(sequence)
            .uuid(str(uuid.uuid4()))
            .build()
        )
        .build()
    )
    response = lark_client.cardkit.v1.card_element.content(request)
    if not response.success():
        raise RuntimeError(
            f"client.cardkit.v1.card_element.content failed, code: {response.code}, "
            f"msg: {response.msg}, log_id: {response.get_log_id()}"
        )


def _close_cardkit_streaming(lark_client: lark.Client, card_id: str, sequence: int) -> None:
    """Close streaming_mode on a CardKit card once generation completes or errors."""
    request = (
        SettingsCardRequest.builder()
        .card_id(card_id)
        .request_body(
            SettingsCardRequestBody.builder()
            .settings(json.dumps({"streaming_mode": False}))
            .sequence(sequence)
            .uuid(str(uuid.uuid4()))
            .build()
        )
        .build()
    )
    response = lark_client.cardkit.v1.card.settings(request)
    if not response.success():
        raise RuntimeError(
            f"client.cardkit.v1.card.settings failed, code: {response.code}, "
            f"msg: {response.msg}, log_id: {response.get_log_id()}"
        )


def _run_cardkit_streaming_turn(
    text: str,
    backend: BaseAgentBackend,
    lark_client: lark.Client,
    lark_cfg: LarkConfig,
    chat_type: str,
    chat_id: str,
    message_id: str,
    session_key: str,
) -> None:
    """Stream backend output using Feishu CardKit native typewriter streaming cards."""
    card_id: Optional[str] = None
    try:
        initial_card = build_markdown_card_dict(
            f"⏳ `{backend.name}` 正在思考并生成回复...",
            include_footer=True,
            streaming_mode=True,
            markdown_element_id=CARDKIT_MARKDOWN_ELEMENT_ID,
        )
        card_id = _create_cardkit_card(lark_client, initial_card)
        _send_message_payload(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            "interactive",
            json.dumps({"type": "card", "data": {"card_id": card_id}}),
        )
    except RuntimeError as exc:
        logger.warning("CardKit streaming init failed, falling back to patch streaming: %s", exc)
        _run_patch_streaming_turn(
            text, backend, lark_client, lark_cfg, chat_type, chat_id, message_id, session_key
        )
        return

    sequence = 0
    last_push_at = 0.0
    last_preview = ""

    def on_delta(accumulated_text: str) -> None:
        nonlocal sequence, last_push_at, last_preview
        now = time.monotonic()
        if now - last_push_at < lark_cfg.stream_interval:
            return
        preview = _format_stream_preview(
            accumulated_text, max_chars=lark_cfg.max_reply_chars, with_cursor=False
        )
        if preview == last_preview:
            return
        sequence += 1
        try:
            _stream_cardkit_content(
                lark_client,
                card_id,
                CARDKIT_MARKDOWN_ELEMENT_ID,
                preview,
                sequence,
            )
            last_push_at = now
            last_preview = preview
        except RuntimeError as exc:
            logger.debug("CardKit stream update skipped due to error: %s", exc)

    output = ""
    try:
        try:
            reply_text, conv_id = backend.send(text, session_key=session_key, on_delta=on_delta)
            logger.info("%s CardKit streaming turn succeeded (conversation_id=%s)", backend.name, conv_id)
            output = reply_text or f"({backend.name} 未返回文本输出)"
        except AgentAbortedError as exc:
            output = f"⏹️ {exc}"
        except AgentBackendError as exc:
            logger.error("%s CardKit streaming execution failed: %s", backend.name, exc)
            output = f"**[{backend.name} 执行失败]**\n\n{exc}"

        chunks = split_markdown_chunks(output, max_chars=lark_cfg.max_reply_chars)
        sequence += 1
        try:
            _stream_cardkit_content(
                lark_client,
                card_id,
                CARDKIT_MARKDOWN_ELEMENT_ID,
                chunks[0],
                sequence,
            )
        except RuntimeError as exc:
            logger.warning("Final CardKit content update failed, sending fallback card: %s", exc)
            send_text_message(
                lark_client,
                chat_type,
                chat_id,
                message_id,
                output,
                reply_format=lark_cfg.reply_format,
                include_footer=True,
                max_chars=lark_cfg.max_reply_chars,
            )
            return

        total = len(chunks)
        for idx, chunk in enumerate(chunks[1:], start=1):
            send_text_message(
                lark_client,
                chat_type,
                chat_id,
                message_id,
                chunk,
                reply_format=lark_cfg.reply_format,
                include_footer=(idx == total - 1),
                max_chars=lark_cfg.max_reply_chars,
            )
    finally:
        sequence += 1
        try:
            _close_cardkit_streaming(lark_client, card_id, sequence)
        except RuntimeError as exc:
            logger.warning("Failed to close CardKit streaming_mode: %s", exc)


def _run_patch_streaming_turn(
    text: str,
    backend: BaseAgentBackend,
    lark_client: lark.Client,
    lark_cfg: LarkConfig,
    chat_type: str,
    chat_id: str,
    message_id: str,
    session_key: str,
) -> None:
    """Stream backend output into a Feishu markdown card using throttled message.patch."""
    placeholder_id: Optional[str] = None
    try:
        placeholder_id = _send_message_payload(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            "interactive",
            build_markdown_card(f"⏳ `{backend.name}` 正在思考并生成回复...", include_footer=False),
        )
    except RuntimeError as exc:
        logger.warning("Failed to send placeholder card, falling back to non-streaming: %s", exc)

    if not placeholder_id:
        try:
            reply_text, conv_id = backend.send(text, session_key=session_key)
            logger.info("%s turn succeeded (conversation_id=%s)", backend.name, conv_id)
            output = reply_text or f"({backend.name} 未返回文本输出)"
        except AgentAbortedError as exc:
            output = f"⏹️ {exc}"
        except AgentBackendError as exc:
            logger.error("%s execution failed: %s", backend.name, exc)
            output = f"[{backend.name} 执行失败] {exc}"
        send_text_message(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            output,
            reply_format=lark_cfg.reply_format,
            include_footer=True,
            max_chars=lark_cfg.max_reply_chars,
        )
        return

    last_patch_at = 0.0
    last_preview = ""

    def on_delta(accumulated_text: str) -> None:
        nonlocal last_patch_at, last_preview
        now = time.monotonic()
        if now - last_patch_at < lark_cfg.stream_interval:
            return
        preview = _format_stream_preview(
            accumulated_text, max_chars=lark_cfg.max_reply_chars, with_cursor=True
        )
        if preview == last_preview:
            return
        try:
            _patch_card_message(
                lark_client,
                placeholder_id,
                build_markdown_card(preview, include_footer=False),
            )
            last_patch_at = now
            last_preview = preview
        except RuntimeError as exc:
            logger.debug("Streaming patch skipped due to error: %s", exc)

    try:
        reply_text, conv_id = backend.send(text, session_key=session_key, on_delta=on_delta)
        logger.info("%s streaming turn succeeded (conversation_id=%s)", backend.name, conv_id)
        output = reply_text or f"({backend.name} 未返回文本输出)"
    except AgentAbortedError as exc:
        output = f"⏹️ {exc}"
    except AgentBackendError as exc:
        logger.error("%s streaming execution failed: %s", backend.name, exc)
        output = f"**[{backend.name} 执行失败]**\n\n{exc}"

    chunks = split_markdown_chunks(output, max_chars=lark_cfg.max_reply_chars)
    total = len(chunks)
    try:
        _patch_card_message(
            lark_client,
            placeholder_id,
            build_markdown_card(chunks[0], include_footer=(total == 1)),
        )
    except RuntimeError as exc:
        logger.warning("Final card patch failed, sending new message instead: %s", exc)
        send_text_message(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            output,
            reply_format=lark_cfg.reply_format,
            include_footer=True,
            max_chars=lark_cfg.max_reply_chars,
        )
        return

    for idx, chunk in enumerate(chunks[1:], start=1):
        send_text_message(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            chunk,
            reply_format=lark_cfg.reply_format,
            include_footer=(idx == total - 1),
            max_chars=lark_cfg.max_reply_chars,
        )


def _parse_rename_command(args: str) -> Tuple[Optional[str], str]:
    """Parse `/rename <title>` or `/rename <conv_id> <title>`."""
    cleaned = args.strip()
    if not cleaned:
        return None, ""
    parts = cleaned.split(None, 1)
    if len(parts) == 2 and _UUID_RE.match(parts[0]):
        return parts[0], parts[1].strip()
    return None, cleaned


def reload_runtime_config() -> AppConfig:
    """Reload .env and config.toml into runtime config and BackendManager."""
    global app_config
    new_cfg = load_app_config()
    backend_manager.reload(new_cfg)
    app_config = new_cfg
    return new_cfg


def process_queued_item(
    item: Tuple[str, str, str, str, str],
    manager: BackendManager,
    lark_client: lark.Client,
    lark_cfg: Optional[LarkConfig] = None,
) -> None:
    """Process a single queued message sequentially against the active backend."""
    cfg = lark_cfg or app_config.lark
    chat_type, chat_id, message_id, session_key, text = item
    backend = manager.get_active()
    parts = text.split(None, 1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    if cmd in {"/menu", "/help"}:
        send_menu_card(
            lark_client,
            manager,
            cfg,
            chat_type,
            chat_id,
            message_id,
            session_key=session_key,
        )
        return

    if cmd in {"/new", "/reset"}:
        backend.reset(session_key=session_key)
        send_text_message(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            f"已重置 `{backend.name}` 会话，下一条消息将开启新的对话。",
            reply_format=cfg.reply_format,
            include_footer=True,
            max_chars=cfg.max_reply_chars,
        )
        return

    if cmd == "/rename":
        target_id, new_title = _parse_rename_command(args)
        if not new_title:
            send_text_message(
                lark_client,
                chat_type,
                chat_id,
                message_id,
                "用法: `/rename <新名称>` 或 `/rename <会话ID> <新名称>`",
                reply_format=cfg.reply_format,
                include_footer=True,
                max_chars=cfg.max_reply_chars,
            )
            return
        try:
            conv_id, saved = backend.rename_conversation(
                new_title, conversation_id=target_id, session_key=session_key
            )
            reply = f"已将会话 `{conv_id}` 重命名为：**{saved}**"
        except AgentBackendError as exc:
            reply = f"重命名失败：{exc}"
        send_text_message(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            reply,
            reply_format=cfg.reply_format,
            include_footer=True,
            max_chars=cfg.max_reply_chars,
        )
        return

    if cmd == "/reload":
        new_cfg = reload_runtime_config()
        active = manager.get_active()
        send_text_message(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            (
                f"已重新加载配置（`{new_cfg.config_path or 'defaults'}`）。\n"
                f"**当前工具**: `{active.name}` | **流式模式**: `{new_cfg.lark.stream_mode}`"
            ),
            reply_format=new_cfg.lark.reply_format,
            include_footer=True,
            max_chars=new_cfg.lark.max_reply_chars,
        )
        return

    if cmd in {"/session", "/status"}:
        send_text_message(
            lark_client,
            chat_type,
            chat_id,
            message_id,
            (
                f"**当前工具**: `{backend.name}` (`{backend.backend_type}`)\n"
                f"**当前会话**: {_format_session_label(backend, session_key)}\n"
                f"**当前模型**: `{backend.model or '默认'}`\n"
                f"**执行模式**: `{backend.mode or '默认'}`\n"
                f"**HTTP 代理**: `{backend.http_proxy or '未设置'}`\n"
                f"**默认 Prompt**: `{backend.default_prompt or '未设置'}` (`{backend.default_prompt_mode}`)\n"
                f"**消息格式**: `{cfg.reply_format}` | **流式模式**: `{cfg.stream_mode}`"
            ),
            reply_format=cfg.reply_format,
            include_footer=True,
            max_chars=cfg.max_reply_chars,
        )
        return

    if cfg.reply_format.strip().lower() == "markdown" and cfg.stream_mode != "off":
        if cfg.stream_mode == "cardkit":
            _run_cardkit_streaming_turn(
                text, backend, lark_client, cfg, chat_type, chat_id, message_id, session_key
            )
        else:
            _run_patch_streaming_turn(
                text, backend, lark_client, cfg, chat_type, chat_id, message_id, session_key
            )
        return

    try:
        reply_text, conv_id = backend.send(text, session_key=session_key)
        logger.info("%s turn succeeded (conversation_id=%s)", backend.name, conv_id)
        output = reply_text or f"({backend.name} 未返回文本输出)"
    except AgentAbortedError as exc:
        output = f"⏹️ {exc}"
    except AgentBackendError as exc:
        logger.error("%s execution failed: %s", backend.name, exc)
        output = f"[{backend.name} 执行失败] {exc}"

    send_text_message(
        lark_client,
        chat_type,
        chat_id,
        message_id,
        output,
        reply_format=cfg.reply_format,
        include_footer=True,
        max_chars=cfg.max_reply_chars,
    )


def handle_card_action(
    data: P2CardActionTrigger,
    manager: BackendManager,
    lark_client: lark.Client,
    lark_cfg: Optional[LarkConfig] = None,
) -> P2CardActionTriggerResponse:
    """Handle Feishu interactive card buttons, dropdowns, and rename form submission."""
    cfg = lark_cfg or app_config.lark
    event = data.event
    operator = event.operator if event else None
    action = event.action if event else None
    context = event.context if event else None
    open_id = operator.open_id if operator else None
    chat_id = context.open_chat_id if context else None

    if not is_authorized(cfg, open_id, chat_id):
        return P2CardActionTriggerResponse(
            {"toast": {"type": "error", "content": "无权限操作此机器人"}}
        )

    value = (action.value if action else None) or {}
    act = value.get("action")
    source = value.get("source", "menu")
    session_key = value.get("session_key") or resolve_session_key(
        manager.app_config.session_scope, chat_id or "", open_id
    )
    selected_option = action.option if action else None
    form_value = (action.form_value if action else None) or {}
    backend = manager.get_active()

    # Handle form submit button for renaming the current session.
    if (action and action.name == "rename_submit_btn") or "session_title" in form_value:
        new_title = str(form_value.get("session_title") or "").strip()
        try:
            conv_id, saved = backend.rename_conversation(new_title, session_key=session_key)
            return P2CardActionTriggerResponse(
                {
                    "toast": {"type": "success", "content": f"已重命名为: {saved}"},
                    "card": {
                        "type": "raw",
                        "data": build_menu_card_dict(manager, cfg, session_key=session_key),
                    },
                }
            )
        except AgentBackendError as exc:
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": str(exc)}}
            )

    if act == "open_menu":
        if chat_id:
            try:
                send_menu_card(
                    lark_client, manager, cfg, "p2p", chat_id, "", session_key=session_key
                )
            except RuntimeError as exc:
                logger.warning("Failed to send menu card from callback: %s", exc)
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "error", "content": f"发送菜单失败: {exc}"}}
                )
        return P2CardActionTriggerResponse({"toast": {"type": "info", "content": "已发送控制菜单"}})

    if act == "refresh_menu":
        backend.refresh_models_async()
        return P2CardActionTriggerResponse(
            {
                "toast": {"type": "info", "content": "已刷新状态"},
                "card": {
                    "type": "raw",
                    "data": build_menu_card_dict(manager, cfg, session_key=session_key),
                },
            }
        )

    if act == "reload_config":
        new_cfg = reload_runtime_config()
        return P2CardActionTriggerResponse(
            {
                "toast": {"type": "success", "content": "已重新加载配置文件"},
                "card": {
                    "type": "raw",
                    "data": build_menu_card_dict(manager, new_cfg.lark, session_key=session_key),
                },
            }
        )

    if act == "new_session":
        backend.reset(session_key=session_key)
        if source == "reply":
            return P2CardActionTriggerResponse(
                {"toast": {"type": "success", "content": f"已重置 {backend.name} 会话，下一条消息将开启新对话"}}
            )
        return P2CardActionTriggerResponse(
            {
                "toast": {"type": "success", "content": f"已重置 {backend.name} 会话"},
                "card": {
                    "type": "raw",
                    "data": build_menu_card_dict(manager, cfg, session_key=session_key),
                },
            }
        )

    if act == "set_backend":
        try:
            switched = manager.set_active(str(selected_option or ""))
            switched.refresh_models_async()
            return P2CardActionTriggerResponse(
                {
                    "toast": {"type": "success", "content": f"已切换工具: {switched.name}"},
                    "card": {
                        "type": "raw",
                        "data": build_menu_card_dict(manager, cfg, session_key=session_key),
                    },
                }
            )
        except AgentBackendError as exc:
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": str(exc)}}
            )

    if act == "set_model":
        updated = backend.set_model(selected_option)
        return P2CardActionTriggerResponse(
            {
                "toast": {"type": "success", "content": f"已切换模型: {updated or '默认'}"},
                "card": {
                    "type": "raw",
                    "data": build_menu_card_dict(manager, cfg, session_key=session_key),
                },
            }
        )

    if act == "set_mode":
        updated = backend.set_mode(selected_option)
        return P2CardActionTriggerResponse(
            {
                "toast": {"type": "success", "content": f"已切换模式: {updated or '默认'}"},
                "card": {
                    "type": "raw",
                    "data": build_menu_card_dict(manager, cfg, session_key=session_key),
                },
            }
        )

    if act == "set_conversation":
        updated = backend.set_conversation_id(selected_option, session_key=session_key)
        return P2CardActionTriggerResponse(
            {
                "toast": {"type": "success", "content": f"已切换会话: {updated}"},
                "card": {
                    "type": "raw",
                    "data": build_menu_card_dict(manager, cfg, session_key=session_key),
                },
            }
        )

    return P2CardActionTriggerResponse({"toast": {"type": "info", "content": f"未知操作: {act}"}})


def handle_bot_menu(
    data: P2ApplicationBotMenuV6,
    manager: BackendManager,
    lark_client: lark.Client,
    lark_cfg: Optional[LarkConfig] = None,
) -> None:
    """Handle persistent Feishu P2P bottom bot menu clicks."""
    cfg = lark_cfg or app_config.lark
    operator = data.event.operator if data.event else None
    open_id = operator.operator_id.open_id if operator and operator.operator_id else None
    event_key = (data.event.event_key if data.event and data.event.event_key else "").strip().lower()
    if not open_id or not is_authorized(cfg, open_id, None):
        return

    session_key = resolve_session_key(manager.app_config.session_scope, "", open_id)
    backend = manager.get_active()

    if event_key in {"new_session", "reset", "new"}:
        backend.reset(session_key=session_key)
        _send_message_payload(
            lark_client,
            "p2p",
            open_id,
            "",
            "interactive",
            build_markdown_card(f"已重置 `{backend.name}` 会话，下一条消息将开启新的对话。", include_footer=True),
            receive_id_type="open_id",
        )
        return

    send_menu_card(
        lark_client,
        manager,
        cfg,
        "p2p",
        open_id,
        "",
        receive_id_type="open_id",
        session_key=session_key,
    )


app_config = load_app_config()
backend_manager = BackendManager(app_config)
seen_messages = SeenMessageCache()
message_queue: "queue.Queue[Tuple[str, str, str, str, str]]" = queue.Queue()
_worker_lock = threading.Lock()
_worker_started = False


def _worker_loop() -> None:
    while True:
        item = message_queue.get()
        try:
            process_queued_item(item, backend_manager, client, app_config.lark)
        except Exception:
            logger.exception("Unhandled error while processing message")
        finally:
            message_queue.task_done()


def ensure_worker_started() -> None:
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        worker = threading.Thread(target=_worker_loop, name="agent-session-worker", daemon=True)
        worker.start()
        _worker_started = True


# 注册接收消息事件，处理接收到的消息。
# Register event handler to handle received messages.
# https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/events/receive
def do_p2_im_message_receive_v1(data: P2ImMessageReceiveV1) -> None:
    message = data.event.message
    sender = data.event.sender
    open_id = sender.sender_id.open_id if sender and sender.sender_id else None

    if not seen_messages.add_if_new(message.message_id):
        logger.debug("Ignoring duplicate message_id=%s", message.message_id)
        return

    if is_stale_message(getattr(message, "create_time", None), app_config.lark.stale_message_seconds):
        logger.info("Ignoring stale message_id=%s", message.message_id)
        return

    if not is_authorized(app_config.lark, open_id, message.chat_id):
        logger.warning("Unauthorized message from open_id=%s chat_id=%s", open_id, message.chat_id)
        send_text_message(
            client,
            message.chat_type,
            message.chat_id,
            message.message_id,
            "暂无使用权限，请联系管理员将您的账号或群聊加入白名单。",
        )
        return

    text, error_reply = extract_user_text(message.message_type, message.content)
    if error_reply:
        send_text_message(client, message.chat_type, message.chat_id, message.message_id, error_reply)
        return
    if not text:
        return

    # /stop and /abort execute immediately outside the worker queue to terminate running turns.
    if text.strip().lower() in {"/stop", "/abort"}:
        aborted = backend_manager.get_active().abort_current()
        notice = "已发送中止信号，正在停止当前生成。" if aborted else "当前没有正在执行中的对话任务。"
        send_text_message(client, message.chat_type, message.chat_id, message.message_id, notice)
        return

    session_key = resolve_session_key(app_config.session_scope, message.chat_id, open_id)
    ensure_worker_started()
    message_queue.put((message.chat_type, message.chat_id, message.message_id, session_key, text))


def do_p2_card_action_trigger(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    return handle_card_action(data, backend_manager, client, app_config.lark)


def do_p2_application_bot_menu_v6(data: P2ApplicationBotMenuV6) -> None:
    handle_bot_menu(data, backend_manager, client, app_config.lark)


# 注册事件回调
# Register event handler.
event_handler = (
    lark.EventDispatcherHandler.builder("", "")
    .register_p2_im_message_receive_v1(do_p2_im_message_receive_v1)
    .register_p2_card_action_trigger(do_p2_card_action_trigger)
    .register_p2_application_bot_menu_v6(do_p2_application_bot_menu_v6)
    .build()
)


# 创建 LarkClient 对象，用于请求OpenAPI, 并创建 LarkWSClient 对象，用于使用长连接接收事件。
# Create LarkClient object for requesting OpenAPI, and create LarkWSClient object for receiving events using long connection.
client_builder = lark.Client.builder().app_id(app_config.lark.app_id).app_secret(app_config.lark.app_secret)
if app_config.lark.base_domain:
    client_builder = client_builder.domain(app_config.lark.base_domain)
client = client_builder.build()

ws_kwargs = {
    "event_handler": event_handler,
    "log_level": lark.LogLevel.DEBUG,
}
if app_config.lark.base_domain:
    ws_kwargs["domain"] = app_config.lark.base_domain
wsClient = lark.ws.Client(app_config.lark.app_id, app_config.lark.app_secret, **ws_kwargs)


def main():
    ensure_worker_started()
    active = backend_manager.get_active()
    active.refresh_models_async()
    logger.info(
        "Starting Feishu Agent Gateway (backend=%s, scope=%s, proxy=%s, stream_mode=%s, conversation_id=%s)",
        active.name,
        app_config.session_scope,
        active.http_proxy,
        app_config.lark.stream_mode,
        active.get_conversation_id("global") or "<new-on-first-message>",
    )
    # 启动长连接，并注册事件处理器。
    # Start long connection and register event handler.
    wsClient.start()


if __name__ == "__main__":
    main()
