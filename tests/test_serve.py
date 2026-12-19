import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import serve
import wiki


class ServeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wiki_dir = Path(self.tmp.name) / "wiki"
        (self.wiki_dir / "pages").mkdir(parents=True)
        (self.wiki_dir / "inbox").mkdir(parents=True)
        (self.wiki_dir / "pages" / "alpha.md").write_text(
            "---\n"
            "title: Alpha System\n"
            "summary: Core alpha overview\n"
            "kind: project\n"
            "updated: 2026-12-01\n"
            "tags: [core]\n"
            "---\n\n"
            "Alpha links to [[beta]], [[beta]] again, and [[missing-page]] or [[secret-client]].\n\n"
            "## Architecture\n\n"
            "Uses `python3` with zero external deps.\n"
        )
        (self.wiki_dir / "pages" / "beta.md").write_text(
            "---\n"
            "title: Beta Tool\n"
            "summary: Helper for alpha\n"
            "kind: tool\n"
            "updated: 2026-11-30\n"
            "---\n\n"
            "Beta is referenced by [[alpha]].\n"
        )
        (self.wiki_dir / "pages" / "secret-client.md").write_text(
            "---\n"
            "title: Secret Client\n"
            "summary: Confidential deal\n"
            "kind: project\n"
            "gated: Only when Secret Client is mentioned\n"
            "updated: 2026-12-01\n"
            "---\n\n"
            "Confidential body text.\n"
        )
        (self.wiki_dir / "inbox" / "_agent--20261201-120000-mac-abc123.md").write_text(
            "---\n"
            "title: Open note\n"
            "type: project\n"
            "cwd: /tmp/repo\n"
            "host: mac\n"
            "created: 2026-12-01T12:00:00+05:30\n"
            "---\n"
            "Fresh note body.\n"
        )
        (self.wiki_dir / "inbox" / "_agent--20261201-120100-mac-def456.md").write_text(
            "---\n"
            "title: Gated note\n"
            "type: project\n"
            "cwd: /tmp/repo\n"
            "host: mac\n"
            "created: 2026-12-01T12:01:00+05:30\n"
            "gated: Only when Secret Client is mentioned\n"
            "---\n"
            "Confidential note body.\n"
        )
        self._orig = (wiki.WIKI, wiki.PAGES, wiki.INBOX)
        wiki.WIKI = self.wiki_dir
        wiki.PAGES = self.wiki_dir / "pages"
        wiki.INBOX = self.wiki_dir / "inbox"

    def tearDown(self):
        wiki.WIKI, wiki.PAGES, wiki.INBOX = self._orig
        self.tmp.cleanup()

    def _start(self, include_gated: bool = False):
        srv = serve.create_server(wiki, host="127.0.0.1", port=0, include_gated=include_gated)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def _get_json(self, base: str, path: str):
        with urllib.request.urlopen(base + path) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def test_index_and_gated_filtering(self):
        base = self._start(include_gated=False)
        status, idx = self._get_json(base, "/api/index")
        self.assertEqual(status, 200)
        slugs = [p["slug"] for p in idx["pages"]]
        self.assertEqual(slugs, ["alpha", "beta"])
        self.assertEqual(idx["counts"]["gatedHidden"], 1)
        self.assertEqual(idx["counts"]["inbox"], 1)

        base_g = self._start(include_gated=True)
        _, idx_g = self._get_json(base_g, "/api/index")
        self.assertEqual([p["slug"] for p in idx_g["pages"]], ["alpha", "beta", "secret-client"])
        self.assertEqual(idx_g["counts"]["inbox"], 2)

    def test_page_links_backlinks_and_404(self):
        base = self._start(include_gated=False)
        _, alpha = self._get_json(base, "/api/page/alpha")
        self.assertEqual(alpha["title"], "Alpha System")
        link_map = {l["slug"]: l["exists"] for l in alpha["links"]}
        self.assertEqual(link_map, {"beta": True, "missing-page": False})
        self.assertEqual([b["slug"] for b in alpha["backlinks"]], ["beta"])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(base + "/api/page/secret-client")
        self.assertEqual(ctx.exception.code, 404)

    def test_search_and_inbox_and_html_routes(self):
        base = self._start(include_gated=False)
        _, res = self._get_json(base, "/api/search?q=python3")
        self.assertEqual([r["slug"] for r in res["results"]], ["alpha"])
        self.assertIn("python3", res["results"][0]["snippet"])

        _, gated_search = self._get_json(base, "/api/search?q=Confidential")
        self.assertEqual(gated_search["results"], [])

        _, inbox = self._get_json(base, "/api/inbox")
        self.assertEqual([n["title"] for n in inbox["notes"]], ["Open note"])

        for route in ("/", "/page/alpha", "/inbox"):
            with urllib.request.urlopen(base + route) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("text/html", r.headers.get("Content-Type", ""))
                match = re.search(r"'nonce-([^']+)'", r.headers["Content-Security-Policy"])
                self.assertIsNotNone(match)
                self.assertIn(f'<script nonce="{match[1]}">'.encode(), r.read())

    def test_rejects_invalid_hosts_and_file_paths(self):
        base = self._start()
        outside = self.wiki_dir.parent / "outside.md"
        outside.write_text("Not wiki data.")
        (wiki.PAGES / "alias.md").symlink_to(outside)
        (wiki.INBOX / "_agent--alias.md").symlink_to(outside)
        for path in ("/api/page/alias", "/api/page/%2e%2e%2foutside.md"):
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as ctx:
                self._get_json(base, path)
            self.assertEqual(ctx.exception.code, 404)
        _, inbox = self._get_json(base, "/api/inbox")
        self.assertEqual([n["title"] for n in inbox["notes"]], ["Open note"])
        request = urllib.request.Request(base + "/api/index", headers={"Host": f"example.invalid:{base.rsplit(':', 1)[1]}"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request)
        self.assertEqual(ctx.exception.code, 400)

    def test_gate_and_body_use_one_file_snapshot(self):
        original = serve._read_markdown

        def replace_after_read(path):
            text = original(path)
            if path.stem == "alpha":
                staged = path.with_suffix(".tmp")
                staged.write_text("---\ngated: Only when asked\n---\nPrivate replacement.")
                staged.replace(path)
            return text

        data = serve.WikiData(wiki)
        with patch.object(serve, "_read_markdown", side_effect=replace_after_read):
            self.assertIn("Alpha links", data.page_payload("alpha")["body"])
        self.assertIsNone(data.page_payload("alpha"))
        self.assertEqual(data.search_payload("Private replacement")["results"], [])

    @unittest.skipIf(os.name == "nt", "Windows has no SIGTERM to catch: send_signal(SIGTERM) kills the process outright")
    def test_cli_exits_on_sigterm(self):
        (self.wiki_dir / ".git").mkdir()
        args = [sys.executable, str(ROOT / "wiki.py"), "serve", "--port", "0"]
        with subprocess.Popen(args, env={**os.environ, "WIKI_HOME": str(self.wiki_dir)},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                ready = proc.stdout.readline()
                base = re.search(r"http://127\.0\.0\.1:\d+", ready)[0]
                _, idx = self._get_json(base, "/api/index")
                self.assertEqual(idx["counts"]["total"], 2)
                proc.send_signal(signal.SIGTERM)
                _, stderr = proc.communicate(timeout=3)
                self.assertEqual(proc.returncode, 0, stderr)
            finally:
                if proc.poll() is None:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
