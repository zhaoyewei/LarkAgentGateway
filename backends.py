from abc import ABC, abstractmethod
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Callable, Dict, List, Optional, Tuple

from config import AppConfig, BackendConfig, DEFAULT_AGY_PROXY

DEFAULT_AGY_MODELS: List[Tuple[str, str]] = [
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
]

DEFAULT_CLAUDE_MODELS: List[Tuple[str, str]] = [
    ("sonnet", "Claude Sonnet"),
    ("opus", "Claude Opus"),
    ("haiku", "Claude Haiku"),
]

DEFAULT_CODEX_MODELS: List[Tuple[str, str]] = [
    ("gpt-5", "GPT-5"),
    ("o3", "o3"),
]

ANTIGRAVITY_MODES: List[Tuple[str, str]] = [
    ("__default__", "默认策略 (default)"),
    ("auto", "auto（自动执行）"),
    ("accept-edits", "accept-edits（自动批准编辑）"),
    ("plan", "plan（仅规划只读）"),
]

_CONVERSATION_LINE_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\s+"
    r"(\S+\s+\S+)\s+"
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+"
    r"(\S+)\s+(.*)$"
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

logger = logging.getLogger(__name__)


class AgentBackendError(RuntimeError):
    """Raised when an agent backend fails to execute or parse output."""


class AgentAbortedError(AgentBackendError):
    """Raised when the user explicitly aborts an in-flight agent execution."""


def normalize_proxy_url(proxy: Optional[str]) -> Optional[str]:
    """Ensure a non-empty proxy address includes an HTTP scheme."""
    if not proxy:
        return None
    cleaned = proxy.strip()
    if not cleaned:
        return None
    if "://" not in cleaned:
        return f"http://{cleaned}"
    return cleaned


class SessionStore:
    """Thread-safe persistence for active conversation IDs and custom session aliases."""

    def __init__(self, sessions_dir: Optional[Path]) -> None:
        self.sessions_dir = sessions_dir
        self._lock = threading.Lock()
        self._sessions_file = (sessions_dir / "sessions.json") if sessions_dir else None
        self._aliases_file = (sessions_dir / "aliases.json") if sessions_dir else None

    @staticmethod
    def _read_json(path: Optional[Path]) -> Dict[str, str]:
        if not path or not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _write_json(path: Optional[Path], data: Dict[str, str]) -> None:
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _scope_key(backend_name: str, session_key: str) -> str:
        return f"{backend_name}:{session_key}"

    @staticmethod
    def _alias_key(backend_name: str, conversation_id: str) -> str:
        return f"{backend_name}:{conversation_id}"

    def get_conversation_id(self, backend_name: str, session_key: str) -> Optional[str]:
        with self._lock:
            data = self._read_json(self._sessions_file)
            val = data.get(self._scope_key(backend_name, session_key), "").strip()
            return val or None

    def set_conversation_id(
        self,
        backend_name: str,
        session_key: str,
        conversation_id: Optional[str],
    ) -> None:
        with self._lock:
            data = self._read_json(self._sessions_file)
            key = self._scope_key(backend_name, session_key)
            if conversation_id and conversation_id.strip():
                data[key] = conversation_id.strip()
            else:
                data.pop(key, None)
            self._write_json(self._sessions_file, data)

    def get_alias(self, backend_name: str, conversation_id: Optional[str]) -> Optional[str]:
        if not conversation_id:
            return None
        with self._lock:
            aliases = self._read_json(self._aliases_file)
            val = aliases.get(self._alias_key(backend_name, conversation_id), "").strip()
            return val or None

    def set_alias(self, backend_name: str, conversation_id: str, title: str) -> str:
        clean_title = title.strip()
        if not clean_title:
            raise AgentBackendError("会话名称不能为空。")
        with self._lock:
            aliases = self._read_json(self._aliases_file)
            aliases[self._alias_key(backend_name, conversation_id)] = clean_title
            self._write_json(self._aliases_file, aliases)
            return clean_title

    def list_aliases(self, backend_name: str) -> Dict[str, str]:
        prefix = f"{backend_name}:"
        with self._lock:
            aliases = self._read_json(self._aliases_file)
            return {
                k[len(prefix) :]: v
                for k, v in aliases.items()
                if k.startswith(prefix) and v.strip()
            }


