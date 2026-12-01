from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from typing import Any, Dict, List, Optional

DEFAULT_AGY_PROXY = "http://127.0.0.1:7890"
DEFAULT_TIMEOUT = 300
DEFAULT_CARDKIT_STREAM_INTERVAL = 0.25
DEFAULT_PATCH_STREAM_INTERVAL = 0.6


def parse_bool(value: Any, default: bool = False) -> bool:
    """Parse boolean values from TOML values or environment strings."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() not in {"0", "false", "no", "off", ""}


def parse_float(value: Any, default: float) -> float:
    """Parse positive float values safely."""
    if value is None:
        return default
    try:
        parsed = float(value)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


def parse_int(value: Any, default: int) -> int:
    """Parse positive integer values safely."""
    if value is None:
        return default
    try:
        parsed = int(value)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


def parse_non_negative_int(value: Any, default: int) -> int:
    """Parse non-negative integer values safely."""
    if value is None:
        return default
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else default
    except (TypeError, ValueError):
        return default


def parse_str_list(value: Any) -> List[str]:
    """Normalize comma-separated strings or lists into a clean list of strings."""
    if not value:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def load_dotenv_file(dotenv_path: Path) -> Dict[str, str]:
    """Load key=value pairs from a .env file without overriding existing os.environ."""
    loaded: Dict[str, str] = {}
    if not dotenv_path.is_file():
        return loaded
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        loaded[key] = val
        os.environ.setdefault(key, val)
    return loaded


@dataclass
class LarkConfig:
    app_id: str = ""
    app_secret: str = ""
    base_domain: Optional[str] = None
    reply_format: str = "markdown"
    stream_mode: str = "cardkit"
    stream_interval: float = DEFAULT_CARDKIT_STREAM_INTERVAL
    max_reply_chars: int = 4000
    stale_message_seconds: int = 180
    allowed_open_ids: List[str] = field(default_factory=list)
    allowed_chat_ids: List[str] = field(default_factory=list)


@dataclass
class BackendConfig:
    name: str
    type: str = "antigravity"
    bin: str = "agy"
    workdir: str = ""
    http_proxy: Optional[str] = None
    model: Optional[str] = None
    mode: Optional[str] = None
    default_prompt: Optional[str] = None
    default_prompt_mode: str = "once"
    timeout: int = DEFAULT_TIMEOUT
    auto_approve: bool = True
    sandbox: bool = False
    extra_args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    session_file: Optional[str] = None
    initial_conversation_id: Optional[str] = None


@dataclass
class AppConfig:
    active_backend: str = "antigravity"
    session_scope: str = "global"
    sessions_dir: str = ""
    config_path: Optional[str] = None
    lark: LarkConfig = field(default_factory=LarkConfig)
    backends: Dict[str, BackendConfig] = field(default_factory=dict)


def _default_backends(base_dir: Path) -> Dict[str, BackendConfig]:
    return {
        "antigravity": BackendConfig(
            name="antigravity",
            type="antigravity",
            bin="agy",
            workdir=str(base_dir),
            http_proxy=DEFAULT_AGY_PROXY,
            auto_approve=True,
            session_file=str(base_dir / ".agy_session_id"),
        )
    }


def _resolve_config_path(base_dir: Path, explicit_path: Optional[str] = None) -> Optional[Path]:
    env_path = explicit_path or os.getenv("CONFIG_PATH")
    if env_path:
        p = Path(env_path)
        return p if p.is_absolute() else (base_dir / p)
    local_cfg = base_dir / "config.toml"
    if local_cfg.is_file():
        return local_cfg
    example_cfg = base_dir / "config.example.toml"
    if example_cfg.is_file():
        return example_cfg
    return None


def _build_backend_config(name: str, raw: Dict[str, Any], base_dir: Path) -> BackendConfig:
    backend_type = str(raw.get("type") or name).strip().lower()
    default_bin = {
        "antigravity": "agy",
        "codex": "codex",
        "claude": "claude",
    }.get(backend_type, name)

    raw_workdir = str(raw.get("workdir") or "").strip()
    if raw_workdir:
        workdir_path = Path(raw_workdir)
        resolved_workdir = str(workdir_path if workdir_path.is_absolute() else (base_dir / workdir_path))
    else:
        resolved_workdir = os.getcwd()

    raw_env = raw.get("env") or {}
    env_dict = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}

    default_prompt_mode = str(raw.get("default_prompt_mode") or "once").strip().lower()
    if default_prompt_mode not in {"once", "always"}:
        default_prompt_mode = "once"

    raw_session_file = str(raw.get("session_file") or "").strip() or None
    if raw_session_file:
        sf_path = Path(raw_session_file)
        raw_session_file = str(sf_path if sf_path.is_absolute() else (base_dir / sf_path))

    return BackendConfig(
        name=name,
        type=backend_type,
        bin=str(raw.get("bin") or default_bin).strip(),
        workdir=resolved_workdir,
        http_proxy=(str(raw["http_proxy"]).strip() or None) if raw.get("http_proxy") is not None else None,
        model=(str(raw["model"]).strip() or None) if raw.get("model") is not None else None,
        mode=(str(raw["mode"]).strip() or None) if raw.get("mode") is not None else None,
        default_prompt=(str(raw["default_prompt"]).strip() or None) if raw.get("default_prompt") is not None else None,
        default_prompt_mode=default_prompt_mode,
        timeout=parse_int(raw.get("timeout"), DEFAULT_TIMEOUT),
        auto_approve=parse_bool(raw.get("auto_approve"), True),
        sandbox=parse_bool(raw.get("sandbox"), False),
        extra_args=parse_str_list(raw.get("extra_args")),
        env=env_dict,
        session_file=raw_session_file,
        initial_conversation_id=(
            (str(raw["conversation_id"]).strip() or None) if raw.get("conversation_id") is not None else None
        ),
    )


def load_app_config(
    base_dir: Optional[Path] = None,
    config_path: Optional[str] = None,
    dotenv_path: Optional[Path] = None,
) -> AppConfig:
    """Load .env, TOML config file, and environment variable overrides into AppConfig."""
    resolved_base = (base_dir or Path(__file__).resolve().parent).resolve()
    load_dotenv_file(dotenv_path or (resolved_base / ".env"))

    cfg_path = _resolve_config_path(resolved_base, explicit_path=config_path)
    raw_data: Dict[str, Any] = {}
    if cfg_path and cfg_path.is_file():
        with cfg_path.open("rb") as fh:
            raw_data = tomllib.load(fh)

    raw_lark = raw_data.get("lark") or {}
    stream_mode = str(
        os.getenv("AGY_STREAM_MODE")
        or os.getenv("LARK_STREAM_MODE")
        or raw_lark.get("stream_mode")
        or "cardkit"
    ).strip().lower()
    if os.getenv("AGY_STREAMING") is not None and not parse_bool(os.getenv("AGY_STREAMING"), True):
        stream_mode = "off"
    if stream_mode not in {"cardkit", "patch", "off"}:
        stream_mode = "cardkit"

    default_interval = (
        DEFAULT_CARDKIT_STREAM_INTERVAL if stream_mode == "cardkit" else DEFAULT_PATCH_STREAM_INTERVAL
    )
    stream_interval = parse_float(
        os.getenv("AGY_STREAM_INTERVAL") or os.getenv("LARK_STREAM_INTERVAL") or raw_lark.get("stream_interval"),
        default_interval,
    )

    allowed_open_ids = parse_str_list(os.getenv("LARK_ALLOWED_OPEN_IDS") or raw_lark.get("allowed_open_ids"))
    allowed_chat_ids = parse_str_list(os.getenv("LARK_ALLOWED_CHAT_IDS") or raw_lark.get("allowed_chat_ids"))

    lark_cfg = LarkConfig(
        app_id=(os.getenv("APP_ID") or str(raw_lark.get("app_id") or "")).strip(),
        app_secret=(os.getenv("APP_SECRET") or str(raw_lark.get("app_secret") or "")).strip(),
        base_domain=(os.getenv("BASE_DOMAIN") or str(raw_lark.get("base_domain") or "")).strip() or None,
        reply_format=str(
            os.getenv("AGY_REPLY_FORMAT")
            or os.getenv("LARK_REPLY_FORMAT")
            or raw_lark.get("reply_format")
            or "markdown"
        ).strip().lower(),
        stream_mode=stream_mode,
        stream_interval=stream_interval,
        max_reply_chars=parse_int(raw_lark.get("max_reply_chars"), 4000),
        stale_message_seconds=parse_non_negative_int(
            os.getenv("LARK_STALE_MESSAGE_SECONDS") or raw_lark.get("stale_message_seconds"),
            180,
        ),
        allowed_open_ids=allowed_open_ids,
        allowed_chat_ids=allowed_chat_ids,
    )

    backends: Dict[str, BackendConfig] = {}
    raw_backends = raw_data.get("backends") or {}
    if isinstance(raw_backends, dict):
        for b_name, b_raw in raw_backends.items():
            if isinstance(b_raw, dict):
                backends[str(b_name)] = _build_backend_config(str(b_name), b_raw, resolved_base)

    if not backends:
        backends = _default_backends(resolved_base)

    # Apply legacy AGY_* env overrides onto the antigravity backend for backward compatibility.
    if "antigravity" in backends:
        agy_cfg = backends["antigravity"]
        if os.getenv("AGY_BIN"):
            agy_cfg.bin = os.getenv("AGY_BIN", agy_cfg.bin)
        if os.getenv("AGY_WORKDIR"):
            agy_cfg.workdir = os.getenv("AGY_WORKDIR", agy_cfg.workdir)
        if os.getenv("AGY_HTTP_PROXY") is not None:
            agy_cfg.http_proxy = os.getenv("AGY_HTTP_PROXY", "").strip() or None
        elif not agy_cfg.http_proxy:
            agy_cfg.http_proxy = DEFAULT_AGY_PROXY
        if os.getenv("AGY_MODEL"):
            agy_cfg.model = os.getenv("AGY_MODEL", "").strip() or None
        if os.getenv("AGY_MODE"):
            agy_cfg.mode = os.getenv("AGY_MODE", "").strip() or None
        if os.getenv("AGY_TIMEOUT"):
            agy_cfg.timeout = parse_int(os.getenv("AGY_TIMEOUT"), agy_cfg.timeout)
        if os.getenv("AGY_SESSION_FILE"):
            agy_cfg.session_file = os.getenv("AGY_SESSION_FILE")
        if os.getenv("AGY_CONVERSATION_ID"):
            agy_cfg.initial_conversation_id = os.getenv("AGY_CONVERSATION_ID")

    active_backend = str(
        os.getenv("ACTIVE_BACKEND") or raw_data.get("active_backend") or next(iter(backends))
    ).strip()
    if active_backend not in backends:
        active_backend = next(iter(backends))

    session_scope = str(
        os.getenv("SESSION_SCOPE") or raw_data.get("session_scope") or "global"
    ).strip().lower()
    if session_scope not in {"global", "chat", "user"}:
        session_scope = "global"

    raw_sessions_dir = str(raw_data.get("sessions_dir") or ".sessions").strip()
    sdir_path = Path(raw_sessions_dir)
    sessions_dir = str(sdir_path if sdir_path.is_absolute() else (resolved_base / sdir_path))

    return AppConfig(
        active_backend=active_backend,
        session_scope=session_scope,
        sessions_dir=sessions_dir,
        config_path=str(cfg_path) if cfg_path else None,
        lark=lark_cfg,
        backends=backends,
    )
