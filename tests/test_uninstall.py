"""Self-uninstall backend tests.

Everything runs inside temporary directories. Shortcut folders are always redirected through the
TOKEN_MONITOR_* overrides, and only the end-to-end test really deletes anything: its own disposable copy.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import server  # noqa: E402

SENTINELS = ("server.py", "index.html", "launch_app.pyw")


def _request(base: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.status, json.loads(res.read())
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read())


def _make_app(folder: Path) -> Path:
    folder.mkdir(parents=True)
    for name in SENTINELS:
        (folder / name).write_text("x", encoding="utf-8")
    return folder


class TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="tm-uninstall-test-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.dirs = {
            "TOKEN_MONITOR_DESKTOP_DIR": self.tmp / "desktop",
            "TOKEN_MONITOR_STARTUP_DIR": self.tmp / "startup",
            "TOKEN_MONITOR_LAUNCHAGENTS_DIR": self.tmp / "agents",
            "TOKEN_MONITOR_AUTOSTART_DIR": self.tmp / "autostart",
        }
        for folder in self.dirs.values():
            folder.mkdir()
        env = mock.patch.dict(os.environ, {k: str(v) for k, v in self.dirs.items()})
        env.start()
        self.addCleanup(env.stop)

    def make_engine(self) -> server.MonitorEngine:
        for name in ("brain", "codex", "claude"):
            (self.tmp / name).mkdir(exist_ok=True)
        return server.MonitorEngine(
            self.tmp / "brain",
            accounts_file=self.tmp / "accounts.json",
            turns_history_file=self.tmp / "turns_history.jsonl",
            codex_dir=self.tmp / "codex",
            claude_dir=self.tmp / "claude",
            cli_brain_explicit=True,
            cli_codex_explicit=True,
            cli_claude_explicit=True,
        )


class InstanceIdTests(TempDirCase):
    def _disk(self) -> dict:
        return json.loads((self.tmp / "accounts.json").read_text(encoding="utf-8"))

    def test_fresh_install_gets_a_stable_id(self) -> None:
        iid = self.make_engine().get_instance_id()
        self.assertRegex(iid, r"^[0-9a-f]{32}$")
        self.assertEqual(self._disk()["instance_id"], iid)
        self.assertEqual(self.make_engine().get_instance_id(), iid)

    def test_reinstall_gets_a_new_id(self) -> None:
        first = self.make_engine().get_instance_id()
        (self.tmp / "accounts.json").unlink()
        self.assertNotEqual(self.make_engine().get_instance_id(), first)

    def test_existing_file_is_backfilled_once_without_losing_data(self) -> None:
        self.make_engine()
        for bad in (None, "", "  ", 7):
            with self.subTest(bad=bad):
                old = self._disk()
                old.pop("instance_id")
                if bad is not None:
                    old["instance_id"] = bad
                old["accounts"][0]["name"] = "Work"
                old["uiLang"] = "en"
                old["customField"] = {"keep": True}
                (self.tmp / "accounts.json").write_text(json.dumps(old), encoding="utf-8")

                iid = self.make_engine().get_instance_id()
                new = self._disk()
                self.assertRegex(iid, r"^[0-9a-f]{32}$")
                self.assertEqual(new.pop("instance_id"), iid)
                old.pop("instance_id", None)
                self.assertEqual({k: new[k] for k in old}, old)

                before = (self.tmp / "accounts.json").read_bytes()
                with mock.patch.object(server.MonitorEngine, "_save_accounts_cfg") as save:
                    self.assertEqual(self.make_engine().get_instance_id(), iid)
                save.assert_not_called()
                self.assertEqual((self.tmp / "accounts.json").read_bytes(), before)

    def test_unreadable_file_is_left_alone(self) -> None:
        (self.tmp / "accounts.json").write_text("{broken", encoding="utf-8")
        with mock.patch("sys.stderr"):
            engine = self.make_engine()
        self.assertEqual(engine.get_instance_id(), "")
        self.assertEqual((self.tmp / "accounts.json").read_text(encoding="utf-8"), "{broken")

    def test_failed_persistence_returns_empty_instance_id(self) -> None:
        # Fresh install where _save_accounts_cfg fails must not emit an unpersisted id.
        with mock.patch.object(server.MonitorEngine, "_save_accounts_cfg", return_value=False):
            self.assertEqual(self.make_engine().get_instance_id(), "")

        # Existing file missing instance_id where backfill save fails must also return "".
        self.make_engine()
        old = self._disk()
        old.pop("instance_id", None)
        (self.tmp / "accounts.json").write_text(json.dumps(old), encoding="utf-8")
        with mock.patch.object(server.MonitorEngine, "_save_accounts_cfg", return_value=False):
            self.assertEqual(self.make_engine().get_instance_id(), "")


class PathOverrideTests(TempDirCase):
    def test_autostart_and_desktop_overrides(self) -> None:
        cases = (
            ("win32", "TOKEN_MONITOR_STARTUP_DIR", "Antigravity Live Monitor.lnk"),
            ("darwin", "TOKEN_MONITOR_LAUNCHAGENTS_DIR", "com.antigravity.livemonitor.plist"),
            ("linux", "TOKEN_MONITOR_AUTOSTART_DIR", "antigravity-live-monitor.desktop"),
        )
        for platform, var, name in cases:
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                expected = self.dirs[var] / name
                self.assertEqual(server.MonitorEngine._autostart_entry_path(), expected)
                desktop = server._desktop_shortcut_path()
                if platform == "win32":
                    self.assertEqual(desktop, self.dirs["TOKEN_MONITOR_DESKTOP_DIR"] / "Token Monitor.lnk")
                else:
                    self.assertIsNone(desktop)

    def test_relative_overrides_are_resolved(self) -> None:
        rel_env = {k: os.path.join("rel-base", k.lower()) for k in self.dirs}
        with mock.patch.dict(os.environ, rel_env):
            for platform in ("win32", "darwin", "linux"):
                with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                    entry = server.MonitorEngine._autostart_entry_path()
                    self.assertIsNotNone(entry)
                    self.assertTrue(entry.is_absolute())
                    if platform == "win32":
                        desktop = server._desktop_shortcut_path()
                        self.assertIsNotNone(desktop)
                        self.assertTrue(desktop.is_absolute())

    def test_empty_override_is_ignored(self) -> None:
        # Path resolution only: nothing at these real locations is read or changed.
        with mock.patch.dict(os.environ, {**dict.fromkeys(self.dirs, ""), "APPDATA": str(self.tmp / "appdata")}):
            with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
                server, "_system_desktop_dir", return_value=self.tmp / "real-desktop"
            ):
                self.assertEqual(server._desktop_shortcut_path(), self.tmp / "real-desktop" / "Token Monitor.lnk")
                self.assertIn(self.tmp / "appdata", server.MonitorEngine._autostart_entry_path().parents)
            with mock.patch.object(sys, "platform", "darwin"):
                self.assertEqual(server.MonitorEngine._autostart_entry_path().parent.name, "LaunchAgents")
            with mock.patch.object(sys, "platform", "linux"):
                self.assertEqual(server.MonitorEngine._autostart_entry_path().parent.name, "autostart")


class HttpTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        # No test in this class may ever start a cleanup script or exit the process.
        for target, name in ((server, "_launch_uninstall_script"), (server.os, "_exit")):
            patcher = mock.patch.object(target, name)
            setattr(self, name.strip("_"), patcher.start())
            self.addCleanup(patcher.stop)
        self.systemp = self.tmp / "systemp"
        self.systemp.mkdir()
        self.engine = self.make_engine()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.engine))
        httpd.daemon_threads = True
        self.engine.port = httpd.server_port
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.base = f"http://127.0.0.1:{httpd.server_port}"

    def test_uninstall_info(self) -> None:
        status, info = _request(self.base, "/api/settings/uninstall-info")
        app_dir = str(server.APP_DIR.resolve())
        self.assertEqual(status, 200)
        self.assertIs(info["ok"], True)
        self.assertEqual(info["app_dir"], app_dir)
        self.assertEqual(info["platform"], sys.platform)
        self.assertEqual(info["instance_id"], self.engine.get_instance_id())
        remove = info["will_remove"]
        self.assertEqual(remove["app_dir"], app_dir)
        # External CLI-configured accounts/turns files outside APP_DIR are preserved (not listed for deletion).
        self.assertEqual(remove["data_files"], [str(Path(app_dir) / "logs")])
        self.assertEqual(
            remove["browser_storage"],
            ["ag_lang", "ag_ui_theme", "tm_tab_order", "tm_active_tab", "tm_cross_metric", "tm_instance_id"],
        )
        self.assertEqual(info["will_preserve"], ["~/.gemini", "~/.codex", "~/.claude"])

        # Data files inside APP_DIR are listed for removal.
        app = _make_app(self.tmp / "inside-app")
        inside_engine = server.MonitorEngine(
            self.tmp / "brain",
            accounts_file=app / "accounts.json",
            turns_history_file=app / "turns_history.jsonl",
            codex_dir=self.tmp / "codex",
            claude_dir=self.tmp / "claude",
            cli_brain_explicit=True,
            cli_codex_explicit=True,
            cli_claude_explicit=True,
        )
        with mock.patch.object(server, "APP_DIR", app):
            inside_info = inside_engine.get_uninstall_info()
        self.assertEqual(
            inside_info["will_remove"]["data_files"],
            [str(app / "accounts.json"), str(app / "turns_history.jsonl"), str(app / "logs")],
        )

    def test_uninstall_info_shortcuts_per_platform(self) -> None:
        cases = {
            "win32": [
                self.dirs["TOKEN_MONITOR_DESKTOP_DIR"] / "Token Monitor.lnk",
                self.dirs["TOKEN_MONITOR_STARTUP_DIR"] / "Antigravity Live Monitor.lnk",
            ],
            "darwin": [self.dirs["TOKEN_MONITOR_LAUNCHAGENTS_DIR"] / "com.antigravity.livemonitor.plist"],
            "linux": [self.dirs["TOKEN_MONITOR_AUTOSTART_DIR"] / "antigravity-live-monitor.desktop"],
        }
        for platform, expected in cases.items():
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                info = self.engine.get_uninstall_info()
                self.assertEqual(info["platform"], platform)
                self.assertEqual(info["will_remove"]["shortcuts"], [str(p) for p in expected])

    def test_instance_id_in_snapshot_and_themes(self) -> None:
        iid = self.engine.get_instance_id()
        self.assertTrue(iid)
        for path in ("/api/snapshot?limit=1", "/api/snapshot?limit=1&provider=codex", "/api/ui/themes"):
            with self.subTest(path=path):
                status, body = _request(self.base, path)
                self.assertEqual(status, 200)
                self.assertEqual(body["instance_id"], iid)

    def test_wrong_confirmation_is_rejected(self) -> None:
        app = _make_app(self.tmp / "app")
        with mock.patch.object(server, "APP_DIR", app):
            for payload in ({}, {"confirm": ""}, {"confirm": "uninstall"}, {"confirm": " UNINSTALL"},
                            {"confirm": True}, {"confirm": ["UNINSTALL"]}):
                with self.subTest(payload=payload):
                    status, body = _request(self.base, "/api/settings/uninstall", payload)
                    self.assertEqual(status, 400)
                    self.assertEqual(
                        body, {"ok": False, "error": "Confirmation string 'UNINSTALL' is required"}
                    )
        self.launch_uninstall_script.assert_not_called()

    def test_unsafe_directory_is_rejected(self) -> None:
        for app_dir in (Path(self.tmp.anchor), Path.home(), self.dirs["TOKEN_MONITOR_DESKTOP_DIR"],
                        Path(tempfile.gettempdir()), self.tmp / "startup"):
            with self.subTest(app_dir=app_dir), mock.patch.object(server, "APP_DIR", app_dir):
                status, body = _request(self.base, "/api/settings/uninstall", {"confirm": "UNINSTALL"})
                self.assertEqual(status, 403)
                self.assertIs(body["ok"], False)
                self.assertTrue(body["error"])
        time.sleep(0.6)
        self.launch_uninstall_script.assert_not_called()
        self.exit.assert_not_called()

    def _post_uninstall(self, app: Path) -> tuple[int, dict]:
        with mock.patch.object(server, "APP_DIR", app), mock.patch.object(
            tempfile, "gettempdir", return_value=str(self.systemp)
        ), mock.patch.object(server, "_detect_supervisor_parent_pid", return_value=None):
            return _request(self.base, "/api/settings/uninstall", {"confirm": "UNINSTALL"})

    def test_accepted_request_prepares_script_then_stops_supervisor(self) -> None:
        app = _make_app(self.tmp / "app")
        entry = server.MonitorEngine._autostart_entry_path()
        entry.write_text("x", encoding="utf-8")
        flag = app / "logs" / f"supervisor-{self.engine.port}.stop"
        flag_at_launch: list[bool] = []
        self.launch_uninstall_script.side_effect = lambda _p: flag_at_launch.append(flag.exists())
        exited = threading.Event()
        self.exit.side_effect = lambda _code: exited.set()

        status, body = self._post_uninstall(app)
        self.assertEqual(status, 200)
        self.assertEqual(
            body,
            {
                "ok": True,
                "scheduled": True,
                "app_dir": str(app),
                "message": "Uninstall scheduled; server shutting down.",
            },
        )
        self.assertFalse(entry.exists())
        self.assertTrue(exited.wait(10))
        self.exit.assert_called_once_with(0)
        # The supervisor kills the server once it sees the flag, so the cleanup must already be running.
        self.assertEqual(flag_at_launch, [False])
        self.assertTrue(flag.is_file())

        scripts = sorted(self.systemp.glob("tm-uninstall-*"))
        self.assertEqual({p.suffix for p in scripts}, {".ps1"} if os.name == "nt" else {".sh"})
        self.assertIn(self.launch_uninstall_script.call_args.args[0].name, {p.name for p in scripts})
        text = "".join(p.read_text(encoding="utf-8-sig") for p in scripts)
        for path in (app, entry):
            self.assertIn(str(path), text)
        # External CLI-configured data files outside app_dir must NOT be targeted by the cleanup script.
        for external in (self.engine.accounts_file, self.engine.turns_history_file):
            self.assertNotIn(str(external), text)

    def test_non_loopback_peer_is_rejected(self) -> None:
        import io
        from email.message import Message

        raw = json.dumps({"confirm": "UNINSTALL"}).encode("utf-8")
        hdrs = Message()
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(raw))
        handler_cls = server.make_handler(self.engine)
        handler = handler_cls.__new__(handler_cls)
        handler.path = "/api/settings/uninstall"
        handler.client_address = ("192.168.1.50", 54321)
        handler.headers = hdrs
        handler.rfile = io.BytesIO(raw)
        sent: list[tuple[int, dict]] = []
        handler._send_json = lambda obj, status=200, extra_headers=None: sent.append((status, obj))
        handler.do_POST()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], 403)
        self.assertIs(sent[0][1]["ok"], False)
        self.launch_uninstall_script.assert_not_called()

    def test_live_reload_js_stops_on_uninstall_flag(self) -> None:
        js = server.LIVE_RELOAD_JS
        self.assertGreaterEqual(js.count("window.__TM_UNINSTALLED__"), 4)
        self.assertIn("if (window.__TM_UNINSTALLED__) { show(false); return; }", js)

    def test_rejects_app_dir_containing_custom_provider_data_dir(self) -> None:
        app = _make_app(self.tmp / "app-with-provider")
        custom_codex = app / "my-codex-sessions"
        custom_codex.mkdir()
        with mock.patch.object(self.engine, "codex_dir", custom_codex), mock.patch.object(server, "APP_DIR", app):
            status, body = _request(self.base, "/api/settings/uninstall", {"confirm": "UNINSTALL"})
        self.assertEqual(status, 403)
        self.assertIs(body["ok"], False)
        self.launch_uninstall_script.assert_not_called()

    def test_finish_uninstall_skips_symlinked_stop_flag_or_logs_dir(self) -> None:
        app = _make_app(self.tmp / "app-sym-stop")
        logs = app / "logs"
        logs.mkdir()
        stop_file = logs / f"supervisor-{self.engine.port}.stop"
        script_path = self.systemp / "dummy.ps1"
        script_path.write_text("", encoding="utf-8")
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(p: Path) -> bool:
            if p == stop_file:
                return True
            return orig_is_symlink(p)

        with mock.patch.object(Path, "is_symlink", _fake_is_symlink):
            self.engine.finish_uninstall(app, script_path)
        self.assertFalse(stop_file.exists())
        self.exit.assert_called_once_with(0)

    def test_failed_launch_keeps_the_server_and_allows_a_retry(self) -> None:
        app = _make_app(self.tmp / "app")
        self.launch_uninstall_script.side_effect = OSError("blocked")
        with mock.patch("sys.stderr"):
            for calls in (1, 2):
                self.assertEqual(self._post_uninstall(app)[0], 200)
                self.assertEqual(self._post_uninstall(app)[0], 409)
                time.sleep(1.0)
                self.assertEqual(self.launch_uninstall_script.call_count, calls)
                self.assertEqual(list(self.systemp.iterdir()), [])
        self.exit.assert_not_called()
        self.assertFalse((app / "logs").exists())


class ValidateAppDirTests(TempDirCase):
    def assertRejected(self, path: Path) -> None:
        ok, err = server._validate_uninstall_app_dir(path)
        self.assertFalse(ok, path)
        self.assertTrue(err)

    def test_accepts_a_token_monitor_folder(self) -> None:
        self.assertEqual(server._validate_uninstall_app_dir(_make_app(self.tmp / "app")), (True, ""))

    def test_rejects_missing_sentinels(self) -> None:
        for name in SENTINELS:
            with self.subTest(name=name):
                app = _make_app(self.tmp / f"app-{name}")
                (app / name).unlink()
                self.assertRejected(app)
                (app / name).mkdir()
                self.assertRejected(app)
        self.assertRejected(self.tmp / "does-not-exist")

    def test_rejects_protected_folders_even_with_sentinels(self) -> None:
        self.assertRejected(Path(self.tmp.anchor))
        home = _make_app(self.tmp / "parent" / "home")
        for name in SENTINELS:
            (home.parent / name).write_text("x", encoding="utf-8")
        with mock.patch.object(Path, "home", return_value=home):
            self.assertRejected(home)
            self.assertRejected(home.parent)  # contains the home folder
            self.assertRejected(home / "sub" / "..")
            for name in ("Desktop", ".gemini", ".codex", ".claude"):
                self.assertRejected(_make_app(home / name))
        for var in ("APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "WINDIR", "SYSTEMROOT"):
            with self.subTest(var=var):
                folder = _make_app(self.tmp / f"env-{var}")
                self.assertTrue(server._validate_uninstall_app_dir(folder)[0])
                with mock.patch.dict(os.environ, {var: str(folder)}):
                    self.assertRejected(folder)
        folder = _make_app(self.tmp / "temp-root")
        with mock.patch.object(tempfile, "gettempdir", return_value=str(folder)):
            self.assertRejected(folder)
        with mock.patch.object(server, "_system_desktop_dir", return_value=folder):
            self.assertRejected(folder)


class ScriptBuilderTests(unittest.TestCase):
    def assertTargetsNothingForeign(self, text: str) -> None:
        for word in ("python", ".gemini", ".codex", ".claude", "taskkill", "stop-process"):
            self.assertNotIn(word, text.lower())

    def _windows(self, app: str, supervisor: int | None = 222, temp: str = r"C:\Temp") -> str:
        return server._build_windows_uninstall_script(
            PureWindowsPath(app),
            [PureWindowsPath(r"C:\D\Token Monitor.lnk"), PureWindowsPath(r"C:\S\Antigravity Live Monitor.lnk")],
            111, supervisor,
            PureWindowsPath(temp) / "tm-uninstall-ab.ps1",
        )

    def test_windows_script(self) -> None:
        ps1 = self._windows(r"C:\Apps\App's’s [x] $HOME")
        self.assertIn(r"$appDir = 'C:\Apps\App''s’’s [x] $HOME'", ps1)
        self.assertIn("$waitPids = @(111, 222)", ps1)
        self.assertIn("Get-Process -Id $procId -ErrorAction SilentlyContinue", ps1)
        self.assertIn("exit 1", ps1)
        self.assertIn("[IO.FileAttributes]::ReparsePoint", ps1)
        self.assertIn("Get-Item -LiteralPath $appDir -Force -ErrorAction Stop", ps1)
        self.assertIn("Get-ChildItem -LiteralPath $dir -Force -ErrorAction Stop", ps1)
        self.assertIn("if (-not (Clear-AppTree $appDir))", ps1)
        self.assertIn(r"'C:\D\Token Monitor.lnk', 'C:\S\Antigravity Live Monitor.lnk'", ps1)
        self.assertIn("$attempt -lt 40", ps1)
        self.assertIn("Start-Sleep -Milliseconds 500", ps1)
        self.assertIn("ReadOnly", ps1)
        self.assertIn("Remove-Item -LiteralPath $appDir -Recurse -Force", ps1)
        self.assertIn(r"$selfScript = 'C:\Temp\tm-uninstall-ab.ps1'", ps1)
        self.assertTrue(ps1.rstrip().endswith("Remove-Item -LiteralPath $selfScript -Force -ErrorAction SilentlyContinue"))
        self.assertTargetsNothingForeign(ps1)
        self.assertIn("$waitPids = @(111)", self._windows(r"C:\App", None))

    def test_windows_direct_powershell_launch_no_cmd(self) -> None:
        ps1_path = PureWindowsPath(r"C:\Users\Unicode-Çığ\Temp\tm-uninstall-ab.ps1")
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
            server.subprocess, "Popen"
        ) as popen:
            server._launch_uninstall_script(ps1_path)
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertTrue(argv[0].lower().endswith("powershell.exe"))
        self.assertNotIn("cmd.exe", " ".join(argv).lower())
        self.assertEqual(argv[-2:], ["-File", str(ps1_path)])

    def test_posix_script(self) -> None:
        text = server._build_posix_uninstall_script(
            PurePosixPath("/opt/it's $HOME app"),
            [PurePosixPath("/home/u/auto start/antigravity-live-monitor.desktop")],
            111, 222, PurePosixPath("/tmp/tm-uninstall-ab.sh"),
        )
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertIn("""APP_DIR='/opt/it'"'"'s $HOME app'\n""", text)
        self.assertIn("for wait_pid in 111 222; do", text)
        self.assertIn('kill -0 "$wait_pid"', text)
        self.assertIn("exit 1", text)
        self.assertIn('if [ -L "$APP_DIR" ]; then', text)
        self.assertIn("rm -f '/home/u/auto start/antigravity-live-monitor.desktop'", text)
        self.assertIn('rm -rf "$APP_DIR"', text)
        self.assertIn('"$attempt" -lt 40', text)
        self.assertIn("sleep 0.5", text)
        self.assertTrue(text.rstrip().endswith('rm -f "$0"'))
        self.assertTargetsNothingForeign(text)

    def test_posix_script_really_removes_only_its_targets(self) -> None:
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no POSIX shell available")
        with tempfile.TemporaryDirectory(prefix="tm-uninstall-sh-") as tmp_name:
            tmp = Path(tmp_name).resolve()
            app = _make_app(tmp / "it's an app")
            link, keep, script = tmp / "auto start.desktop", tmp / "keep.txt", tmp / "tm-uninstall-ab.sh"
            for path in (link, keep):
                path.write_text("x", encoding="utf-8")
            done = subprocess.Popen([sys.executable, "-c", ""])
            done.wait()
            text = server._build_posix_uninstall_script(
                PurePosixPath(app.as_posix()), [PurePosixPath(link.as_posix())], done.pid, None, script
            )
            script.write_bytes(text.encode("utf-8"))
            subprocess.run([sh, script.as_posix()], check=True, timeout=60, cwd=tmp)
            self.assertEqual([p.name for p in tmp.iterdir()], ["keep.txt"])

    def test_supervisor_is_only_detected_by_its_command_line(self) -> None:
        # The parent here is a test runner or a shell.
        self.assertIsNone(server._detect_supervisor_parent_pid())
        out = mock.Mock(stdout='pythonw.exe "C:\\App\\launch_app.pyw" --supervise')
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
            server.subprocess, "run", return_value=out
        ), mock.patch.object(server.os, "getppid", return_value=4321):
            self.assertEqual(server._detect_supervisor_parent_pid(), 4321)


class SelfUninstallEndToEndTests(TempDirCase):
    @staticmethod
    def _project_state() -> dict[str, str]:
        return {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.name in SENTINELS else ""
            for p in PROJECT_DIR.iterdir()
            if p.name != "__pycache__"
        }

    def test_disposable_copy_removes_itself(self) -> None:
        project_before = self._project_state()
        app = self.tmp / "app_copy"
        (app / "logs").mkdir(parents=True)
        for name in SENTINELS:
            shutil.copy2(PROJECT_DIR / name, app / name)
        (app / "turns_history.jsonl").write_text("", encoding="utf-8")
        (app / "logs" / "server.log").write_text("log\n", encoding="utf-8")
        seed = self.make_engine()._default_accounts_cfg()
        (app / "accounts.json").write_text(json.dumps(seed), encoding="utf-8")
        read_only = app / ".git" / "objects" / "ab" / "pack"
        read_only.parent.mkdir(parents=True)
        read_only.write_text("x", encoding="utf-8")
        read_only.chmod(0o444)

        # A link inside the app folder must go away without its target being emptied.
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("x", encoding="utf-8")
        if os.name == "nt":
            subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(app / "linked"), str(outside)],
                check=True, capture_output=True,
            )
        else:
            (app / "linked").symlink_to(outside, target_is_directory=True)

        home, systemp = self.tmp / "home", self.tmp / "systemp"
        systemp.mkdir()
        preserved = [home / name / "keep.txt" for name in (".gemini", ".codex", ".claude")]
        for path in preserved:
            path.parent.mkdir(parents=True)
            path.write_text("x", encoding="utf-8")
        shortcuts = [
            self.dirs["TOKEN_MONITOR_DESKTOP_DIR"] / "Token Monitor.lnk",
            self.dirs["TOKEN_MONITOR_STARTUP_DIR"] / "Antigravity Live Monitor.lnk",
        ] if os.name == "nt" else [server.MonitorEngine._autostart_entry_path()]
        for path in shortcuts:
            path.write_text("x", encoding="utf-8")

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {
            **os.environ,
            **dict.fromkeys(("HOME", "USERPROFILE"), str(home)),
            **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(systemp)),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for var in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"):
            env.pop(var, None)
        args = [sys.executable, str(app / "server.py"), "--port", str(port), "--no-autostart-sync"]
        for name in ("brain", "codex", "claude"):
            args += [f"--{name}-dir", str(self.tmp / name)]
        proc = subprocess.Popen(
            args, cwd=app, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 25
            while True:
                try:
                    status, info = _request(base, "/api/settings/uninstall-info")
                    break
                except OSError:
                    self.assertIsNone(proc.poll(), "server exited early")
                    self.assertLess(time.monotonic(), deadline, "server did not start")
                    time.sleep(0.1)
            self.assertEqual(status, 200)
            self.assertEqual(info["app_dir"], str(app))
            self.assertEqual(info["instance_id"], seed["instance_id"])
            self.assertEqual(info["will_remove"]["shortcuts"], [str(p) for p in shortcuts])

            status, body = _request(base, "/api/settings/uninstall", {"confirm": "UNINSTALL"})
            self.assertEqual(status, 200)
            self.assertIs(body["scheduled"], True)
            self.assertEqual(proc.wait(timeout=25), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and (
            app.exists() or any(p.exists() for p in shortcuts) or any(systemp.glob("tm-uninstall-*"))
        ):
            time.sleep(0.2)
        self.assertFalse(app.exists(), "app copy is still there")
        for path in shortcuts:
            self.assertFalse(path.exists(), path)
        self.assertEqual(list(systemp.glob("tm-uninstall-*")), [], "cleanup scripts did not delete themselves")
        for path in (*preserved, outside / "keep.txt"):
            self.assertTrue(path.is_file(), path)
        self.assertTrue(Path(sys.executable).is_file())
        self.assertEqual(self._project_state(), project_before)


if __name__ == "__main__":
    unittest.main()