class BaseAgentBackend(ABC):
    """Abstract CLI agent backend supporting shared sessions, streaming, and hot config."""

    def __init__(self, config: BackendConfig, store: Optional[SessionStore] = None) -> None:
        self.config = config
        self.name = config.name
        self.backend_type = config.type
        self.bin = self._resolve_bin(config.bin)
        self.workdir = config.workdir or os.getcwd()
        self.http_proxy = normalize_proxy_url(config.http_proxy)
        self.timeout = config.timeout
        self.auto_approve = config.auto_approve
        self.sandbox = config.sandbox
        self.extra_args = list(config.extra_args)
        self.extra_env = dict(config.env)
        self.default_prompt = config.default_prompt
        self.default_prompt_mode = config.default_prompt_mode
        self.legacy_session_file = Path(config.session_file) if config.session_file else None
        self.store = store or SessionStore(None)

        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._model = config.model
        self._mode = config.mode
        self._pinned_conversation_id = bool(config.initial_conversation_id)
        self._active_proc: Optional[subprocess.Popen] = None
        self._abort_requested = threading.Event()
        self._cached_models: List[Tuple[str, str]] = list(self._default_models())

        # Migrate or keep pinned/legacy conversation ID for global scope.
        self._ephemeral_sessions: Dict[str, str] = {}
        if config.initial_conversation_id:
            self._ephemeral_sessions["global"] = config.initial_conversation_id.strip()
        elif self.legacy_session_file and self.legacy_session_file.is_file():
            legacy_id = self.legacy_session_file.read_text(encoding="utf-8").strip()
            if legacy_id and not self.store.get_conversation_id(self.name, "global"):
                self._ephemeral_sessions["global"] = legacy_id
                self.store.set_conversation_id(self.name, "global", legacy_id)

    def _default_models(self) -> List[Tuple[str, str]]:
        return []

    def available_modes(self) -> List[Tuple[str, str]]:
        return [("__default__", "默认策略 (default)")]

    @property
    def model(self) -> Optional[str]:
        with self._state_lock:
            return self._model

    @property
    def mode(self) -> Optional[str]:
        with self._state_lock:
            return self._mode

    def set_model(self, model: Optional[str]) -> Optional[str]:
        cleaned = (model or "").strip()
        value = None if not cleaned or cleaned == "__default__" else cleaned
        with self._state_lock:
            self._model = value
            return self._model

    def set_mode(self, mode: Optional[str]) -> Optional[str]:
        cleaned = (mode or "").strip()
        value = None if not cleaned or cleaned == "__default__" else cleaned
        with self._state_lock:
            self._mode = value
            return self._mode

    def get_cached_models(self) -> List[Tuple[str, str]]:
        with self._state_lock:
            return list(self._cached_models)

    def get_conversation_id(self, session_key: str = "global") -> Optional[str]:
        with self._state_lock:
            if self._pinned_conversation_id and session_key == "global":
                return self._ephemeral_sessions.get("global")
            persisted = self.store.get_conversation_id(self.name, session_key)
            if persisted:
                return persisted
            return self._ephemeral_sessions.get(session_key)

    def set_conversation_id(
        self,
        conversation_id: Optional[str],
        session_key: str = "global",
    ) -> Optional[str]:
        cleaned = (conversation_id or "").strip() or None
        with self._state_lock:
            if session_key == "global":
                self._pinned_conversation_id = False
            if cleaned:
                self._ephemeral_sessions[session_key] = cleaned
            else:
                self._ephemeral_sessions.pop(session_key, None)
            self.store.set_conversation_id(self.name, session_key, cleaned)
            if session_key == "global" and self.legacy_session_file:
                if cleaned:
                    self.legacy_session_file.parent.mkdir(parents=True, exist_ok=True)
                    self.legacy_session_file.write_text(cleaned, encoding="utf-8")
                elif self.legacy_session_file.exists():
                    self.legacy_session_file.unlink()
            return cleaned

    def get_session_alias(self, conversation_id: Optional[str]) -> Optional[str]:
        return self.store.get_alias(self.name, conversation_id)

    def rename_conversation(
        self,
        new_title: str,
        conversation_id: Optional[str] = None,
        session_key: str = "global",
    ) -> Tuple[str, str]:
        target_id = (conversation_id or "").strip() or self.get_conversation_id(session_key)
        if not target_id:
            raise AgentBackendError("当前尚未建立会话，请先发送一条消息创建会话后再重命名。")
        saved_title = self.store.set_alias(self.name, target_id, new_title)
        return target_id, saved_title

    def reset(self, session_key: str = "global") -> None:
        self.set_conversation_id(None, session_key=session_key)

    @staticmethod
    def _resolve_bin(binary: str) -> str:
        if os.path.sep in binary:
            return binary
        found = shutil.which(binary)
        if found:
            return found
        local_bin = Path.home() / ".local" / "bin" / binary
        if local_bin.is_file() and os.access(local_bin, os.X_OK):
            return str(local_bin)
        return binary

    def _build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        local_bin_dir = str(Path.home() / ".local" / "bin")
        path_parts = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
        if local_bin_dir not in path_parts:
            env["PATH"] = os.pathsep.join([local_bin_dir, *path_parts]) if path_parts else local_bin_dir
        env.update(self.extra_env)
        if self.http_proxy:
            env["HTTP_PROXY"] = self.http_proxy
            env["HTTPS_PROXY"] = self.http_proxy
            env["http_proxy"] = self.http_proxy
            env["https_proxy"] = self.http_proxy
        return env

    def _prepare_prompt(self, prompt: str, conversation_id: Optional[str]) -> str:
        """Apply default_prompt when configured (either once on new session or always)."""
        cleaned = prompt.strip()
        if not self.default_prompt:
            return cleaned
        if self.default_prompt_mode == "always" or (
            self.default_prompt_mode == "once" and not conversation_id
        ):
            return f"{self.default_prompt.strip()}\n\n{cleaned}"
        return cleaned

    def abort_current(self) -> bool:
        """Terminate an active in-flight subprocess if one is running."""
        proc = self._active_proc
        if proc is None or proc.poll() is not None:
            return False
        self._abort_requested.set()
        try:
            proc.terminate()
        except OSError:
            pass
        return True

    @staticmethod
    def _is_conversation_not_found(error_text: str) -> bool:
        lower = (error_text or "").lower()
        return ("conversation" in lower or "session" in lower) and "not found" in lower

    @abstractmethod
    def _execute_turn(
        self,
        prompt: str,
        conversation_id: Optional[str],
        on_delta: Optional[Callable[[str], None]],
    ) -> Tuple[str, str]:
        """Run a single turn against the underlying CLI tool."""

    def _run_popen_lines(
        self,
        cmd: List[str],
        on_line: Callable[[str], None],
    ) -> Tuple[int, str]:
        """Run a streaming CLI command with timeout and /stop abort support."""
        self._abort_requested.clear()
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=self.workdir,
                env=self._build_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise AgentBackendError(
                f"找不到命令 '{self.bin}'，请确认对应工具已安装并在 PATH 中。"
            ) from exc

        self._active_proc = proc
        timed_out = threading.Event()
        timer = threading.Timer(self.timeout, lambda: (timed_out.set(), proc.kill()))
        timer.daemon = True
        timer.start()

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self._abort_requested.is_set():
                    break
                on_line(raw_line)
            stderr_text = proc.stderr.read().strip() if proc.stderr else ""
            returncode = proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            self._active_proc = None

        if self._abort_requested.is_set():
            raise AgentAbortedError("已中止当前对话生成。")
        if timed_out.is_set():
            raise AgentBackendError(f"{self.name} 响应超时（超过 {self.timeout} 秒）。")
        return returncode, stderr_text

    def send(
        self,
        prompt: str,
        session_key: str = "global",
        on_delta: Optional[Callable[[str], None]] = None,
    ) -> Tuple[str, str]:
        """Send a prompt to the backend session and return (response, conversation_id)."""
        cleaned_prompt = (prompt or "").strip()
        if not cleaned_prompt:
            raise AgentBackendError("消息内容为空，无法发送。")

        with self._run_lock:
            current_conv_id = self.get_conversation_id(session_key)
            with self._state_lock:
                pinned = self._pinned_conversation_id and session_key == "global"

            try:
                effective_prompt = self._prepare_prompt(cleaned_prompt, current_conv_id)
                response_text, conv_id = self._execute_turn(
                    effective_prompt,
                    current_conv_id,
                    on_delta,
                )
            except AgentAbortedError:
                raise
            except AgentBackendError as exc:
                if (
                    current_conv_id
                    and not pinned
                    and self._is_conversation_not_found(str(exc))
                ):
                    logger.warning(
                        "Saved conversation %s for backend %s not found, starting fresh.",
                        current_conv_id,
                        self.name,
                    )
                    self.set_conversation_id(None, session_key=session_key)
                    effective_prompt = self._prepare_prompt(cleaned_prompt, None)
                    response_text, conv_id = self._execute_turn(effective_prompt, None, on_delta)
                else:
                    raise

            self.set_conversation_id(conv_id, session_key=session_key)
            return response_text, conv_id

    def refresh_models(self, timeout: int = 10) -> List[Tuple[str, str]]:
        return self.get_cached_models()

    def refresh_models_async(self) -> None:
        threading.Thread(
            target=self.refresh_models,
            name=f"{self.name}-models-refresh",
            daemon=True,
        ).start()

    def list_conversations(self, limit: int = 10, timeout: int = 5) -> List[Tuple[str, str]]:
        """List known conversations, defaulting to local alias store."""
        aliases = self.store.list_aliases(self.name)
        return [(cid, f"{title} ({cid[:8]})") for cid, title in list(aliases.items())[:limit]]


