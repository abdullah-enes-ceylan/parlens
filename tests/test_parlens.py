"""Unit tests for Parlens."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from parlens.config import BridgeConfig, load_config  # noqa: E402
from parlens.npm_tools import extract_local_urls  # noqa: E402
from parlens.room import RoomManager, resolve_targets  # noqa: E402
from parlens.runner import AgyRunner, BridgeError, is_quota_error  # noqa: E402
from parlens.viewer import ViewerStore, start_viewer_in_background  # noqa: E402


class TestConfigAndValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.proj = self.root / "demo-project"
        self.proj.mkdir()
        self.fake_agy = self.root / "agy.exe"
        self.fake_agy.write_text("stub", encoding="utf-8")
        self.cfg = BridgeConfig(
            agy_path=str(self.fake_agy),
            allowed_roots=[self.root],
            fallback_models=["gemini-flash", "gemini-pro"],
            blocked_model_patterns=["argon"],
            log_dir=self.root / "logs",
        )
        self.runner = AgyRunner(self.cfg)

    def tearDown(self) -> None:
        self.runner.cleanup_all()
        self.tmp.cleanup()

    def test_validate_rejects_outside_root(self) -> None:
        outside = self.root.parent
        with self.assertRaises(BridgeError):
            self.runner.validate_request("hello", str(outside), None, "plan", None)

    def test_validate_rejects_blocked_model(self) -> None:
        with self.assertRaises(BridgeError):
            self.runner.validate_request("hello", str(self.proj), "gemini-argon-1", "plan", None)

    def test_validate_rejects_bad_uuid(self) -> None:
        with self.assertRaises(BridgeError):
            self.runner.validate_request("hello", str(self.proj), None, "plan", "not-a-uuid")

    def test_validate_accepts_valid_request(self) -> None:
        cwd = self.runner.validate_request(
            "summarize",
            str(self.proj),
            "gemini-flash",
            "plan",
            "12345678-1234-1234-1234-123456789abc",
        )
        self.assertEqual(cwd, self.proj)

    def test_quota_fallback_retries_next_model(self) -> None:
        events: list[dict] = []
        runner = AgyRunner(self.cfg, on_event=events.append)
        calls: list[str] = []

        def fake_exec(cmd, cwd, timeout_s, job=None):
            model = cmd[cmd.index("--model") + 1] if "--model" in cmd else "default"
            calls.append(model)
            if len(calls) == 1:
                return 1, "", "Error 429: RESOURCE_EXHAUSTED quota exceeded"
            payload = json.dumps({
                "status": "SUCCESS",
                "conversation_id": "12345678-1234-1234-1234-123456789abc",
                "response": "Fallback worked!",
                "usage": {"total_tokens": 100, "cache_read_tokens": 40},
            })
            return 0, payload, ""

        with mock.patch.object(runner, "_exec_process", side_effect=fake_exec):
            out = runner.ask_sync(
                "test prompt",
                str(self.proj),
                model="primary-model",
                mode="plan",
                caller_model="claude-opus-4-6",
            )

        self.assertIn("Fallback worked!", out)
        self.assertNotIn("test prompt", out)  # prompt is not echoed back to the caller
        self.assertEqual(calls, ["primary-model", "gemini-flash"])
        self.assertEqual(events[0].get("caller_model"), "claude-opus-4-6")
        self.assertTrue(any(e.get("event") == "fallback" for e in events))
        self.assertTrue(runner._is_cooling_down("primary-model"))
        runner.cleanup_all()

    def _capture_agy_cmd(self, cfg: BridgeConfig, prompt: str) -> list[str]:
        runner = AgyRunner(cfg)
        seen: list[list[str]] = []

        def fake_exec(cmd, cwd, timeout_s, job=None):
            seen.append(list(cmd))
            return 0, json.dumps({"status": "SUCCESS", "response": "ok", "usage": {}}), ""

        with mock.patch.object(runner, "_exec_process", side_effect=fake_exec):
            runner.ask_sync(prompt, str(self.proj), mode="plan")
        runner.cleanup_all()
        return seen[0]

    def test_leading_slash_prompt_is_neutralized_by_default(self) -> None:
        cmd = self._capture_agy_cmd(self.cfg, "  /model gemini-pro")
        sent = cmd[cmd.index("--print") + 1]
        self.assertFalse(sent.lstrip().startswith("/"))  # agy won't run it as a command
        self.assertTrue(sent.endswith("  /model gemini-pro"))  # original text preserved
        # --disable-slash-commands must NOT be used: agy then ignores --mode plan.
        self.assertNotIn("--disable-slash-commands", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")

    def test_normal_prompt_is_unchanged(self) -> None:
        cmd = self._capture_agy_cmd(self.cfg, "Review src/a.py (see /tmp/x)")
        self.assertEqual(cmd[cmd.index("--print") + 1], "Review src/a.py (see /tmp/x)")

    def test_slash_commands_can_be_allowed_explicitly(self) -> None:
        import dataclasses

        cfg = dataclasses.replace(self.cfg, allow_agy_slash_commands=True)
        cmd = self._capture_agy_cmd(cfg, "/help")
        self.assertEqual(cmd[cmd.index("--print") + 1], "/help")

    def test_prompt_mentioning_quota_does_not_trigger_fallback(self) -> None:
        runner = AgyRunner(self.cfg)
        calls: list[str] = []

        def fake_exec(cmd, cwd, timeout_s, job=None):
            calls.append(cmd[cmd.index("--model") + 1] if "--model" in cmd else "default")
            return 1, "", "SyntaxError: unexpected token"

        with mock.patch.object(runner, "_exec_process", side_effect=fake_exec):
            with self.assertRaises(BridgeError):
                runner.ask_sync(
                    "Fix the 429 rate limit handling; we hit quota capacity issues",
                    str(self.proj),
                    model="primary-model",
                    mode="plan",
                )

        self.assertEqual(calls, ["primary-model"])
        self.assertFalse(runner._is_cooling_down("primary-model"))
        runner.cleanup_all()

    def test_non_success_quota_status_triggers_fallback(self) -> None:
        runner = AgyRunner(self.cfg)
        calls: list[str] = []

        def fake_exec(cmd, cwd, timeout_s, job=None):
            calls.append(cmd[cmd.index("--model") + 1] if "--model" in cmd else "default")
            if len(calls) == 1:
                return 0, json.dumps({"status": "ERROR", "response": "RESOURCE_EXHAUSTED: quota exceeded"}), ""
            return 0, json.dumps({"status": "SUCCESS", "response": "ok", "usage": {}}), ""

        with mock.patch.object(runner, "_exec_process", side_effect=fake_exec):
            out = runner.ask_sync("hello", str(self.proj), model="primary-model", mode="plan")

        self.assertIn("ok", out)
        self.assertEqual(calls, ["primary-model", "gemini-flash"])
        self.assertTrue(runner._is_cooling_down("primary-model"))
        runner.cleanup_all()

    def test_is_quota_error(self) -> None:
        self.assertTrue(is_quota_error("HTTP 429 Too Many Requests"))
        self.assertTrue(is_quota_error("RESOURCE_EXHAUSTED"))
        self.assertFalse(is_quota_error("SyntaxError: unexpected token"))

    def test_extract_local_urls(self) -> None:
        sample = "  ➜  Local:   http://localhost:5173/\n  ➜  Also: http://127.0.0.1:3000/app)"
        self.assertEqual(
            extract_local_urls(sample),
            ["http://localhost:5173/", "http://127.0.0.1:3000/app"],
        )

    def test_load_config_from_file(self) -> None:
        cfg_file = self.root / "custom.json"
        cfg_file.write_text(
            json.dumps({
                "allowed_roots": [str(self.root)],
                "enable_npm_tools": False,
                "viewer_port": 9999,
            }),
            encoding="utf-8",
        )
        loaded = load_config(cfg_file)
        self.assertFalse(loaded.enable_npm_tools)
        self.assertEqual(loaded.viewer_port, 9999)
        self.assertIn(self.root, loaded.allowed_roots)

    def test_env_prefixes_new_wins_legacy_still_works(self) -> None:
        cfg_file = self.root / "env.json"
        cfg_file.write_text(json.dumps({"allowed_roots": [str(self.root)]}), encoding="utf-8")
        legacy_only = {"AGY_LENS_VIEWER_PORT": "7001", "AGY_BRIDGE_ENABLE_NPM": "0"}
        with mock.patch.dict("os.environ", legacy_only, clear=False):
            cfg = load_config(cfg_file)
        self.assertEqual(cfg.viewer_port, 7001)
        self.assertFalse(cfg.enable_npm_tools)
        both = {"PARLENS_VIEWER_PORT": "7002", "AGY_LENS_VIEWER_PORT": "7001"}
        with mock.patch.dict("os.environ", both, clear=False):
            self.assertEqual(load_config(cfg_file).viewer_port, 7002)

    def test_config_home_falls_back_to_legacy_dir(self) -> None:
        from parlens.config import default_config_home

        fake_home = self.root / "home"
        fake_home.mkdir()
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            self.assertEqual(default_config_home(), fake_home / ".parlens")
            (fake_home / ".agy-lens").mkdir()
            self.assertEqual(default_config_home(), fake_home / ".agy-lens")  # only legacy exists
            (fake_home / ".parlens").mkdir()
            self.assertEqual(default_config_home(), fake_home / ".parlens")  # new one wins

    def test_legacy_agy_lens_module_alias(self) -> None:
        import agy_lens
        import parlens

        self.assertEqual(agy_lens.__version__, parlens.__version__)


class TestViewerStoreAndHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self.tmp.name) / "logs"
        self.store = ViewerStore(self.log_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_incremental_read_and_stats(self) -> None:
        self.store.append_event({
            "event": "request",
            "turn_id": "t1",
            "folder": "C:/proj/app",
            "model": "gemini-flash",
            "mode": "plan",
            "text": "hello",
        })
        ev1, off1, seq1 = self.store.read_events_from_offset(0, 0)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(seq1, 1)

        self.store.append_event({
            "event": "response",
            "turn_id": "t1",
            "folder": "C:/proj/app",
            "model": "gemini-flash",
            "mode": "plan",
            "conversation_id": "12345678-1234-1234-1234-123456789abc",
            "status": "SUCCESS",
            "elapsed_s": 2.5,
            "tokens": 1000,
            "cache_tokens": 250,
            "text": "world",
        })
        ev2, off2, seq2 = self.store.read_events_from_offset(off1, seq1)
        self.assertEqual(len(ev2), 1)
        self.assertEqual(seq2, 2)
        self.assertGreater(off2, off1)

        stats = self.store.compute_stats()
        self.assertEqual(stats["requests"], 1)
        self.assertEqual(stats["responses"], 1)
        self.assertEqual(stats["total_tokens"], 1000)
        self.assertEqual(stats["cache_hit_pct"], 20.0)
        self.assertEqual(stats["sessions"], 1)

        convs = self.store.list_conversations()
        self.assertEqual(len(convs), 1)
        self.assertEqual(convs[0]["count"], 2)

    def test_viewer_http_endpoints(self) -> None:
        (self.log_dir / "demo-dev.log").write_text("ready on http://localhost:5173\n", encoding="utf-8")
        srv = start_viewer_in_background(self.store, host="127.0.0.1", port=0)
        self.assertIsNotNone(srv)
        assert srv is not None
        port = srv.server_address[1]
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as r:
                data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(data["ok"])
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=3) as r:
                stats = json.loads(r.read().decode("utf-8"))
                self.assertIn("total_tokens", stats)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/npm-logs", timeout=3) as r:
                logs = json.loads(r.read().decode("utf-8"))
                self.assertEqual(logs[0]["name"], "demo-dev.log")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/npm-logs/demo-dev.log", timeout=3) as r:
                self.assertIn("localhost:5173", r.read().decode("utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()

    def _seed_two_conversations(self) -> None:
        conv_a = "aaaaaaaa-0000-0000-0000-000000000001"
        conv_b = "bbbbbbbb-0000-0000-0000-000000000002"
        # Conversation A: brand-new (request has no conversation_id yet), then the response names it.
        self.store.append_event({"event": "request", "turn_id": "t1", "folder": "C:/p/alpha", "text": "first question A"})
        self.store.append_event({"event": "fallback", "turn_id": "t1", "folder": "C:/p/alpha", "text": "fb"})
        self.store.append_event({"event": "response", "turn_id": "t1", "conversation_id": conv_a,
                                 "folder": "C:/p/alpha", "status": "SUCCESS", "tokens": 100,
                                 "cache_tokens": 50, "elapsed_s": 2.0, "model": "m1", "text": "answer A"})
        # Conversation B, newer, with an error.
        self.store.append_event({"event": "request", "turn_id": "t2", "folder": "C:/p/beta", "text": "question B"})
        self.store.append_event({"event": "error", "turn_id": "t2", "folder": "C:/p/beta", "text": "boom"})
        self.store.append_event({"event": "response", "turn_id": "t3", "conversation_id": conv_b,
                                 "folder": "C:/p/beta", "status": "SUCCESS", "tokens": 10, "text": "answer B"})
        self.conv_a, self.conv_b = conv_a, conv_b

    def test_conversation_index_lists_and_loads_lazily(self) -> None:
        self._seed_two_conversations()
        page = self.store.conversation_page(limit=10)
        keys = [c["key"] for c in page["items"]]
        # t2 never got a conversation id, so it stays its own "turn:" group; newest first.
        self.assertEqual(keys, [self.conv_b, "turn:t2", self.conv_a])
        self.assertEqual(page["total"], 3)
        self.assertEqual(page["folders"], ["alpha", "beta"])
        self.assertEqual(page["last_seq"], 6)
        a = next(c for c in page["items"] if c["key"] == self.conv_a)
        self.assertEqual(a["count"], 3)  # request + fallback merged in from turn:t1
        self.assertEqual(a["preview"], "first question A")
        self.assertNotIn("spans", a)  # summaries carry no message text / spans

        events = self.store.conversation_events(self.conv_a)
        self.assertEqual([e["event"] for e in events], ["request", "fallback", "response"])
        self.assertTrue(all(e["_conv"] == self.conv_a for e in events))
        # A merged-away placeholder key still resolves to the real conversation.
        self.assertEqual(len(self.store.conversation_events("turn:t1")), 3)

        # Paging and filters
        self.assertEqual(len(self.store.conversation_page(limit=1)["items"]), 1)
        self.assertEqual([c["key"] for c in self.store.conversation_page(folder="alpha")["items"]], [self.conv_a])
        self.assertEqual([c["key"] for c in self.store.conversation_page(kind="ERRORS")["items"]], ["turn:t2"])
        self.assertEqual([c["key"] for c in self.store.conversation_page(kind="FALLBACKS")["items"]], [self.conv_a])
        self.assertEqual([c["key"] for c in self.store.conversation_page(query="question b")["items"]], ["turn:t2"])

    def test_index_is_incremental_and_stats_match(self) -> None:
        self._seed_two_conversations()
        stats1 = self.store.compute_stats()
        self.assertEqual(stats1["requests"], 2)
        self.assertEqual(stats1["responses"], 2)
        self.assertEqual(stats1["errors"], 1)
        self.assertEqual(stats1["total_tokens"], 110)
        self.assertEqual(stats1["sessions"], 2)

        offset_before = self.store._index.offset
        self.store.append_event({"event": "request", "conversation_id": self.conv_a, "turn_id": "t9",
                                 "folder": "C:/p/alpha", "text": "follow-up"})
        self.store.refresh_index()
        self.assertGreater(self.store._index.offset, offset_before)
        self.assertEqual(self.store.compute_stats()["requests"], 3)
        self.assertEqual(self.store.conversation_page()["items"][0]["key"], self.conv_a)

        convs = self.store.list_conversations()
        self.assertEqual({c["conversation_id"] for c in convs}, {self.conv_a, self.conv_b})

        # Truncation / rotation triggers a clean rebuild.
        self.store.chat_jsonl.write_text("", encoding="utf-8")
        self.assertEqual(self.store.conversation_page()["total"], 0)
        self.assertIsNone(self.store.offset_after_seq(5))

    def test_conversation_http_api_and_sse_since(self) -> None:
        self._seed_two_conversations()
        srv = start_viewer_in_background(self.store, host="127.0.0.1", port=0)
        assert srv is not None
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/api/conversations?limit=2", timeout=3) as r:
                page = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(page["items"]), 2)
            self.assertEqual(page["total"], 3)
            enc = urllib.parse.quote(self.conv_a, safe="")
            with urllib.request.urlopen(f"{base}/api/conversations/{enc}/events", timeout=3) as r:
                evs = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(evs), 3)

            # SSE with ?since=<last_seq> must not replay history, only new events.
            import http.client
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", f"/events?since={page['last_seq']}", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            self.store.append_event({"event": "request", "turn_id": "t7", "folder": "C:/p/gamma", "text": "live one"})
            buf = b""
            deadline = time.monotonic() + 5
            while b"\n\n" not in buf and time.monotonic() < deadline:
                buf += resp.fp.readline()
            conn.close()
            data_line = next(l for l in buf.decode("utf-8").splitlines() if l.startswith("data: "))
            ev = json.loads(data_line[len("data: "):])
            self.assertEqual(ev["text"], "live one")
            self.assertEqual(ev["_seq"], page["last_seq"] + 1)
            self.assertEqual(ev["_conv"], "turn:t7")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_viewer_rejects_rebinding_and_cross_site_requests(self) -> None:
        import http.client

        srv = start_viewer_in_background(self.store, host="127.0.0.1", port=0)
        assert srv is not None
        port = srv.server_address[1]

        def call(method: str, headers: dict[str, str], body: str | None = None) -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                path = "/api/stats" if method == "GET" else "/api/jobs/unknown/cancel"
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()

        good_host = {"Host": f"127.0.0.1:{port}"}
        json_hdr = {"Content-Type": "application/json"}
        try:
            # DNS rebinding: foreign Host header is refused even for reads.
            self.assertEqual(call("GET", {"Host": f"evil.example:{port}"}), 403)
            self.assertEqual(call("GET", {"Host": f"localhost:{port}"}), 200)
            # Cross-site form/simple POSTs are refused.
            self.assertEqual(call("POST", {**good_host, "Content-Type": "text/plain"}, "{}"), 403)
            self.assertEqual(call("POST", {**good_host, **json_hdr, "Origin": "https://evil.example"}, "{}"), 403)
            self.assertEqual(call("POST", {**good_host, **json_hdr, "Origin": "http://127.0.0.1:1"}, "{}"), 403)
            self.assertEqual(call("POST", {**good_host, **json_hdr, "Sec-Fetch-Site": "cross-site"}, "{}"), 403)
            # Same-origin JSON POST passes the guard (404 = unknown job, not forbidden).
            self.assertEqual(
                call("POST", {**good_host, **json_hdr, "Origin": f"http://127.0.0.1:{port}"}, "{}"), 404
            )
            self.assertEqual(call("POST", {**good_host, **json_hdr}, "{}"), 404)
        finally:
            srv.shutdown()
            srv.server_close()


class TestRoomManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.proj = self.root / "room-proj"
        self.proj.mkdir()
        self.fake_agy = self.root / "agy.exe"
        self.fake_agy.write_text("stub", encoding="utf-8")
        self.cfg = BridgeConfig(
            agy_path=str(self.fake_agy),
            allowed_roots=[self.root],
            log_dir=self.root / "logs",
        )
        self.runner = AgyRunner(self.cfg)
        self.rooms = RoomManager(self.cfg, self.runner)

    def tearDown(self) -> None:
        self.rooms.cleanup_all()
        self.runner.cleanup_all()
        self.tmp.cleanup()

    def test_resolve_targets(self) -> None:
        self.assertEqual(resolve_targets("hey @agy check this"), {"agy"})
        self.assertEqual(resolve_targets("hey @claude and @gemini"), {"claude", "agy"})
        self.assertEqual(resolve_targets("@herkes bakın"), {"claude", "agy"})
        self.assertEqual(resolve_targets("note only", explicit_target="none"), set())

    def test_create_and_post_room_messages(self) -> None:
        room = self.rooms.create_room("PR Review", str(self.proj), mode="plan")
        rid = room["room_id"]
        self.rooms.post_user_message(rid, "Welcome everyone", target="none")
        self.rooms.post_agent_message_from_mcp(rid, "Claude here!", sender="claude", model="claude-opus-4-6")
        msgs = self.rooms.get_messages(rid)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["sender"], "user")
        self.assertEqual(msgs[1]["sender"], "claude")
        self.assertEqual(msgs[1]["model"], "claude-opus-4-6")

    def test_room_context_sends_only_delta_when_resuming(self) -> None:
        room = self.rooms.create_room("Delta", str(self.proj), mode="plan")
        rid = room["room_id"]
        self.rooms.post_user_message(rid, "OLD user question", target="none")
        self.rooms.post_agent_message_from_mcp(rid, "OLD antigravity answer", sender="antigravity")

        # First turn (no session yet): full transcript is sent.
        full, last_seq = self.rooms._build_room_context(rid, "Antigravity", own_sender="antigravity")
        self.assertIn("OLD user question", full)
        self.assertEqual(last_seq, 2)

        # New messages arrive after Antigravity's last turn.
        self.rooms.post_agent_message_from_mcp(rid, "NEW claude remark", sender="claude")
        self.rooms.post_user_message(rid, "NEW user follow-up", target="none")

        delta, last_seq2 = self.rooms._build_room_context(
            rid, "Antigravity", own_sender="antigravity", since_seq=last_seq
        )
        self.assertNotIn("OLD user question", delta)
        self.assertNotIn("OLD antigravity answer", delta)
        self.assertIn("NEW claude remark", delta)
        self.assertIn("NEW user follow-up", delta)
        self.assertEqual(last_seq2, 4)

    def _seed_resumable_room(self) -> str:
        room = self.rooms.create_room("Resume", str(self.proj), mode="plan")
        rid = room["room_id"]
        self.rooms.post_user_message(rid, "OLD context message", target="none")
        self.rooms._update_room_meta(
            rid, agy_conversation_id="11111111-1111-1111-1111-111111111111", agy_last_seq=1
        )
        self.rooms.post_user_message(rid, "NEW question", target="none")
        return rid

    def test_agy_resume_failure_retries_with_fresh_session(self) -> None:
        rid = self._seed_resumable_room()
        starts: list[dict] = []
        new_conv = "22222222-2222-2222-2222-222222222222"

        def fake_start(**kw):
            starts.append(kw)
            return f"job{len(starts)}"

        def fake_result(job_id, wait_s=40):
            if job_id == "job1":
                raise BridgeError("job_id=job1 | status=ERROR\nconversation not found")
            return "DONE", f"[conversation_id={new_conv} | status=SUCCESS]\n<<< Antigravity response:\nhello room"

        with mock.patch.object(self.runner, "start_job", side_effect=fake_start), \
             mock.patch.object(self.runner, "get_job_result", side_effect=fake_result):
            self.rooms._run_agy_turn(rid, self.rooms.get_room(rid))

        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[0]["conversation_id"], "11111111-1111-1111-1111-111111111111")
        self.assertNotIn("OLD context message", starts[0]["prompt"])  # delta on resume
        self.assertIsNone(starts[1]["conversation_id"])
        self.assertIn("OLD context message", starts[1]["prompt"])  # full transcript on retry
        meta = self.rooms.get_room(rid)
        self.assertEqual(meta["agy_conversation_id"], new_conv)
        self.assertEqual(self.rooms.get_messages(rid)[-1]["text"], "hello room")
        self.assertEqual(self.rooms._agy_jobs.get(rid), [])

    def test_agy_cancel_is_not_retried(self) -> None:
        rid = self._seed_resumable_room()
        starts: list[dict] = []

        def fake_start(**kw):
            starts.append(kw)
            return "job1"

        with mock.patch.object(self.runner, "start_job", side_effect=fake_start), \
             mock.patch.object(self.runner, "get_job_result",
                               side_effect=BridgeError("job_id=job1 | status=CANCELLED")):
            self.rooms._run_agy_turn(rid, self.rooms.get_room(rid))

        self.assertEqual(len(starts), 1)
        self.assertEqual(self.rooms.get_messages(rid)[-1]["status"], "ERROR")

    def test_error_notices_are_kept_but_shortened(self) -> None:
        room = self.rooms.create_room("Errs", str(self.proj), mode="plan")
        rid = room["room_id"]
        self.rooms._append_message(rid, {"sender": "system", "text": "Waiting for Claude via MCP"})
        self.rooms._append_message(rid, {"sender": "system", "status": "ERROR", "text": "boom " + "x" * 2000})
        ctx, _ = self.rooms._build_room_context(rid, "Claude", own_sender="claude")
        self.assertNotIn("Waiting for Claude", ctx)
        self.assertIn("boom", ctx)
        self.assertLess(len(ctx), 1500)


if __name__ == "__main__":
    unittest.main()
