"""End-to-end tests against a fake Transmission RPC server. Run: python3 -m unittest"""
import contextlib
import http.server
import io
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

import transmission_orphans as app


def torrent(name, download_dir="/downloads/complete", left=0, have=10):
    return {"name": name, "downloadDir": download_dir, "leftUntilDone": left,
            "haveValid": have, "haveUnchecked": 0}


class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        self.session = {"version": "test", "download-dir": "/downloads/complete",
                        "incomplete-dir": "/downloads/incomplete", "incomplete-dir-enabled": True}
        self.torrents = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                method = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["method"]
                args = test.session if method == "session-get" else {"torrents": test.torrents}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"result": "success", "arguments": args}).encode())

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/"

    def file(self, path, size=10):
        path = self.host(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * size)

    def host(self, path):
        return os.path.join(self.root, path)

    def exists(self, path):
        return os.path.lexists(self.host(path))

    def run_app(self, *argv, answers=()):
        """Run main(); answers are replies to the prompts (callables run first, exceptions raise)."""
        replies = iter(answers)

        def fake_input(prompt=""):
            reply = next(replies)
            if callable(reply) and not isinstance(reply, type):
                reply = reply()
            if isinstance(reply, type):
                raise reply
            return reply

        out = io.StringIO()
        argv = ["transmission-check", "--url", self.url, "--map", f"/downloads={self.root}", *argv]
        with mock.patch("sys.argv", argv), mock.patch("builtins.input", fake_input), \
                mock.patch("sys.stdin.isatty", return_value=True, create=True), \
                mock.patch.object(app, "load_config", return_value={}), \
                contextlib.redirect_stdout(out):
            app.main()
        self.assertEqual(list(replies), [], "unanswered prompts")
        return out.getvalue()

    def orphans(self, *argv):
        lines = self.run_app("--rm-list", *argv).splitlines()
        return {os.path.relpath(l.split("'")[1], self.root) for l in lines if l.startswith("rm -rf")}

    # ------------------------------------------------ incomplete folder

    def test_only_stale_items_in_incomplete_are_orphans(self):
        self.torrents = [torrent("active", left=5), torrent("single.mkv", left=5)]
        self.file("incomplete/active/a.part")
        self.file("incomplete/single.mkv.part")
        self.file("incomplete/stale/b.part")
        self.assertEqual(self.orphans(), {"incomplete/stale"})

    def test_incomplete_dir_disabled_since(self):
        self.session["incomplete-dir-enabled"] = False
        self.torrents = [torrent("active", left=5)]
        self.file("incomplete/active/a.part")
        self.assertEqual(self.orphans(), set())

    def test_configured_folders_are_never_orphans_themselves(self):
        os.makedirs(self.host("incomplete"))
        os.makedirs(self.host("complete"))
        self.assertEqual(self.orphans(), set())

    def test_symlinked_incomplete_folder_is_left_alone(self):
        os.symlink(tempfile.gettempdir(), self.host("incomplete"))
        self.assertEqual(self.orphans(), set())

    def test_earlier_incomplete_dir(self):
        self.torrents = [torrent("active", left=5)]
        self.file("old/active/a.part")
        self.assertIn("1 unfinished torrent(s)", self.run_app())
        self.assertEqual(self.orphans(), {"old"})
        out = self.run_app("--incomplete-dir", "/downloads/old")
        self.assertNotIn("unfinished", out)
        self.assertIn("All clean", out)

    def test_folder_holding_an_excluded_one_is_not_reported_whole(self):
        self.file("music/keep/a")
        self.file("music/other/b")
        self.assertEqual(self.orphans("--exclude", "/downloads/music/keep"), {"music/other"})

    # ------------------------------------------------ --delete

    def make_orphans(self):
        self.file("big/a", 300)
        self.file("mid", 200)
        self.file("small/a", 100)
        os.makedirs(self.host("void/nested"))

    def test_delete_only_what_was_picked(self):
        self.make_orphans()
        out = self.run_app("--delete", answers=["l", "y", "", "y", "y", "delete"])
        self.assertEqual([self.exists(p) for p in ("big", "mid", "small", "void")],
                         [False, True, False, False])
        self.assertIn("400 B freed", out)

    def test_quit_keeps_the_rest(self):
        self.make_orphans()
        self.run_app("--delete", answers=["y", "q", "delete"])
        self.assertEqual([self.exists(p) for p in ("big", "mid", "small", "void")],
                         [False, True, True, True])

    def test_nothing_deleted_without_confirmation(self):
        self.make_orphans()
        for last in ("y", "", EOFError, KeyboardInterrupt):
            self.run_app("--delete", answers=["y", "y", "y", "y", last])
            self.assertTrue(all(self.exists(p) for p in ("big", "mid", "small", "void")))

    def test_item_that_came_into_use_during_review_is_kept(self):
        self.make_orphans()

        def confirm():
            self.torrents = [torrent("big", "/downloads"), torrent("x", "/downloads/small")]
            self.file("void/nested/new")
            return "delete"

        self.run_app("--delete", answers=["y", "y", "y", "y", confirm])
        self.assertEqual([self.exists(p) for p in ("big", "mid", "small", "void")],
                         [True, False, True, True])

    def test_deleting_a_symlink_keeps_its_target(self):
        with tempfile.TemporaryDirectory() as target:
            open(os.path.join(target, "f"), "w").close()
            os.symlink(target, self.host("link"))
            self.run_app("--delete", answers=["l", "y", "delete"])
            self.assertFalse(self.exists("link"))
            self.assertTrue(os.path.exists(os.path.join(target, "f")))

    def test_delete_needs_a_terminal(self):
        with mock.patch("sys.argv", ["x", "--delete"]), \
                mock.patch("sys.stdin", io.StringIO()), self.assertRaises(SystemExit):
            app.main()


if __name__ == "__main__":
    unittest.main()