class AntigravityBackend(BaseAgentBackend):
    """Adapter for Antigravity CLI (`agy`)."""

    def _default_models(self) -> List[Tuple[str, str]]:
        return list(DEFAULT_AGY_MODELS)

    def available_modes(self) -> List[Tuple[str, str]]:
        return list(ANTIGRAVITY_MODES)

    def _build_command(
        self,
        prompt: str,
        conversation_id: Optional[str],
        output_format: str = "json",
    ) -> List[str]:
        cmd = [
            self.bin,
            "--output-format",
            output_format,
        ]
        if self.auto_approve:
            cmd.append("--dangerously-skip-permissions")
        if self.sandbox:
            cmd.append("--sandbox")
        if self.model:
            cmd.extend(["--model", self.model])
        if self.mode:
            cmd.extend(["--mode", self.mode])
        if conversation_id:
            cmd.extend(["--resume", conversation_id])
        cmd.extend(self.extra_args)
        cmd.append(f"--print={prompt}")
        return cmd

    @staticmethod
    def _parse_json_payload(stdout: str) -> Optional[dict]:
        text = (stdout or "").strip()
        if not text:
            return None
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if not candidate.startswith("{"):
                continue
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def _execute_turn(
        self,
        prompt: str,
        conversation_id: Optional[str],
        on_delta: Optional[Callable[[str], None]],
    ) -> Tuple[str, str]:
        output_format = "stream-json" if on_delta is not None else "json"
        cmd = self._build_command(prompt, conversation_id, output_format=output_format)

        if on_delta is None:
            raw_lines: List[str] = []
            returncode, stderr_text = self._run_popen_lines(cmd, raw_lines.append)
            stdout = "".join(raw_lines)
            payload = self._parse_json_payload(stdout)
            if payload is None:
                detail = (stderr_text or stdout).strip()
                raise AgentBackendError(
                    f"agy 返回了非 JSON 输出 (exit={returncode}): {detail or 'empty output'}"
                )
            status = payload.get("status")
            if returncode != 0 or (status and status != "SUCCESS"):
                err_msg = payload.get("error") or stderr_text or f"status={status}"
                raise AgentBackendError(err_msg)
            new_conv_id = payload.get("conversation_id") or conversation_id
            if not new_conv_id:
                raise AgentBackendError("agy 输出中缺少 conversation_id。")
            return str(payload.get("response") or "").strip(), str(new_conv_id)

        stream_conv_id = conversation_id
        accumulated_parts: List[str] = []
        result_payload: Optional[dict] = None
        non_json_lines: List[str] = []

        def handle_line(raw_line: str) -> None:
            nonlocal stream_conv_id, result_payload
            line = raw_line.strip()
            if not line:
                return
            if not line.startswith("{"):
                non_json_lines.append(line)
                return
            try:
                event_obj = json.loads(line)
            except json.JSONDecodeError:
                non_json_lines.append(line)
                return
            if not isinstance(event_obj, dict):
                return

            event_type = event_obj.get("event")
            if event_type == "init":
                stream_conv_id = event_obj.get("conversation_id") or stream_conv_id
            elif event_type == "step_update":
                step = event_obj.get("step_update") or {}
                if step.get("conversation_id"):
                    stream_conv_id = step["conversation_id"]
                if step.get("step_type") == "agent_response" and step.get("text_delta"):
                    accumulated_parts.append(str(step["text_delta"]))
                    on_delta("".join(accumulated_parts))
            elif event_type == "result":
                res = event_obj.get("result")
                if isinstance(res, dict):
                    result_payload = res
            elif "status" in event_obj and "conversation_id" in event_obj:
                result_payload = event_obj

        returncode, stderr_text = self._run_popen_lines(cmd, handle_line)
        if result_payload is None:
            detail = stderr_text or "\n".join(non_json_lines).strip()
            raise AgentBackendError(
                f"agy 未返回结果事件 (exit={returncode}): {detail or 'empty output'}"
            )
        status = result_payload.get("status")
        if returncode != 0 or (status and status != "SUCCESS"):
            err_msg = result_payload.get("error") or stderr_text or f"status={status}"
            raise AgentBackendError(err_msg)
        new_conv_id = result_payload.get("conversation_id") or stream_conv_id
        if not new_conv_id:
            raise AgentBackendError("agy 输出中缺少 conversation_id。")
        final_response = result_payload.get("response")
        if final_response is None or not str(final_response).strip():
            final_response = "".join(accumulated_parts)
        return str(final_response).strip(), str(new_conv_id)

    def refresh_models(self, timeout: int = 10) -> List[Tuple[str, str]]:
        try:
            completed = subprocess.run(
                [self.bin, "models"],
                cwd=self.workdir,
                env=self._build_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except Exception as exc:
            logger.debug("Failed to refresh agy models: %s", exc)
            return self.get_cached_models()

        if completed.returncode != 0:
            return self.get_cached_models()

        parsed: List[Tuple[str, str]] = []
        for raw in (completed.stdout or "").splitlines():
            clean = _ANSI_ESCAPE_RE.sub("", raw).strip()
            if not clean or "Fetching available models" in clean:
                continue
            parts = re.split(r"\s{2,}", clean, maxsplit=1)
            if len(parts) == 2 and parts[0] and " " not in parts[0]:
                parsed.append((parts[0].strip(), parts[1].strip()))
        if parsed:
            with self._state_lock:
                self._cached_models = parsed
        return self.get_cached_models()

    def list_conversations(self, limit: int = 10, timeout: int = 5) -> List[Tuple[str, str]]:
        aliases = self.store.list_aliases(self.name)
        try:
            completed = subprocess.run(
                [self.bin, "conversations", "list", "--limit", "0"],
                cwd=self.workdir,
                env=self._build_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except Exception as exc:
            logger.debug("Failed to list agy conversations: %s", exc)
            return super().list_conversations(limit=limit, timeout=timeout)

        if completed.returncode != 0:
            return super().list_conversations(limit=limit, timeout=timeout)

        entries: List[Tuple[str, str, str]] = []
        for raw in (completed.stdout or "").splitlines():
            match = _CONVERSATION_LINE_RE.match(raw.strip())
            if not match:
                continue
            conv_id, _size, modified, _status, title = match.groups()
            display_title = aliases.get(conv_id) or (title or "(untitled)").strip()
            if len(display_title) > 36:
                display_title = display_title[:33] + "..."
            entries.append((modified, conv_id, f"{display_title} ({modified})"))

        entries.sort(key=lambda item: item[0], reverse=True)
        return [(conv_id, label) for _, conv_id, label in entries[:limit]]


class ClaudeBackend(BaseAgentBackend):
    """Adapter for Anthropic Claude Code CLI (`claude`)."""

    def _default_models(self) -> List[Tuple[str, str]]:
        return list(DEFAULT_CLAUDE_MODELS)

    def available_modes(self) -> List[Tuple[str, str]]:
        return [
            ("__default__", "默认策略 (default)"),
            ("default", "default"),
            ("acceptEdits", "acceptEdits"),
            ("plan", "plan"),
        ]

    def _prepare_prompt(self, prompt: str, conversation_id: Optional[str]) -> str:
        # Claude Code accepts --append-system-prompt directly when available; if configured
        # as 'once', only pass via prompt when resuming isn't active or let flag handle it.
        return prompt.strip()

    def _execute_turn(
        self,
        prompt: str,
        conversation_id: Optional[str],
        on_delta: Optional[Callable[[str], None]],
    ) -> Tuple[str, str]:
        cmd = [self.bin, "-p", prompt, "--output-format", "stream-json", "--verbose"]
        if self.auto_approve:
            cmd.append("--dangerously-skip-permissions")
        if self.model:
            cmd.extend(["--model", self.model])
        if self.mode:
            cmd.extend(["--permission-mode", self.mode])
        if self.default_prompt and (
            self.default_prompt_mode == "always" or not conversation_id
        ):
            cmd.extend(["--append-system-prompt", self.default_prompt])
        if conversation_id:
            cmd.extend(["--resume", conversation_id])
        cmd.extend(self.extra_args)

        session_id = conversation_id or ""
        parts: List[str] = []
        final_result: Optional[str] = None

        def handle_line(raw_line: str) -> None:
            nonlocal session_id, final_result
            line = raw_line.strip()
            if not line.startswith("{"):
                return
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return
            if obj.get("session_id"):
                session_id = str(obj["session_id"])
            if obj.get("type") == "assistant":
                msg = obj.get("message") or {}
                for block in msg.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                        text_val = str(block["text"])
                        parts.append(text_val)
                        if on_delta:
                            on_delta("".join(parts))
            elif obj.get("type") == "result":
                if obj.get("is_error"):
                    raise AgentBackendError(str(obj.get("result") or "Claude CLI execution error"))
                if obj.get("result") is not None:
                    final_result = str(obj["result"])

        returncode, stderr_text = self._run_popen_lines(cmd, handle_line)
        if returncode != 0 and final_result is None:
            raise AgentBackendError(stderr_text or f"claude exited with code {returncode}")
        output = (final_result if final_result is not None else "".join(parts)).strip()
        if not session_id:
            session_id = "claude-default"
        return output, session_id


class CodexBackend(BaseAgentBackend):
    """Adapter for OpenAI Codex CLI (`codex`)."""

    def _default_models(self) -> List[Tuple[str, str]]:
        return list(DEFAULT_CODEX_MODELS)

    def _execute_turn(
        self,
        prompt: str,
        conversation_id: Optional[str],
        on_delta: Optional[Callable[[str], None]],
    ) -> Tuple[str, str]:
        if conversation_id:
            cmd = [self.bin, "exec", "resume", conversation_id, "--json"]
        else:
            cmd = [self.bin, "exec", "--json"]
        if self.auto_approve:
            cmd.append("--full-auto")
        if self.model:
            cmd.extend(["--model", self.model])
        cmd.extend(self.extra_args)
        cmd.append(prompt)

        thread_id = conversation_id or ""
        messages: List[str] = []

        def handle_line(raw_line: str) -> None:
            nonlocal thread_id
            line = raw_line.strip()
            if not line.startswith("{"):
                return
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return
            if obj.get("type") == "thread.started" and obj.get("thread_id"):
                thread_id = str(obj["thread_id"])
            elif obj.get("type") == "item.completed":
                item = obj.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    messages.append(str(item["text"]))
                    if on_delta:
                        on_delta("\n\n".join(messages))

        returncode, stderr_text = self._run_popen_lines(cmd, handle_line)
        if returncode != 0 and not messages:
            raise AgentBackendError(stderr_text or f"codex exited with code {returncode}")
        if not thread_id:
            thread_id = "codex-default"
        return "\n\n".join(messages).strip(), thread_id


class GenericCliBackend(BaseAgentBackend):
    """Simple fallback adapter for any custom CLI command."""

    def _execute_turn(
        self,
        prompt: str,
        conversation_id: Optional[str],
        on_delta: Optional[Callable[[str], None]],
    ) -> Tuple[str, str]:
        cmd = [self.bin, *self.extra_args, prompt]
        lines: List[str] = []

        def handle_line(raw_line: str) -> None:
            lines.append(raw_line)
            if on_delta:
                on_delta("".join(lines))

        returncode, stderr_text = self._run_popen_lines(cmd, handle_line)
        output = "".join(lines).strip()
        if returncode != 0:
            raise AgentBackendError(stderr_text or output or f"{self.bin} exited with {returncode}")
        return output, conversation_id or f"{self.name}-default"


def create_backend(config: BackendConfig, store: SessionStore) -> BaseAgentBackend:
    """Instantiate the appropriate adapter for a BackendConfig."""
    btype = config.type.lower()
    if btype == "antigravity":
        return AntigravityBackend(config, store=store)
    if btype == "claude":
        return ClaudeBackend(config, store=store)
    if btype == "codex":
        return CodexBackend(config, store=store)
    return GenericCliBackend(config, store=store)


class BackendManager:
    """Registry managing multiple configured CLI backends and runtime switching."""

    def __init__(self, app_config: AppConfig) -> None:
        self._lock = threading.Lock()
        self.app_config = app_config
        self.store = SessionStore(Path(app_config.sessions_dir) if app_config.sessions_dir else None)
        self._backends: Dict[str, BaseAgentBackend] = {
            name: create_backend(cfg, self.store)
            for name, cfg in app_config.backends.items()
        }
        self._active_name = app_config.active_backend

    def get_active(self) -> BaseAgentBackend:
        with self._lock:
            return self._backends[self._active_name]

    def get_active_name(self) -> str:
        with self._lock:
            return self._active_name

    def list_backends(self) -> List[Tuple[str, str]]:
        with self._lock:
            return [(name, f"{name} ({b.backend_type})") for name, b in self._backends.items()]

    def set_active(self, name: str) -> BaseAgentBackend:
        with self._lock:
            if name not in self._backends:
                raise AgentBackendError(f"未找到后端配置: {name}")
            self._active_name = name
            return self._backends[name]

    def reload(self, new_config: AppConfig) -> BaseAgentBackend:
        with self._lock:
            prev_active = self._active_name
            self.app_config = new_config
            self.store = SessionStore(
                Path(new_config.sessions_dir) if new_config.sessions_dir else None
            )
            self._backends = {
                name: create_backend(cfg, self.store)
                for name, cfg in new_config.backends.items()
            }
            if prev_active in self._backends:
                self._active_name = prev_active
            else:
                self._active_name = new_config.active_backend
            return self._backends[self._active_name]


# Backward-compatible aliases for callers importing AgySession directly.
AgySessionError = AgentBackendError
DEFAULT_MODELS = DEFAULT_AGY_MODELS
AVAILABLE_MODES = ANTIGRAVITY_MODES
DEFAULT_AGY_TIMEOUT = 300


class AgySession(AntigravityBackend):
    """Backward-compatible wrapper around AntigravityBackend."""

    def __init__(
        self,
        agy_bin: str = "agy",
        workdir: Optional[str] = None,
        session_file: Optional[str] = None,
        initial_conversation_id: Optional[str] = None,
        http_proxy: Optional[str] = DEFAULT_AGY_PROXY,
        timeout: int = DEFAULT_AGY_TIMEOUT,
        model: Optional[str] = None,
        mode: Optional[str] = None,
    ) -> None:
        cfg = BackendConfig(
            name="antigravity",
            type="antigravity",
            bin=agy_bin,
            workdir=workdir or os.getcwd(),
            http_proxy=http_proxy,
            model=model,
            mode=mode,
            timeout=timeout,
            auto_approve=True,
            session_file=session_file,
            initial_conversation_id=initial_conversation_id,
        )
        super().__init__(cfg, store=SessionStore(None))

    @property
    def conversation_id(self) -> Optional[str]:
        return self.get_conversation_id("global")
