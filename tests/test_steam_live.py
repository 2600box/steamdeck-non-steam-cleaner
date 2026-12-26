# tests/test_steam_live.py
"""Exercise the local protocol and game removal without connecting to Steam."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

from deckcleanlib import steam_live as live
from deckcleanlib.fs import Refusal
from deckcleanlib.removal import execute
from deckcleanlib.shortcut_edit import SteamRunning
from test_deckclean import A, Fixture, write
from test_shortcut_edit import unreal_game


class FakeSteam(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/json":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(self.server.targets).encode())
            return
        if self.path != "/devtools/page/123":
            self.send_error(404)
            return
        key = self.headers["Sec-WebSocket-Key"]
        challenge = key.encode() + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(challenge).digest()).decode())
        self.end_headers()
        opcode, size = self.rfile.read(2)
        assert opcode == 129 and size & 128
        size &= 127
        if size in (126, 127):
            size = int.from_bytes(self.rfile.read(2 if size == 126 else 8), "big")
        mask = self.rfile.read(4)
        request = json.loads(bytes(c ^ mask[i % 4] for i, c in enumerate(self.rfile.read(size))))
        assert request["method"] == "Runtime.evaluate" and request["params"]["awaitPromise"]
        expression = request["params"]["expression"]
        args = json.loads(expression[len(live._ACTION) + 1:-1])
        self.server.calls.append(args)
        response = self.server.respond(args)
        data = json.dumps({"id": 1, "result": {"result": {"value": response}}}).encode()
        # A DevTools event and fragmented reply must be handled independently.
        self.wfile.write(b'\x81\x02{}\x01\x02' + data[:2] + bytes([128, len(data) - 2]) + data[2:])


class LiveTests(Fixture):
    def setUp(self):
        super().setUp()
        alias = self.base / ".local/share/Steam"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(self.root)
        self.prefix, _ = unreal_game(self)
        self.shader_path = self.shader(A)
        self.db = self.root / "userdata/42/config/shortcuts.vdf"
        self.grid = write(self.db.parent / f"grid/{A}.jpg")
        self.raw = self.db.read_bytes()
        server = self.server = HTTPServer(("127.0.0.1", 0), FakeSteam)
        server.targets = [{"title": "SharedJSContext", "id": "123",
                           "webSocketDebuggerUrl": "ws://localhost:8080/devtools/page/123"}]
        server.calls = []
        server.respond = lambda args: "removed" if args["remove"] else "verified"
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        for override in (patch.object(live, "_ADDRESS", server.server_address),
                         patch("deckcleanlib.shortcut_edit.require_steam_closed", side_effect=SteamRunning("active"))):
            override.start()
            self.addCleanup(override.stop)

    def review_live(self):
        plan = self.plan()
        items = [a.storage for a in plan.assessments if a.default]
        plan.review(items, remove_shortcut=True, allow_live=True)
        return plan, items

    def uninstall(self, plan, items):
        return execute(plan, items, self.discovery, self.state, backup_folder=self.backup,
                       confirmed_shortcut=plan.game.shortcut.key)

    def test_removal_once_only_after_all_data_and_no_vdf_edit(self):
        plan, items = self.review_live()
        self.assertEqual([c["remove"] for c in self.server.calls], [False])
        files_at_call = []

        def observe(args):
            if args["remove"]:
                files_at_call.extend(p.exists() for p in (self.prefix, self.grid, self.shader_path))
                return "removed"
            return "verified"

        self.server.respond = observe
        result = self.uninstall(plan, items)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(files_at_call, [False, False, False])
        self.assertEqual(result["shortcut"]["method"], "live")
        self.assertEqual(result["shortcut"]["status"], "removed")
        self.assertEqual(Path(result["shortcut"]["backup"]).read_bytes(), self.raw)
        self.assertEqual(self.db.read_bytes(), self.raw)
        self.assertFalse(list(self.db.parent.glob(".deckclean-*")))

    def test_no_api_and_data_only_make_no_connections(self):
        plan = self.plan()
        items = [a.storage for a in plan.assessments if a.default]
        with patch.object(live, "_target") as target:
            with self.assertRaises(SteamRunning):
                plan.review(items, remove_shortcut=True)
            plan.review(items, allow_live=True)
            target.assert_not_called()

    def test_unselected_and_shared_data_block_even_for_shortcut_only(self):
        plan = self.plan()
        for omitted in plan.assessments:
            items = [a.storage for a in plan.assessments if a is not omitted]
            with self.assertRaisesRegex(Refusal, "retained"):
                plan.review(items, remove_shortcut=True, allow_live=True)
        self.shortcut(A, self.base / "other", user="67")
        with self.assertRaisesRegex(Refusal, "Multiple shortcuts"):
            self.plan().review([], remove_shortcut=True, allow_live=True)
        self.assertFalse(self.server.calls)

    def test_identity_failures_never_touch_disk(self):
        for response in ("api", "account", "identity", "launch", "details"):
            self.server.respond = lambda args: response
            with self.assertRaises(Refusal):
                self.review_live()
        self.assertTrue(self.prefix.is_dir())
        self.assertEqual(self.db.read_bytes(), self.raw)

    def test_target_replaced_or_unreachable_after_confirmation(self):
        plan, items = self.review_live()
        self.server.targets[0].update(id="9", webSocketDebuggerUrl="ws://localhost:8080/devtools/page/9")
        with self.assertRaisesRegex(Refusal, "session changed"):
            self.uninstall(plan, items)
        with patch.object(live, "_target", side_effect=ConnectionRefusedError):
            with self.assertRaises(Refusal):
                self.uninstall(plan, items)
        self.assertTrue(self.prefix.exists())
        self.assertEqual(self.db.read_bytes(), self.raw)

    def test_unknown_result_is_journalled_and_never_retried(self):
        plan, items = self.review_live()
        self.server.respond = lambda args: "pending" if args["remove"] else "verified"
        result = self.uninstall(plan, items)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["shortcut"]["status"], "unconfirmed")
        self.assertEqual(sum(call["remove"] for call in self.server.calls), 1)
        self.assertEqual(self.db.read_bytes(), self.raw)

    def test_recreated_storage_blocks_live_call(self):
        from deckcleanlib.removal import remove_one
        plan, items = self.review_live()

        def recreate(*args):
            remove_one(*args)
            self.shader(A)

        with patch("deckcleanlib.removal.remove_one", side_effect=recreate):
            result = self.uninstall(plan, items)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(self.shader_path.exists())
        self.assertFalse(any(c["remove"] for c in self.server.calls))

    def test_reject_remote_or_ambiguous_context(self):
        target = self.server.targets[0]
        self.server.targets.append(target)
        with self.assertRaises(Refusal):
            live._target()
        self.server.targets.pop()
        for url in ("ws://remote:8080/devtools/page/123", "ws://localhost:80/devtools/page/123",
                    "ws://localhost:8080/devtools/page/123?extra", "ws://localhost:8080/other"):
            target["webSocketDebuggerUrl"] = url
            with self.assertRaises(Refusal):
                live._target()

    def test_invalid_websocket_responses_fail_closed(self):
        for raw in (b"", b"\x81\x7f" + b"\xff"*8, b"\x81\x82", b"\x80\x02{}", b"\x88\x00"):
            with self.assertRaises(Refusal):
                live._reply(Mock(), io.BytesIO(raw))

    @unittest.skipUnless(shutil.which("node"), "optional JS runtime for simulated Steam UI")
    def test_execute_exact_client_expression_in_simulated_steam_ui(self):
        from dataclasses import replace
        game = replace(self.plan().game.shortcut, title='Wuchang "日本"\n', options="private launch argument")
        expression = live._expression(game, True)
        self.assertNotIn(game.options, expression)
        script = """
        globalThis.crypto = require('crypto').webcrypto;
        globalThis.App = {m_CurrentUser:{strSteamID:"76561197960265770"}};
        let removed = 0, unregistered = 0;
        const row = {appid: %d, display_name: %s, app_type:1073741824};
        globalThis.appStore = {GetAppOverviewByAppID: () => removed ? null : row};
        const details = {strShortcutExe: %s, strShortcutStartDir:"", strShortcutLaunchOptions:%s};
        globalThis.SteamClient = {Apps:{
          RegisterForAppDetails(id, callback) {
            callback(details);
            return {unregister(){unregistered++;}};
          },
          RemoveShortcut(id) { if (id === row.appid) removed++; }
        }};
        const run = () => %s;
        (async () => {
          const results = [];
          row.app_type=1; results.push(await run()); row.app_type=1073741824;
          details.strShortcutStartDir="other"; results.push(await run()); details.strShortcutStartDir="";
          App.m_CurrentUser.strSteamID="other"; results.push(await run());
          App.m_CurrentUser.strSteamID="76561197960265770"; results.push(await run());
          console.log(JSON.stringify([results,removed,unregistered]));
        })();
        """ % (A, json.dumps(game.title), json.dumps(game.exe), json.dumps(game.options), expression)
        actual = subprocess.check_output(["node", "-e", script], timeout=8)
        self.assertEqual(json.loads(actual), [["identity", "launch", "account", "removed"], 1, 2])
