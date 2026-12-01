import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy_session import AgySession, AgySessionError, DEFAULT_AGY_PROXY, normalize_proxy_url  # noqa: E402
from backends import (  # noqa: E402
    AgentAbortedError,
    BackendManager,
    ClaudeBackend,
    CodexBackend,
    SessionStore,
)
from config import BackendConfig, LarkConfig, load_app_config  # noqa: E402
import main as bot_main  # noqa: E402


class TestConfigAndBackends(unittest.TestCase):
    def test_load_app_config_reads_dotenv_and_toml(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            (base / ".env").write_text(
                "APP_ID=cli_test_id\nAPP_SECRET=sec_test\nBASE_DOMAIN=https://open.feishu.cn\n",
                encoding="utf-8",
            )
            (base / "config.toml").write_text(
                '\n'.join([
                    'active_backend = "antigravity"',
                    'session_scope = "chat"',
                    '[lark]',
                    'stream_mode = "patch"',
                    'allowed_open_ids = ["ou_123"]',
                    '[backends.antigravity]',
                    'type = "antigravity"',
                    'bin = "agy"',
                    'http_proxy = "127.0.0.1:7890"',
                    'default_prompt = "Use Chinese"',
                    'default_prompt_mode = "once"',
                ]),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {}, clear=True):
                cfg = load_app_config(base_dir=base)

            self.assertEqual(cfg.lark.app_id, "cli_test_id")
            self.assertEqual(cfg.lark.app_secret, "sec_test")
            self.assertEqual(cfg.lark.stream_mode, "patch")
            self.assertEqual(cfg.lark.allowed_open_ids, ["ou_123"])
            self.assertEqual(cfg.session_scope, "chat")
            self.assertEqual(cfg.backends["antigravity"].default_prompt, "Use Chinese")
            self.assertEqual(cfg.backends["antigravity"].http_proxy, "127.0.0.1:7890")

    def test_normalize_proxy_url(self):
        self.assertEqual(normalize_proxy_url("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(normalize_proxy_url("http://127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertIsNone(normalize_proxy_url(""))

    def test_shared_session_reuses_conversation_and_injects_default_prompt_once(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            store = SessionStore(base / ".sessions")
            cfg = BackendConfig(
                name="antigravity",
                type="antigravity",
                bin="agy",
                workdir=tmpdir,
                http_proxy=DEFAULT_AGY_PROXY,
                default_prompt="System instruction",
                default_prompt_mode="once",
                session_file=str(base / ".agy_session_id"),
            )
            from backends import AntigravityBackend

            backend = AntigravityBackend(cfg, store=store)
            calls = []

            def fake_popen(cmd, cwd, env, stdin, stdout, stderr, text, bufsize):
                calls.append((cmd, env))
                payload = json.dumps({
                    "conversation_id": "conv-123",
                    "status": "SUCCESS",
                    "response": "reply",
                })
                proc = MagicMock()
                proc.stdout = io.StringIO(payload + "\n")
                proc.stderr = io.StringIO("")
                proc.wait.return_value = 0
                proc.poll.return_value = 0
                return proc

            with patch("backends.subprocess.Popen", side_effect=fake_popen):
                _, c1 = backend.send("hello")
                _, c2 = backend.send("-follow up")

            self.assertEqual(c1, "conv-123")
            self.assertEqual(c2, "conv-123")
            # First turn includes default_prompt; second turn resumes without repeating it.
            self.assertEqual(calls[0][0][-1], "--print=System instruction\n\nhello")
            self.assertEqual(calls[1][0][-1], "--print=-follow up")
            self.assertIn("--resume", calls[1][0])
            self.assertEqual(calls[0][1]["HTTP_PROXY"], DEFAULT_AGY_PROXY)

    def test_rename_conversation_persists_and_shows_in_list(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            store = SessionStore(base / ".sessions")
            cfg = BackendConfig(name="antigravity", type="antigravity", bin="agy", workdir=tmpdir)
            from backends import AntigravityBackend

            backend = AntigravityBackend(cfg, store=store)
            conv_uuid = "11111111-1111-1111-1111-111111111111"
            backend.set_conversation_id(conv_uuid, session_key="global")
            cid, alias = backend.rename_conversation("飞书网关调试")
            self.assertEqual(cid, conv_uuid)
            self.assertEqual(alias, "飞书网关调试")

            convs_out = (
                "Saved conversations: 1\n\n"
                "ID                                    SIZE      MODIFIED          STATUS  TITLE\n"
                f"{conv_uuid}  1.0 MB    2026-12-01 18:00  idle    Original Title\n"
            )
            with patch("backends.subprocess.run", return_value=MagicMock(returncode=0, stdout=convs_out)):
                listed = backend.list_conversations(limit=5)
            self.assertEqual(listed[0][0], conv_uuid)
            self.assertIn("飞书网关调试", listed[0][1])

    def test_streaming_session_emits_deltas_and_saves_conversation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / ".agy_session_id"
            session = AgySession(session_file=str(session_file))

            ndjson = "\n".join([
                json.dumps({"event": "init", "conversation_id": "conv-stream-1"}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "Hello "}}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "world!"}}),
                json.dumps({"event": "result", "result": {"conversation_id": "conv-stream-1", "status": "SUCCESS", "response": "Hello world!\n"}}),
            ]) + "\n"

            mock_proc = MagicMock()
            mock_proc.stdout = io.StringIO(ndjson)
            mock_proc.stderr = io.StringIO("")
            mock_proc.wait.return_value = 0
            mock_proc.poll.return_value = 0

            deltas = []
            with patch("backends.subprocess.Popen", return_value=mock_proc) as popen_mock:
                reply, conv = session.send("hi", on_delta=deltas.append)

            self.assertEqual(deltas, ["Hello ", "Hello world!"])
            self.assertEqual(reply, "Hello world!")
            self.assertEqual(conv, "conv-stream-1")
            self.assertEqual(session_file.read_text(encoding="utf-8"), "conv-stream-1")
            self.assertIn("stream-json", popen_mock.call_args.args[0])

    def test_claude_and_codex_adapters_parse_streams(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SessionStore(Path(tmpdir))
            claude = ClaudeBackend(
                BackendConfig(name="claude", type="claude", bin="claude", workdir=tmpdir, default_prompt="Be brief"),
                store=store,
            )
            claude_ndjson = "\n".join([
                json.dumps({"type": "assistant", "session_id": "cl-1", "message": {"content": [{"type": "text", "text": "Hi "}]}}),
                json.dumps({"type": "result", "session_id": "cl-1", "result": "Hi from Claude"}),
            ]) + "\n"
            proc1 = MagicMock(stdout=io.StringIO(claude_ndjson), stderr=io.StringIO(""))
            proc1.wait.return_value = 0
            proc1.poll.return_value = 0
            with patch("backends.subprocess.Popen", return_value=proc1) as p_mock:
                out1, sid1 = claude.send("hello")
            self.assertEqual(out1, "Hi from Claude")
            self.assertEqual(sid1, "cl-1")
            self.assertIn("--append-system-prompt", p_mock.call_args.args[0])

            codex = CodexBackend(
                BackendConfig(name="codex", type="codex", bin="codex", workdir=tmpdir),
                store=store,
            )
            codex_ndjson = "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "cx-1"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Hi from Codex"}}),
            ]) + "\n"
            proc2 = MagicMock(stdout=io.StringIO(codex_ndjson), stderr=io.StringIO(""))
            proc2.wait.return_value = 0
            proc2.poll.return_value = 0
            with patch("backends.subprocess.Popen", return_value=proc2):
                out2, sid2 = codex.send("hello")
            self.assertEqual(out2, "Hi from Codex")
            self.assertEqual(sid2, "cx-1")

    def test_self_heals_when_persisted_conversation_not_found(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / ".agy_session_id"
            session_file.write_text("stale-conv-id", encoding="utf-8")
            session = AgySession(session_file=str(session_file))

            calls = []

            def fake_popen(cmd, **kwargs):
                calls.append(cmd)
                if len(calls) == 1:
                    proc = MagicMock(
                        stdout=io.StringIO(json.dumps({
                            "conversation_id": "stale-conv-id",
                            "status": "ERROR",
                            "error": 'conversation "stale-conv-id" not found',
                        }) + "\n"),
                        stderr=io.StringIO('error: conversation "stale-conv-id" not found'),
                    )
                    proc.wait.return_value = 1
                    proc.poll.return_value = 1
                    return proc
                proc = MagicMock(
                    stdout=io.StringIO(json.dumps({
                        "conversation_id": "fresh-conv-id",
                        "status": "SUCCESS",
                        "response": "recovered",
                    }) + "\n"),
                    stderr=io.StringIO(""),
                )
                proc.wait.return_value = 0
                proc.poll.return_value = 0
                return proc

            with patch("backends.subprocess.Popen", side_effect=fake_popen):
                reply, conv = session.send("ping")

            self.assertEqual(reply, "recovered")
            self.assertEqual(conv, "fresh-conv-id")

    def test_resolve_bin_falls_back_to_local_bin(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            agy_exec = local_bin / "agy"
            agy_exec.write_text("#!/bin/sh\n", encoding="utf-8")
            agy_exec.chmod(0o755)

            with patch("backends.shutil.which", return_value=None), patch(
                "backends.Path.home", return_value=fake_home
            ):
                session = AgySession(agy_bin="agy")
                env = session._build_env()
                self.assertEqual(session.bin, str(agy_exec))
                self.assertIn(str(local_bin), env["PATH"].split(":"))

    def test_feishu_permissions_json_is_valid(self):
        perm_file = Path(__file__).resolve().with_name("feishu_permissions.json")
        data = json.loads(perm_file.read_text(encoding="utf-8"))
        self.assertIn("cardkit:card:write", data["scopes"]["tenant"])
        self.assertIn("im:message:send_as_bot", data["scopes"]["tenant"])


class TestBotGateway(unittest.TestCase):
    def _make_manager(self, tmpdir: str, stream_mode: str = "cardkit") -> tuple:
        base = Path(tmpdir)
        (base / "config.toml").write_text(
            '\n'.join([
                'active_backend = "antigravity"',
                'session_scope = "global"',
                f'sessions_dir = "{base / ".sessions"}"',
                '[lark]',
                f'stream_mode = "{stream_mode}"',
                'stream_interval = 0.0',
                '[backends.antigravity]',
                'type = "antigravity"',
                'bin = "agy"',
                'http_proxy = "http://127.0.0.1:7890"',
                '[backends.claude]',
                'type = "claude"',
                'bin = "claude"',
            ]),
            encoding="utf-8",
        )
        cfg = load_app_config(base_dir=base, config_path=str(base / "config.toml"))
        return BackendManager(cfg), cfg

    def test_authorization_and_stale_checks(self):
        cfg = LarkConfig(allowed_open_ids=["ou_ok"], allowed_chat_ids=["oc_ok"], stale_message_seconds=60)
        self.assertTrue(bot_main.is_authorized(cfg, "ou_ok", "oc_other"))
        self.assertTrue(bot_main.is_authorized(cfg, "ou_other", "oc_ok"))
        self.assertFalse(bot_main.is_authorized(cfg, "ou_bad", "oc_bad"))

        old_ms = str(int((time.time() - 120) * 1000))
        fresh_ms = str(int((time.time() - 5) * 1000))
        self.assertTrue(bot_main.is_stale_message(old_ms, 60))
        self.assertFalse(bot_main.is_stale_message(fresh_ms, 60))

    def test_cardkit_streaming_and_rename_form(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            manager, cfg = self._make_manager(tmpdir, stream_mode="cardkit")
            active = manager.get_active()

            def fake_send(prompt, session_key="global", on_delta=None):
                if on_delta:
                    on_delta("Hello ")
                    on_delta("Hello CardKit")
                active.set_conversation_id("conv-ck-1", session_key=session_key)
                return ("Hello **CardKit**!", "conv-ck-1")

            mock_client = MagicMock()
            ck_create_resp = MagicMock(success=lambda: True, data=MagicMock(card_id="card_abc"))
            mock_client.cardkit.v1.card.create.return_value = ck_create_resp
            im_create_resp = MagicMock(success=lambda: True, data=MagicMock(message_id="om_ck_1"))
            mock_client.im.v1.message.create.return_value = im_create_resp
            ok_resp = MagicMock(success=lambda: True)
            mock_client.cardkit.v1.card_element.content.return_value = ok_resp
            mock_client.cardkit.v1.card.settings.return_value = ok_resp

            with patch.object(active, "send", side_effect=fake_send):
                bot_main.process_queued_item(
                    ("p2p", "chat-1", "msg-1", "global", "hi"),
                    manager,
                    mock_client,
                    cfg.lark,
                )

            mock_client.cardkit.v1.card.create.assert_called_once()
            settings_call = mock_client.cardkit.v1.card.settings.call_args.args[0]
            self.assertEqual(json.loads(settings_call.request_body.settings), {"streaming_mode": False})

            # Test /rename text command
            bot_main.process_queued_item(
                ("p2p", "chat-1", "msg-2", "global", "/rename 测试别名"),
                manager,
                mock_client,
                cfg.lark,
            )
            self.assertEqual(active.get_session_alias("conv-ck-1"), "测试别名")

            # Test rename via interactive card form submission
            trigger = MagicMock()
            trigger.event.operator.open_id = "ou_1"
            trigger.event.context.open_chat_id = "chat-1"
            trigger.event.action.value = {}
            trigger.event.action.name = "rename_submit_btn"
            trigger.event.action.form_value = {"session_title": "表单新名称"}
            trigger.event.action.option = None

            with patch.object(active, "list_conversations", return_value=[]):
                resp = bot_main.handle_card_action(trigger, manager, mock_client, cfg.lark)
            self.assertEqual(resp.toast.type, "success")
            self.assertEqual(active.get_session_alias("conv-ck-1"), "表单新名称")

            # Test switching backend via card callback
            trigger2 = MagicMock()
            trigger2.event.operator.open_id = "ou_1"
            trigger2.event.context.open_chat_id = "chat-1"
            trigger2.event.action.value = {"action": "set_backend"}
            trigger2.event.action.name = ""
            trigger2.event.action.form_value = {}
            trigger2.event.action.option = "claude"
            resp2 = bot_main.handle_card_action(trigger2, manager, mock_client, cfg.lark)
            self.assertEqual(resp2.toast.type, "success")
            self.assertEqual(manager.get_active_name(), "claude")

    def test_split_markdown_chunks_balances_code_fences(self):
        text = "```python\nline1\nline2\nline3\n```"
        chunks = bot_main.split_markdown_chunks(text, max_chars=20)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertIsNone(bot_main._find_unclosed_fence(chunk))
        self.assertTrue(chunks[1].startswith("```python\n"))

    def test_abort_current_terminates_active_process(self):
        session = AgySession()
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        session._active_proc = mock_proc
        self.assertTrue(session.abort_current())
        self.assertTrue(session._abort_requested.is_set())
        mock_proc.terminate.assert_called_once()
        session._active_proc = None
        self.assertFalse(session.abort_current())


if __name__ == "__main__":
    unittest.main()
