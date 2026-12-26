"""Offline regressions for the script entry points."""
import asyncio
import fcntl
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from abi import build_calldata
from keccak256 import keccak256
from rpc_batch import ordered_results


def load(path):
    spec = importlib.util.spec_from_file_location(Path(path).stem, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EncodingTests(unittest.TestCase):
    def test_padding_boundary(self):
        # Reference digests from PyCryptodome Keccak-256.
        for size, digest in enumerate([
            "e5de5653994e2fa6729d329b65b5f332dee942a7ea54515e173824c232a4ff91",
            "34367dc248bbd832f4e3e69dfaac2f92638bd0bbd18f2912ba4ef454919cf446",
            "a6c4d403279fe3e0af03729caada8374b5ca54d8065329a3ebcaeb4b60aa386e",
        ], 134):
            self.assertEqual(keccak256(b"a" * size).hex(), digest)

    def test_uint_alias(self):
        self.assertEqual(build_calldata("mint(uint)", [("uint", 7)]),
                         "0xa0712d68" + format(7, "064x"))


class WatchTests(unittest.TestCase):
    def test_batch(self):
        first = {"id": 1, "result": "0x1"}
        second = {"id": 2, "error": {}}
        self.assertEqual(ordered_results([second, first], 2), [first, second])
        for invalid in ([first], [first, first], [first, {}], [first, {"id": 3}]):
            self.assertIsNone(ordered_results(invalid, 2))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.watch = load("free-mint-watch/free-mint-watch.py")
        self.watch.LOG_DIR = tmp.name
        self.watch.rpc_batch = Mock(return_value=[
            {"result": value} for value in ("0x1", "0x5", "0x0", "0x0")])
        self.watch.subprocess = Mock()
        self.watch.subprocess.run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")

    def run_poll(self, *flags):
        config = ROOT / "free-mint-watch/watchlist.example.json"
        argv = ["watch", "--config", str(config), "--state", "state.json", *flags]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output:
            rc = self.watch.main()
        return rc, json.loads(output.getvalue())["reason"]

    @patch.dict(os.environ, FREE_MINT_WATCH_DRY_RUN="0")
    def test_lock_before_reads_and_relative_state(self):
        with open("free-mint-watch.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.run_poll(), (0, "fire-in-progress"))
            self.watch.rpc_batch.assert_not_called()
        # Model a child that outlives the parent by keeping its inherited fd.
        def claim(*args, pass_fds, **kwargs):
            self.child_fd = os.dup(pass_fds[0])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.watch.subprocess.run.side_effect = claim
        self.assertEqual(self.run_poll(), (0, "fired"))
        try:
            self.assertEqual(self.run_poll(), (0, "fire-in-progress"))
        finally:
            os.close(self.child_fd)
        self.assertEqual(self.run_poll(), (0, "no-active-projects"))
        self.watch.subprocess.run.assert_called_once()

    @patch.dict(os.environ, FREE_MINT_WATCH_DRY_RUN="0")
    def test_read_only_state_errors(self):
        Path("state.json").write_text("{")
        for flag in ("--dry-run", "--check-only"):
            self.assertEqual(self.run_poll(flag), (1, "io-error"))
        self.assertFalse(Path("free-mint-watch.lock").exists())
        self.watch.subprocess.run.assert_not_called()

    @patch.dict(os.environ, FREE_MINT_WATCH_DRY_RUN="0")
    def test_state_write_failure(self):
        self.watch.save_json_atomic = Mock(side_effect=OSError("disk full"))
        self.assertEqual(self.run_poll(), (1, "io-error"))


class TelegramTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name) / "tg-brief"
        self.client = AsyncMock()
        with patch.dict(os.environ, HOME=tmp.name), patch.dict(
                sys.modules, telethon=SimpleNamespace(TelegramClient=Mock(return_value=self.client))):
            self.collect = load("tg-brief/collect.py")
            self.login = load("tg-brief/login.py")
        self.client.get_me.return_value = SimpleNamespace(id=1, first_name="A", username="a")

    def test_login_creates_directory_and_shows_id(self):
        async def dialogs():
            yield SimpleNamespace(id=-123, name="group", is_group=True)

        self.client.iter_dialogs = dialogs
        with patch("builtins.input", side_effect=["1", "123"]), \
                patch.object(self.login.getpass, "getpass", return_value="test"), redirect_stdout(io.StringIO()) as output:
            asyncio.run(self.login.main())
        self.assertTrue((self.base / "config.json").exists())
        self.assertIn('{"groups": [{"id": -123}]}', output.getvalue())

    def test_backlog_and_interrupted_writes(self):
        async def messages(gid, *, min_id, limit, reverse):
            ids = range(min_id + 1, 1201)
            for mid in (ids if reverse else ids[::-1])[:limit]:
                yield SimpleNamespace(id=mid, date=datetime.now(), sender_id=1, message="test")

        self.client.iter_messages = messages
        self.base.mkdir()
        config = {"api_id": 1, "api_hash": "test", "groups": [{"id": 42}]}
        Path(self.collect.CFG).write_text(json.dumps(config))
        write = self.collect.write_json

        def fail_at(target):
            def save(path, data):
                if target in path:
                    raise OSError("disk full")
                write(path, data)
            return save

        with redirect_stdout(io.StringIO()):
            for target in ("raw-", "state.json"):
                with patch.object(self.collect, "write_json", fail_at(target)):
                    with self.assertRaises(OSError):
                        asyncio.run(self.collect.main())
                self.assertFalse(Path(self.collect.STATE).exists())
            asyncio.run(self.collect.main())
        briefs = list(self.base.glob("briefs/raw-*.json"))
        self.assertEqual(len(briefs), 2)
        ids = [msg["id"] for path in briefs
               for msg in json.loads(path.read_text())["groups"][0]["messages"]]
        self.assertEqual(sorted(ids), list(range(1, 1201)))
        self.assertEqual(json.loads(Path(self.collect.STATE).read_text()), {"42": 1200})
