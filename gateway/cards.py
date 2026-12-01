import json
from typing import Any, Dict, List, Optional, Tuple

from gateway.backends import BackendManager, BaseAgentBackend
from gateway.config import LarkConfig

CARDKIT_MARKDOWN_ELEMENT_ID = "markdown_1"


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


def find_unclosed_fence(chunk: str) -> Optional[str]:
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
        open_fence = find_unclosed_fence(current)
        if open_fence is not None:
            current = f"{current}\n```"
        balanced.append(current)
        carry_fence = open_fence
    return balanced


def format_stream_preview(partial_text: str, max_chars: int = 4000, with_cursor: bool = True) -> str:
    """Keep live streaming card markdown valid and within single-card limits."""
    max_preview = max(max_chars - 80, 200)
    if len(partial_text) > max_preview:
        preview = partial_text[:max_preview].rstrip()
        if find_unclosed_fence(preview) is not None:
            preview = f"{preview}\n```"
        return f"{preview}\n\n> ⏳ 输出较长，完成后将自动分段补全…"

    if find_unclosed_fence(partial_text) is not None:
        return f"{partial_text}\n```"
    return f"{partial_text} ▍" if with_cursor else partial_text


def callback_button(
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
                                callback_button("控制菜单", {"action": "open_menu", "source": "reply"})
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [
                                callback_button("新建会话", {"action": "new_session", "source": "reply"})
                            ],
                        },
                    ],
                },
            ]
        )

    config: Dict[str, Any] = {"update_multi": True, "streaming_mode": streaming_mode}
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
    element: Dict[str, Any] = {
        "tag": "select_static",
        "placeholder": {"tag": "plain_text", "content": placeholder},
        "options": [
            {"text": {"tag": "plain_text", "content": label}, "value": val}
            for val, label in options
        ],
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


def format_session_label(backend: BaseAgentBackend, session_key: str) -> str:
    conv_id = backend.get_conversation_id(session_key)
    if not conv_id:
        return "尚未创建（发送任意消息后自动创建）"
    alias = backend.get_session_alias(conv_id)
    return f"{alias} (`{conv_id}`)" if alias else f"`{conv_id}`"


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

    stream_label = (
        "关闭"
        if lark_cfg.stream_mode == "off"
        else ("CardKit 打字机" if lark_cfg.stream_mode == "cardkit" else "Patch 节流")
    )

    status_md = (
        f"**当前工具**: `{backend.name}` (`{backend.backend_type}`)\n"
        f"**当前会话**: {format_session_label(backend, session_key)}\n"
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
                    "placeholder": {"tag": "plain_text", "content": "输入当前会话新名称..."},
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
                        callback_button(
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
                        callback_button(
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
                        callback_button(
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
