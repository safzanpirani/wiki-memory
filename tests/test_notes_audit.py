#!/usr/bin/env python3
"""`wiki notes-audit` on a temp data repo whose git history holds one note of each fate.
Run: python3 -m unittest tests.test_notes_audit -v"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent


def note(title: str, body: str, created: str, **extra) -> str:
    meta = {"title": title, "type": "project", "cwd": "/srv/app", "host": "mac", "created": created, **extra}
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in meta.items()) + "---\n" + body + "\n"


def page(title: str, body: str, sources=(), gated: str = "") -> str:
    src = "".join(f"  - {s}\n" for s in sources)
    return (f"---\ntitle: {title}\nsummary: about {title}\nkind: topic\nscope: global\ntags: []\n"
            f"sources:\n{src}updated: 2026-11-01\n" + (f"gated: {gated}\n" if gated else "") + "---\n\n" + body + "\n")


FOLDED = "_agent--20261101-090000-mac-aaaaa1.md"
THIN = "_agent--20261101-090100-mac-aaaaa2.md"
MISMATCH = "_agent--20261101-090200-mac-aaaaa3.md"
DROPPED = "_agent--20261101-090300-mac-aaaaa4.md"
GATED = "_agent--20261101-090400-mac-aaaaa5.md"
DONE = "_agent--20261101-090500-mac-aaaaa6.md"
PENDING = "_agent--20261101-090600-mac-aaaaa7.md"
OLD = "_agent--20261101-090700-mac-aaaaa8.md"
NEW = "_agent--20261101-090800-mac-aaaaa9.md"
PAGE_NOTE = "_agent--20261103-100000-mac-bbbbb1.md"

FOLDED_BODY = "The app runs `/srv/app/run.sh` on port 8443 since 2026-10-30; config in /etc/app/app.toml, build v2.4.1."
THIN_BODY = ("Bench on box7: `bench_v3.py` gave 912.5 tok/s with FLAG_X=on, commit 9f8e7d6c, log /var/log/bench-77.txt, "
             "card RTX4090, driver 565.57.")
ALPHA = ("The app runs `/srv/app/run.sh` on port 8443 since 2026-10-30. Config lives in /etc/app/app.toml; build v2.4.1.\n"
         "The bench box was retired.\nPort 9443 is the new port (`deploy_v2`).")
P_SECTION = ("## Tool moved (2026-11-03)\n\nThe tool is `/opt/p/tool.py`, version 4.5.6, listening on 9123, built at "
             "commit abc1234f with PROFILE_Z.")


class NotesAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="wiki-audit-test-")).resolve()
        cls.wiki = cls.tmp / "wiki"
        (cls.wiki / "pages").mkdir(parents=True)
        (cls.wiki / "inbox").mkdir()
        cls.git("init", "-q", "-b", "main")
        cls.write("pages/alpha.md", page("Alpha", "Nothing yet."))
        cls.write("pages/beta.md", page("Beta", "Beta facts."))
        cls.write("pages/gamma.md", page("Gamma", "Gamma facts."))
        cls.commit("init")
        notes = {
            FOLDED: note("App runs on 8443", FOLDED_BODY, "2026-11-01T09:00:00+05:30"),
            THIN: note("Bench result on box7", THIN_BODY, "2026-11-01T09:01:00+05:30"),
            MISMATCH: note("Gamma uses `gamma_ctl` 3.1.4", "`gamma_ctl` 3.1.4 at /opt/gamma/bin since 2026-10-29.",
                           "2026-11-01T09:02:00+05:30", page="gamma"),
            DROPPED: note("Cache dir moved", "The cache moved to /data/cache-v9 (CACHE_ROOT) on 2026-10-28, 37 GB.",
                          "2026-11-01T09:03:00+05:30"),
            GATED: note("ZEBRA plans", "ZEBRA SECRET BODY 4242", "2026-11-01T09:04:00+05:30", gated="ZEBRA IS MENTIONED"),
            DONE: note("Done: alpha item", "The open item `0123abcd` from wiki://alpha is done.\npending-done: 0123abcd",
                       "2026-11-01T09:05:00+05:30"),
            PENDING: note("Still waiting", "Waiting on the `fold_me` run, 2026-11-01.", "2026-11-01T09:06:00+05:30"),
            OLD: note("Deploy port", "Deploy uses port 7443 via `deploy_v1`.", "2026-11-01T09:07:00+05:30"),
            NEW: note("Deploy port", "Deploy uses port 9443 via `deploy_v2`.", "2026-11-01T09:08:00+05:30"),
        }
        for name, text in notes.items():
            cls.write(f"inbox/{name}", text)
        cls.commit("notes from mac")
        cls.write("pages/alpha.md", page("Alpha", ALPHA, [f"note/{n}" for n in (FOLDED, THIN, MISMATCH, NEW)]))
        for name in (FOLDED, THIN, MISMATCH, DROPPED, DONE, OLD, NEW):
            (cls.wiki / "inbox" / name).unlink()
        cls.commit("import merge-01")
        cls.write("pages/gated-notes-zebra-is-mentioned-abc123.md",
                  page("Gated notes: ZEBRA IS MENTIONED", "## ZEBRA plans\n\nZEBRA SECRET BODY 4242",
                       [f"note/{GATED}"], gated="ZEBRA IS MENTIONED"))
        (cls.wiki / "inbox" / GATED).unlink()
        cls.commit("fold gated notes")
        cls.write("pages/beta.md", page("Beta", "Beta facts.\n\n" + P_SECTION, [f"note/{PAGE_NOTE}"]))
        cls.commit("note on beta: Tool moved")
        cls.write("pages/beta.md", page("Beta", "Beta facts. A tool moved.", [f"note/{PAGE_NOTE}"]))
        cls.commit("dream 2026-11-04")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def git(cls, *args):
        subprocess.run(["git", "-C", str(cls.wiki), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    @classmethod
    def write(cls, rel: str, text: str):
        (cls.wiki / rel).write_text(text)

    @classmethod
    def commit(cls, subject: str):
        cls.git("add", "-A")
        cls.git("commit", "-q", "-m", subject)

    def audit(self, *args) -> subprocess.CompletedProcess:
        env = dict(os.environ, WIKI_HOME=str(self.wiki), WIKI_STATE=str(self.tmp / "state"))
        r = subprocess.run([sys.executable, str(CODE / "wiki.py"), "notes-audit", *args], env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_classes(self):
        data = json.loads(self.audit("--json").stdout)
        by_file = {n["file"]: n for n in data["all"] if "file" in n}
        classes = {f: n["class"] for f, n in by_file.items()}
        self.assertEqual(classes[FOLDED], "folded")
        self.assertEqual(classes[THIN], "folded-thin")
        self.assertEqual(classes[MISMATCH], "page-target-mismatch")
        self.assertEqual(classes[DROPPED], "dropped")
        self.assertEqual(classes[DONE], "done")
        self.assertEqual(classes[PENDING], "pending")
        self.assertEqual(classes[OLD], "superseded")
        self.assertEqual(classes[NEW], "folded")
        self.assertEqual(data["classes"]["gated"], 1)
        self.assertEqual(by_file[DROPPED]["deleted"]["subject"], "import merge-01")
        self.assertEqual(by_file[THIN]["coverageAtFold"], 0.0)
        # a verbatim page note a later model pass rewrote away
        self.assertEqual(classes[PAGE_NOTE], "folded-thin")
        self.assertEqual(by_file[PAGE_NOTE]["source"], "page-note")
        self.assertEqual(by_file[PAGE_NOTE]["rewrittenBy"]["subject"], "dream 2026-11-04")
        self.assertEqual(data["droppedBy"], {f"{by_file[DROPPED]['deleted']['commit']} import merge-01": 1})

    def test_gated_note_is_only_counted(self):
        for args in ((), ("--json",), ("--top", "50")):
            out = self.audit(*args).stdout
            self.assertNotIn("zebra", out.lower())
            self.assertNotIn("4242", out)

    def test_since(self):
        data = json.loads(self.audit("--json", "--since", "2099-01-01").stdout)
        self.assertEqual(data["notes"], 0)


if __name__ == "__main__":
    unittest.main()
