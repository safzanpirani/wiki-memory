#!/usr/bin/env python3
"""Smoke tests: a temp HOME, WIKI_HOME, WIKI_STATE and fake memory dir, and tests/fake_omp.py in place
of the model. Run: python3 -m unittest discover -s tests -v"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
WIKI_PY = CODE / "wiki.py"


def slug(p: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def P(p) -> str:
    """A path as the CLI writes it in scopes and compares it: forward slashes (only differs on Windows)."""
    return Path(p).as_posix()


def script(path: Path, body: str) -> Path:
    """An executable Python script. Windows cannot start a .py by its shebang, so there the returned
    path is a .cmd beside it that runs the script with this interpreter."""
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(0o755)
    if os.name != "nt":
        return path
    cmd = path.with_suffix(".cmd")
    cmd.write_text(f'@"{sys.executable}" "{path}" %*\n')
    return cmd


# Windows has no sandbox for model runs; the tests exercise everything else there.
WIN_ENV = {"USERPROFILE": None, "WIKI_SANDBOX": "0"} if os.name == "nt" else {}


class Base(unittest.TestCase):
    """A fresh temp tree per test class."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="wiki-test-")).resolve()
        home = cls.tmp / "home"
        cls.home = home
        cls.projects = home / ".claude/projects"
        cls.env = dict(os.environ, HOME=str(home), WIKI_HOME=str(cls.tmp / "wiki"), WIKI_STATE=str(cls.tmp / "state"),
                       WIKI_PROJECTS=str(cls.projects), WIKI_OMP_SESSIONS=str(home / ".omp/agent/sessions"),
                       WIKI_EXCLUDE=str(cls.tmp / "exclude.txt"), WIKI_BATCH_CHARS="400",
                       WIKI_OMP=f'"{sys.executable}" "{CODE / "tests/fake_omp.py"}"',
                       WIKI_SEMANTIC="0",
                       GIT_CONFIG_GLOBAL=str(Path.home() / ".gitconfig"))
        cls.env.update({k: str(home) if v is None else v for k, v in WIN_ENV.items()})  # Path.home() reads USERPROFILE there
        cls.dotfiles = P(home / "Development/dotfiles")
        cls.env.update(WIKI_GLOBAL_DIRS=cls.dotfiles, WIKI_RUNNER="omp", WIKI_CONFIG=str(cls.tmp / "config"),
                       WIKI_UMBRELLA=os.pathsep.join([P(home / "Development"), P(home / "Development/projects")]))
        cls.alpha = P(home / "Development/projects/alpha")
        cls.beta = P(home / "Development/beta")
        secret_dir = P(home / "Development/projects/secret")
        (cls.tmp / "exclude.txt").write_text(f"# test\n{secret_dir}\n")
        for cwd, files in [(cls.dotfiles, {"host-main.md": 150, "user-role.md": 150, "feedback-git.md": 150}),
                           (cls.alpha, {"alpha-deploy.md": 200, "alpha-db.md": 200, "alpha-ui.md": 200}),
                           (cls.beta, {"beta-notes.md": 100}),
                           (secret_dir, {"secret-plan.md": 100})]:
            Path(cwd).mkdir(parents=True, exist_ok=True)
            d = cls.projects / slug(cwd) / "memory"
            d.mkdir(parents=True)
            (d.parent / "s.jsonl").write_text(json.dumps({"type": "session", "cwd": cwd}) + "\n")
            for name, size in files.items():
                (d / name).write_text(f"---\nname: {name[:-3]}\ndescription: about {name}\nmetadata:\n  type: project\n"
                                      f"---\n{'fact ' * (size // 5)}\n")
            (d / "MEMORY.md").write_text("# Memory\n")
        g = cls.projects / slug(cls.alpha) / "memory" / "DO NOT READ UNLESS ZEBRA IS MENTIONED.md"
        g.write_text("---\nname: zebra\ndescription: gated\n---\nZEBRA BODY VERBATIM\n")
        cls.gated_src = g.read_text()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def wiki(self, *args, ok=(0,), **env):
        r = subprocess.run([sys.executable, str(WIKI_PY), *args], env={**self.env, **env}, capture_output=True, text=True)
        if r.returncode not in ok:
            self.fail(f"wiki {' '.join(args)} exit {r.returncode}\n{r.stdout}\n{r.stderr}")
        return r

    def j(self, *args, ok=(0,), **env):
        return json.loads(self.wiki(*args, "--json", ok=ok, **env).stdout)

    def py(self, code: str, **env) -> object:
        """Run code against the wiki module in this fixture's env; returns the JSON it prints last."""
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", f"import sys, json; sys.path.insert(0, {str(CODE)!r})\n"
                            "import wiki\n" + code], env={**self.env, **env}, capture_output=True, text=True)
        if r.returncode:
            self.fail(f"python exit {r.returncode}\n{r.stdout}\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def memory(self, cwd: str, name: str, text: str, session: bool = True) -> Path:
        d = self.projects / slug(cwd) / "memory"
        d.mkdir(parents=True, exist_ok=True)
        if session:
            (d.parent / "s.jsonl").write_text(json.dumps({"type": "session", "cwd": cwd}) + "\n")
        (d / name).write_text(text)
        return d / name


class WikiSmoke(Base):

    def test_all(self):
        # plan: excluded project absent, global tier first
        plan = self.j("import", "--all", "--dry-run")["plan"]
        names = [b["name"] for b in plan]
        self.assertTrue(names[0].startswith("g01-dotfiles"), names)
        self.assertFalse(any("secret" in f for b in plan for f in b["files"]))
        self.assertGreaterEqual(len(plan), 4)

        res = self.j("import", "--all", "--parallel", "3")
        self.assertEqual(res["failed"], [])
        self.assertEqual(res["coverage"], 100.0)
        wiki = Path(self.env["WIKI_HOME"])
        # gated copy is verbatim and appears only under ## Gated
        gp = wiki / "pages/gated-zebra-is-mentioned.md"
        self.assertTrue(gp.read_text().endswith(self.gated_src))
        index = (wiki / "index.md").read_text()
        self.assertIn("## Gated\n\n- [[gated-zebra-is-mentioned]] — DO NOT READ UNLESS ZEBRA IS MENTIONED", index)
        self.assertNotIn("ZEBRA BODY", index)
        # parallel collisions went through the inbox and were merged; nothing left behind
        self.assertEqual(list((wiki / "inbox").glob("*.md")), [])
        self.assertIn("- merged shared-tool--", (wiki / "pages/shared-tool.md").read_text())
        subjects = subprocess.run(["git", "-C", str(wiki), "log", "--format=%s"], capture_output=True,
                                  text=True).stdout.splitlines()
        for n in names:
            self.assertIn(f"import {n}", subjects)
        self.assertTrue(any(s.startswith("import merge-") for s in subjects))

        # resumable: a second run starts no batch
        again = self.j("import", "--all")
        self.assertFalse(any(r["batch"] in names for r in again["results"]))

        cov = self.j("import", "--report")
        self.assertEqual(cov["missing"], [])
        self.assertEqual(cov["gatedCovered"], 1)

        # status / index / search / backlinks / read
        st = self.j("status")
        self.assertGreater(st["byKind"]["project"], 0)
        self.assertEqual(st["byKind"]["gated"], 1)
        scoped = self.j("index", "--cwd", self.alpha)
        lines = "\n".join(line for s in scoped["sections"] for line in s["lines"])
        self.assertIn("[[alpha]]", lines)
        self.assertNotIn("[[beta]]", lines)
        self.assertIn("[[shared-tool]]", lines)
        self.assertEqual(scoped["hubs"][0], "alpha")
        hits = self.j("search", "alpha", "deploy")["hits"]
        self.assertEqual(hits[0]["slug"], "alpha-deploy")
        self.assertFalse(any(h["slug"].startswith("gated-") for h in self.j("search", "zebra", ok=(0, 1))["hits"]))
        self.assertTrue(any(h["slug"].startswith("gated-") for h in self.j("search", "zebra", "--gated")["hits"]))
        # --read: the top hit's page comes with the listing, as `wiki read` prints it
        both = self.j("search", "alpha", "deploy", "--read")
        self.assertEqual(both["hits"], hits)
        self.assertEqual([p["slug"] for p in both["pages"]], ["alpha-deploy"])
        self.assertEqual(both["pages"][0], self.j("read", "alpha-deploy")[0])
        self.assertEqual(len(self.j("search", "alpha", "--read", "2")["pages"]), 2)
        text = self.wiki("search", "alpha", "deploy", "--read").stdout
        self.assertIn("[[alpha-deploy]]", text.split("<!-- pages/")[0])
        self.assertIn("<!-- pages/alpha-deploy.md -->", text)
        self.assertEqual(self.j("search", "no-such-term-anywhere", "--read", ok=(1,))["pages"], [])
        # --read anywhere: before the terms, as --read=N; N below 1 is refused
        self.assertEqual([p["slug"] for p in self.j("search", "--read", "alpha", "deploy")["pages"]], ["alpha-deploy"])
        self.assertEqual(self.j("search", "--read", "alpha", "deploy")["terms"], ["alpha", "deploy"])
        self.assertEqual(len(self.j("search", "--read=2", "alpha")["pages"]), 2)
        self.assertEqual(len(self.j("search", "--read", "2", "alpha")["pages"]), 2)
        for bad in (["--read", "0"], ["--read=-1"], ["--read", "-3"]):
            self.wiki("search", "alpha", *bad, ok=(2,))
        # gated pages: the hit shows only its trigger, and --read never prints the body
        gated_hit = next(h for h in self.j("search", "zebra", "--gated")["hits"] if h["gated"])
        self.assertEqual(gated_hit["snippet"], "DO NOT READ UNLESS " + gated_hit["gated"])
        self.assertEqual(gated_hit["summary"], gated_hit["snippet"])
        read_gated = self.j("search", "zebra", "body", "verbatim", "--gated", "--read", "5")
        self.assertTrue(any(h["gated"] for h in read_gated["hits"]))
        self.assertFalse(any(p["gated"] for p in read_gated["pages"]))
        gated_text = self.wiki("search", "zebra", "body", "verbatim", "--gated", "--read").stdout
        self.assertNotIn("ZEBRA BODY VERBATIM", gated_text)
        self.assertIn("not read: `wiki read gated-", gated_text)
        self.assertIn("alpha", self.j("backlinks", "alpha-db")["backlinks"])
        self.assertEqual(self.j("read", "alpha")[0]["slug"], "alpha")
        # a result's address opens the page it names
        self.assertEqual(hits[0]["address"], "wiki://" + hits[0]["slug"])
        self.assertEqual(self.j("read", hits[0]["address"])[0]["slug"], hits[0]["slug"])
        self.assertIn("alpha", self.j("backlinks", "wiki://alpha-db")["backlinks"])

        # graph: the page data holds no gated page, and --anon holds no title, slug or summary
        def graph(*flags):
            path = self.j("graph", "-o", str(Path(self.env["WIKI_HOME"]).parent / "graph.html"), *flags)["path"]
            return json.loads(Path(path).read_text().split("const D = ", 1)[1].split(";\n", 1)[0])
        g = graph()
        slugs = [n["s"] for n in g["nodes"]]
        self.assertIn([slugs.index("alpha"), slugs.index("alpha-db")], g["links"])
        self.assertFalse(any(s.startswith("gated-") for s in slugs))
        anon = graph("--anon")
        self.assertEqual(len(anon["nodes"]), len(slugs))
        self.assertEqual({(n["t"], n["d"]) for n in anon["nodes"]}, {("", "")})
        self.assertFalse(set(slugs) & {n["s"] for n in anon["nodes"]})
        self.assertNotIn("beta", [n["s"] for n in graph("--cwd", self.alpha)["nodes"]])
        self.assertEqual(self.j("graph")["path"], str(Path(self.env["WIKI_STATE"]) / "graph.html"))

        # graph: the page data holds no gated page, and --anon holds no title, slug or summary
        def graph(*flags):
            path = self.j("graph", "-o", str(Path(self.env["WIKI_HOME"]).parent / "graph.html"), *flags)["path"]
            return json.loads(Path(path).read_text().split("const D = ", 1)[1].split(";\n", 1)[0])
        g = graph()
        slugs = [n["s"] for n in g["nodes"]]
        self.assertIn([slugs.index("alpha"), slugs.index("alpha-db")], g["links"])
        self.assertFalse(any(s.startswith("gated-") for s in slugs))
        anon = graph("--anon")
        self.assertEqual(len(anon["nodes"]), len(slugs))
        self.assertEqual({(n["t"], n["d"]) for n in anon["nodes"]}, {("", "")})
        self.assertFalse(set(slugs) & {n["s"] for n in anon["nodes"]})

        # context: hub + core page bodies, inside budget, no gated body
        ctx = self.j("context", "--cwd", self.alpha, "--budget-chars", "3000")
        self.assertLessEqual(ctx["chars"], 3000)
        self.assertIn("alpha", ctx["pagesIncluded"])
        self.assertIn("user-profile", ctx["pagesIncluded"])
        self.assertNotIn("ZEBRA BODY", ctx["text"])
        for budget in ("900", "300"):
            small = self.j("context", "--cwd", self.alpha, "--budget-chars", budget)
            self.assertLessEqual(len(small["text"]), int(budget))
        full = self.j("context", "--cwd", self.alpha, "--instructions")
        self.assertEqual(full["chars"], len(full["text"]))
        self.assertIn("wiki note --type", full["text"])
        # the recall list names dejavu only when it is on PATH
        no_dejavu = os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep)
                                    if d and not shutil.which("dejavu", path=d))
        fake_bin = self.tmp / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        script(fake_bin / "dejavu", "")
        for path, expected in ((no_dejavu, False), (f"{fake_bin}{os.pathsep}{no_dejavu}", True)):
            r = subprocess.run([sys.executable, str(WIKI_PY), "context", "--cwd", self.alpha, "--instructions"],
                               env={**self.env, "PATH": path}, capture_output=True, text=True, check=True)
            self.assertEqual("`dejavu <terms>`" in r.stdout, expected)
            hook = subprocess.run([sys.executable, str(WIKI_PY), "hook", "text"], input=json.dumps({"cwd": self.alpha}),
                                  env={**self.env, "PATH": path}, capture_output=True, text=True, check=True)
            self.assertEqual("`dejavu <terms>`" in hook.stdout, expected)
        tiny = self.j("context", "--cwd", self.alpha, "--budget-chars", "60")
        self.assertLessEqual(tiny["chars"], 60)
        self.assertTrue(tiny["headerCut"])
        self.wiki("context", "--cwd", self.alpha, "--budget-chars", "0", ok=(2,))

        # lint: break a page, --fix normalizes it and the index
        lint = self.j("lint", ok=(0, 3))
        self.assertFalse(lint["indexDrift"])
        bad = wiki / "pages/beta.md"
        bad.write_text(bad.read_text().replace("tags: [test]\n", "").replace("updated: 2026-11-13\n", "")
                       + "\n[[nowhere]]\n")
        lint = self.j("lint", ok=(3,))
        self.assertIn({"page": "beta", "link": "nowhere"}, lint["dangling"])
        self.assertTrue(any(e["page"] == "beta" and e["error"] == "missing updated" for e in lint["frontmatter"]))
        fixed = self.j("lint", "--fix", ok=(0, 3))
        self.assertIn("beta", fixed["fixed"]["pages"])
        self.assertFalse(any(e["page"] == "beta" for e in fixed["frontmatter"]))

        # undo: revert the dream's commit, and a conflict once a page changed afterwards
        dream = self.j("dream", "--since-hours", "1")
        self.assertTrue(dream["ok"], dream)
        self.assertTrue((wiki / "pages/dream-note.md").exists())
        dry = self.j("undo", dream["commit"], "--dry-run")
        self.assertEqual([f["action"] for f in dry["files"]], ["delete"])
        self.assertTrue((wiki / "pages/dream-note.md").exists())
        self.j("undo", dream["commit"])
        self.assertFalse((wiki / "pages/dream-note.md").exists())
        self.assertIn("undo", self.wiki("log", "-n", "1").stdout)
        alpha_commit = subprocess.run(["git", "-C", str(wiki), "log", "-1", "--format=%H", "--", "pages/alpha.md"],
                                      capture_output=True, text=True).stdout.strip()
        (wiki / "pages/alpha.md").write_text((wiki / "pages/alpha.md").read_text() + "\nlocal edit\n")
        conf = self.j("undo", alpha_commit, "--dry-run", ok=(3,))
        self.assertIn("pages/alpha.md", [c["path"] for c in conf["conflicts"]])
        self.assertTrue(self.j("history", "alpha")["commits"])
        self.assertIn("local edit", self.j("diff")["patch"])


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


class Completion(Base):
    def test_coverage_decides_done(self):
        wiki = Path(self.env["WIKI_HOME"])
        # a run that exits 0 and writes nothing commits, but leaves its batches to redo
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--all", "--json"],
                           env=dict(self.env, FAKE_OMP_NOOP="1"), capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(json.loads(r.stdout)["coverage"], 0.0)
        states = self.j("import", "--all", "--dry-run")["states"]
        self.assertTrue(states and all(s["state"] == "redo" for s in states.values()), states)

        # the next run imports them; after it every batch is done and a further run starts none
        self.assertEqual(self.j("import", "--all")["coverage"], 100.0)
        dry = self.j("import", "--all", "--dry-run")
        self.assertTrue(all(s["state"] == "done" for s in dry["states"].values()), dry["states"])
        names = [b["name"] for b in dry["plan"]]
        self.assertFalse([r["batch"] for r in self.j("import", "--all")["results"] if r["batch"] in names])

        # pages gone (an undo, a hand edit): the batch runs again for the files no page lists any more
        holder = next(b["name"] for b in dry["plan"] if any(f.endswith("/alpha-db.md") for f in b["files"]))
        (wiki / "pages/alpha.md").unlink()
        (wiki / "pages/alpha-db.md").unlink()
        git(wiki, "commit", "-qam", "drop pages")
        st = self.j("import", "--all", "--dry-run")["states"][holder]
        self.assertEqual((st["state"], [f.rsplit("/", 1)[1] for f in st["files"]]), ("redo", ["alpha-db.md"]))
        res = self.j("import", "--all")
        self.assertEqual([r["batch"] for r in res["results"] if r["batch"] in names], [holder])
        self.assertTrue((wiki / "pages/alpha-db.md").exists())

        # a file gated after the plan was stored is dropped from it and copied verbatim instead
        note = self.projects / slug(self.beta) / "memory/beta-notes.md"
        note.write_text("---\nname: beta\ndescription: >-\n  private. DO NOT READ\n  UNLESS the user says BETA\n---\n"
                        "BETA PRIVATE BODY\n")
        rel = f"{slug(self.beta)}/memory/beta-notes.md"
        self.assertIn(rel, self.j("import", "--all", "--dry-run")["dropped"])
        self.j("import", "--all")
        self.assertIn("DO NOT READ UNLESS the user says BETA", (wiki / "index.md").read_text())
        gated = [p for p in (wiki / "pages").glob("gated-*.md") if rel in p.read_text()]
        self.assertEqual(len(gated), 1)
        self.assertTrue(gated[0].read_text().endswith("BETA PRIVATE BODY\n"))


class ProviderLimit(Base):
    def test_limit_stops_new_batches(self):
        calls = self.tmp / "calls"
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--all", "--parallel", "1"],
                           env=dict(self.env, FAKE_OMP_LIMIT="1", FAKE_OMP_CALLS=str(calls)),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"provider limit: retry after \d\d:\d\d")
        self.assertEqual(len(calls.read_text().splitlines()), 1)  # no batch launched after the 429
        dry = self.j("import", "--all", "--dry-run")
        subjects = git(Path(self.env["WIKI_HOME"]), "log", "--format=%s").splitlines()
        batch_commits = [s for s in subjects for b in dry["plan"] if s.startswith(f"import {b['name']}")]
        self.assertEqual(batch_commits, [])  # the limited run changed nothing, so it left no empty partial
        self.assertTrue(all(s["state"] == "todo" for s in dry["states"].values()), dry["states"])


class Refresh(Base):
    def test_refresh_changed_sources(self):
        wiki = Path(self.env["WIKI_HOME"])
        self.assertEqual(self.j("import", "--all")["coverage"], 100.0)
        rel = f"{slug(self.alpha)}/memory/alpha-db.md"
        self.assertEqual(self.j("import", "--refresh-project", self.alpha, "--dry-run")["plan"], [])
        self.wiki("import", "--refresh", "nowhere/memory/x.md", ok=(2,))

        src = self.projects / rel
        src.write_text(src.read_text() + "NEW FACT: the db moved to port 6543\n")
        dry = self.j("import", "--refresh-project", self.alpha, "--dry-run")
        self.assertEqual([b["files"] for b in dry["plan"]], [[rel]])  # only the changed file
        self.assertRegex(dry["plan"][0]["name"], r"^refresh-\d{8}-\d{6}-[0-9a-f]{4}-1$")
        self.assertEqual(self.j("import", "--refresh", str(src), "--dry-run")["plan"][0]["files"], [rel])

        prompts = self.tmp / "refresh-prompts"
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--refresh-project", self.alpha, "--json"],
                           env=dict(self.env, FAKE_OMP_PROMPT=str(prompts)), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        name = next(x["batch"] for x in json.loads(r.stdout)["results"] if x["batch"].startswith("refresh-"))
        self.assertIn(f"import {name}", git(wiki, "log", "--format=%s").splitlines())
        self.assertIn("supersedes what the pages say", prompts.read_text())
        self.assertIn("NEW FACT", (wiki / "pages/alpha-db.md").read_text())
        # the clean refresh is in the ledger: nothing is stale any more
        self.assertEqual(self.j("import", "--refresh-project", self.alpha, "--dry-run")["plan"], [])


class LedgerBase(Base):
    """Freshness by the ingestion ledger: each test imports everything first."""

    def setUp(self):
        self.wiki_dir = Path(self.env["WIKI_HOME"])
        self.assertEqual(self.j("import", "--all")["coverage"], 100.0)
        self.rel = f"{slug(self.alpha)}/memory/alpha-db.md"
        self.src = self.projects / self.rel

    def ledger(self) -> dict:
        f = Path(self.env["WIKI_STATE"]) / "ingested.json"
        return json.loads(f.read_text()) if f.exists() else {}

    def stale(self) -> list[str]:
        plan = self.j("import", "--refresh-project", self.alpha, "--dry-run")["plan"]
        return [f for b in plan for f in b["files"]]

    def unlist(self, rel: str) -> None:
        """Drop rel from the `sources` of every page that lists it."""
        for p in (self.wiki_dir / "pages").glob("*.md"):
            text = p.read_text()
            for line in (f"  - {rel}\n", f"  - {json.dumps(rel)}\n"):  # pages quote a leading `-`
                text = text.replace(line, "")
            p.write_text(text)

    def sha256(self, path: Path) -> str:
        import hashlib
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def compiles(self, calls: Path) -> int:
        return sum(1 for line in calls.read_text().splitlines() if line.startswith("You are compiling"))


class LedgerSameMinute(LedgerBase):
    def test_two_refreshes_in_one_minute_both_run(self):
        names = []
        for fact in ("FIRST FACT", "SECOND FACT"):
            self.src.write_text(self.src.read_text() + fact + "\n")
            res = self.j("import", "--refresh", str(self.src))
            ran = [r for r in res["results"] if r["batch"].startswith("refresh-")]
            self.assertEqual([(r["rc"], r["left"]) for r in ran], [(0, [])], res)
            self.assertRegex(ran[0]["batch"], r"^refresh-\d{8}-\d{6}-[0-9a-f]{4}-1$")
            names.append(ran[0]["batch"])
        self.assertNotEqual(names[0], names[1])
        self.assertIn("SECOND FACT", (self.wiki_dir / "pages/alpha-db.md").read_text())
        self.assertEqual(self.ledger()[self.rel]["sha256"], self.sha256(self.src))
        self.assertEqual(self.stale(), [])


class LedgerLastReference(LedgerBase):
    def test_losing_last_reference_is_stale(self):
        self.assertEqual(self.stale(), [])
        self.unlist(self.rel)
        git(self.wiki_dir, "commit", "-qam", "drop the last reference")
        self.assertEqual(self.ledger()[self.rel]["sha256"], self.sha256(self.src))  # content unchanged
        self.assertEqual(self.stale(), [self.rel])


class LedgerMovedReference(LedgerBase):
    def test_moved_reference_is_not_stale_and_mark_ingested(self):
        self.unlist(self.rel)
        beta = self.wiki_dir / "pages/beta.md"
        beta.write_text(beta.read_text().replace("sources:\n", f"sources:\n  - {json.dumps(self.rel)}\n", 1))
        git(self.wiki_dir, "commit", "-qam", "move the reference to beta")
        future = time.time() + 30  # touched, not changed: the old mtime-vs-commit check called this stale
        os.utime(self.src, (future, future))
        self.assertEqual(self.stale(), [])

        # without a ledger entry the mtime fallback decides; --mark-ingested records what pages list now
        (Path(self.env["WIKI_STATE"]) / "ingested.json").unlink()
        old = time.time() - 3600  # the other files must predate the import commit by more than a second
        for f in self.src.parent.glob("*.md"):
            if f != self.src:
                os.utime(f, (old, old))
        self.assertEqual(self.stale(), [self.rel])
        marked = self.j("import", "--mark-ingested")
        self.assertEqual(marked["marked"], 8)  # 7 memory files and the gated one
        self.assertEqual(self.ledger()[self.rel]["sha256"], self.sha256(self.src))
        self.assertEqual(self.stale(), [])


class LedgerEditDuringRun(LedgerBase):
    def test_edit_during_refresh_stays_stale(self):
        self.src.write_text(self.src.read_text() + "STAGED FACT\n")
        staged = self.sha256(self.src)
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--refresh", str(self.src), "--json"],
                           env=dict(self.env, FAKE_OMP_EDIT=str(self.src), WIKI_SANDBOX="0"),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        page = (self.wiki_dir / "pages/alpha-db.md").read_text()
        self.assertIn("STAGED FACT", page)
        self.assertNotIn("EDITED MID-RUN", page)
        self.assertIn("EDITED MID-RUN", self.src.read_text())
        self.assertEqual(self.ledger()[self.rel]["sha256"], staged)  # what the run saw, not the file now
        self.assertEqual(self.stale(), [self.rel])


class LedgerFailedCheck(LedgerBase):
    def test_exit_zero_with_failed_check_is_retried_and_not_recorded(self):
        new = self.memory(self.alpha, "alpha-new.md", "---\nname: alpha-new\ndescription: d\n---\nnew fact\n")
        rel = f"{slug(self.alpha)}/memory/alpha-new.md"
        self.assertEqual(self.stale(), [rel])  # no page lists it

        calls = self.tmp / "noop-calls"
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--refresh-project", self.alpha, "--json"],
                           env=dict(self.env, FAKE_OMP_NOOP="1", FAKE_OMP_CALLS=str(calls)),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.compiles(calls), 2)  # the run and one retry, both exit 0 with the file uncovered
        ran = [x for x in json.loads(r.stdout)["results"] if x["batch"].startswith("refresh-")]
        self.assertEqual([(x["rc"], x["left"], x["batch"].endswith("-retry")) for x in ran], [(0, [rel], True)])
        self.assertNotIn(rel, self.ledger())
        self.assertEqual(self.stale(), [rel])

        calls2 = self.tmp / "noop-once-calls"
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--refresh-project", self.alpha, "--json"],
                           env=dict(self.env, FAKE_OMP_NOOP_ONCE=str(self.tmp / "noop-once"),
                                    FAKE_OMP_CALLS=str(calls2)), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.compiles(calls2), 2)  # the failed check got its retry, which covered the file
        ran = [x for x in json.loads(r.stdout)["results"] if x["batch"].startswith("refresh-")]
        self.assertEqual([(x["left"], x["batch"].endswith("-retry")) for x in ran], [([], True)])
        self.assertEqual(self.ledger()[rel]["sha256"], self.sha256(new))
        self.assertEqual(self.stale(), [])


class RefreshAll(LedgerBase):
    def test_refresh_all_takes_every_projects_stale_files(self):
        def files(res: dict) -> list[str]:
            return sorted(f for b in res["plan"] for f in b["files"])

        self.assertEqual(files(self.j("import", "--refresh-all", "--dry-run")), [])
        beta_rel = f"{slug(self.beta)}/memory/beta-notes.md"
        secret = self.projects / slug(str(self.home / "Development/projects/secret")) / "memory/secret-plan.md"
        gated = self.projects / slug(self.alpha) / "memory/DO NOT READ UNLESS ZEBRA IS MENTIONED.md"
        for f in (self.src, self.projects / beta_rel, secret, gated):
            f.write_text(f.read_text() + "REFRESHED FACT\n")

        dry = self.j("import", "--refresh-all", "--dry-run")
        self.assertEqual(files(dry), sorted([self.rel, beta_rel]))  # not the excluded or the gated file
        self.assertEqual(len(dry["plan"]), 2)  # one batch per project
        self.assertRegex(self.wiki("import", "--refresh-all", "--dry-run").stdout, r"^2 batches, \d+ KB, 2 files")

        dump = self.tmp / "refresh-all-dump"
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--refresh-all", "--json"],
                           env=dict(self.env, FAKE_OMP_DUMP=str(dump)), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = dump.read_text()
        self.assertNotIn("secret-plan", seen)
        self.assertNotIn("ZEBRA BODY", seen)
        self.assertIn("REFRESHED FACT", (self.wiki_dir / "pages/alpha-db.md").read_text())
        self.assertIn("REFRESHED FACT", (self.wiki_dir / "pages/beta-notes.md").read_text())
        gated_pages = [p.read_text() for p in (self.wiki_dir / "pages").glob("gated-*.md")]
        self.assertTrue(any("ZEBRA BODY VERBATIM\nREFRESHED FACT" in t for t in gated_pages))  # re-copied, no model
        self.assertEqual(files(self.j("import", "--refresh-all", "--dry-run")), [])


class Staging(Base):
    def test_staged_sources_are_redacted(self):
        token = "ghp_" + "c" * 30
        src = self.projects / slug(self.beta) / "memory/beta-notes.md"
        src.write_text(src.read_text() + f"deploy key {token}\n")
        dump = self.tmp / "model-input"
        r = subprocess.run([sys.executable, str(WIKI_PY), "import", "--project", self.beta],
                           env=dict(self.env, FAKE_OMP_DUMP=str(dump)), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = dump.read_text()
        self.assertIn("deploy key [REDACTED-SECRET]", seen)
        self.assertNotIn(token, seen)
        self.assertIn(token, src.read_text())  # the memory file itself is untouched


class Notes(Base):
    def test_note_context_fold(self):
        self.wiki("init")
        token = "sk-" + "a1B2" * 8
        n = self.j("note", "--title", f"Deploys go through make {token}", "--type", "project", "--cwd", self.alpha,
                   "--body", f"alpha deploys with make, key {token}")
        text = Path(n["note"]).read_text()
        self.assertNotIn(token, text)  # neither the title nor the body keeps a token
        self.assertIn("[REDACTED-SECRET]", text)
        self.assertTrue(Path(n["note"]).name.startswith("_agent--"))
        r = subprocess.run([sys.executable, str(WIKI_PY), "note", "--title", "Prefers short replies", "--type", "user"],
                           env=self.env, input="reply in under ten lines\n", capture_output=True, text=True,
                           cwd=self.beta)
        self.assertEqual(r.returncode, 0, r.stderr)
        # a trigger with a line break that would end the frontmatter key must still gate the note
        self.wiki("note", "--title", "Zebra plan", "--type", "project", "--cwd", self.alpha, "--gated",
                  "do not read unless ZEBRA IS\ngated: ", "--body", "ZEBRA NOTE BODY")
        self.wiki("note", "--title", "x", "--type", "nope", "--body", "y", ok=(2,))
        self.wiki("note", "--title", "x", "--type", "user", "--body", "  ", ok=(2,))
        self.wiki("note", "--title", "x", "--type", "user", "--body", "y", "--cwd", "/tmp/a\n---\nb", ok=(2,))
        # two triggers that start alike must not share a page
        long = "the yellow giraffe project is named in the task by the user"
        self.wiki("note", "--title", "G1", "--type", "project", "--gated", long + " once", "--body", "GIRAFFE ONE")
        self.wiki("note", "--title", "G2", "--type", "project", "--gated", long + " twice", "--body", "GIRAFFE TWO")

        alpha = self.j("context", "--cwd", self.alpha)
        self.assertIn("alpha deploys with make", alpha["text"])
        self.assertIn("reply in under ten lines", alpha["text"])  # user notes apply everywhere
        self.assertNotIn("ZEBRA NOTE BODY", alpha["text"])
        self.assertEqual(len(alpha["notesIncluded"]), 2)
        beta = self.j("context", "--cwd", self.beta)
        self.assertNotIn("alpha deploys with make", beta["text"])  # another project's note stays out
        self.assertIn("reply in under ten lines", beta["text"])
        small = self.j("context", "--cwd", self.alpha, "--budget-chars", "900")
        self.assertLessEqual(small["chars"], 900)
        self.assertEqual([x["title"] for x in self.j("notes", "--cwd", self.beta)], ["Prefers short replies"])
        listed = self.j("notes", "--all")
        self.assertEqual(len(listed), 5)
        zebra = next(x for x in listed if x["title"] == "Zebra plan")
        self.assertEqual((zebra["gated"], zebra["body"]), ("ZEBRA IS gated:", None))  # listed, body withheld
        self.assertNotIn("ZEBRA NOTE BODY", self.wiki("notes", "--all").stdout)
        self.assertNotIn("ZEBRA NOTE BODY", json.dumps(listed))  # nor any other field of --json

        r = subprocess.run([sys.executable, str(WIKI_PY), "fold"], env=dict(self.env, WIKI_NOTES_ONLY="1"),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)  # a notes-only host never runs a model pass
        self.assertEqual(len(self.j("notes", "--all")), 5)

        res = self.j("fold")
        self.assertEqual((res["folded"], res["left"]), (5, 0))
        pages = self.tmp / "wiki/pages"
        self.assertIn("alpha deploys with make", (pages / "agent-notes-alpha.md").read_text())
        self.assertIn("agent-notes-alpha", self.wiki("index", "--cwd", self.alpha).stdout)
        self.assertNotIn("agent-notes-alpha", self.wiki("index", "--cwd", self.beta).stdout)
        page = (pages / "agent-notes.md").read_text()
        self.assertIn("reply in under ten lines", page)
        giraffes = sorted(f.read_text() for f in pages.glob("gated-notes-the-yellow-giraffe-*.md"))
        self.assertEqual(len(giraffes), 2)
        self.assertTrue("GIRAFFE ONE" in giraffes[0] and "GIRAFFE TWO" not in giraffes[0], giraffes[0])
        # the gated note went to a gated page without passing through the model
        self.assertNotIn("ZEBRA", page)
        self.assertEqual(self.j("search", "ZEBRA NOTE BODY", ok=(1,))["hits"], [])
        hit = self.j("search", "ZEBRA NOTE BODY", "--gated")["hits"]
        self.assertEqual(len(hit), 1)
        self.assertTrue(hit[0]["slug"].startswith("gated-notes-zebra-is-gated-"), hit)
        self.assertNotIn("ZEBRA NOTE BODY", self.j("context", "--cwd", self.alpha)["text"])
        self.assertEqual(self.j("lint", ok=(0, 3))["frontmatter"], [])
        self.assertEqual(self.j("notes", "--all"), [])
        self.assertNotIn("Recent notes", self.j("context", "--cwd", self.alpha)["text"])


class Sync(Base):
    def test_notes_travel_between_hosts(self):
        """The Mac folds; a second host only adds notes. Both sync through one remote without conflicts."""
        self.wiki("init")
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        mac = self.tmp / "wiki"
        self.wiki("sync", ok=(2,))  # no remote yet
        subprocess.run(["git", "-C", str(mac), "remote", "add", "origin", str(remote)], check=True)
        subprocess.run(["git", "-C", str(mac), "push", "-q", "origin", "HEAD:main"], check=True)
        other = self.tmp / "wiki-other"
        subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
        oenv = dict(self.env, WIKI_HOME=str(other), WIKI_STATE=str(self.tmp / "state-other"))

        def other_wiki(*args):
            r = subprocess.run([sys.executable, str(WIKI_PY), *args], env=oenv, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            return r

        other_wiki("note", "--title", "From the other host", "--type", "reference", "--body", "other host fact")
        self.wiki("note", "--title", "From the Mac", "--type", "reference", "--body", "mac fact")
        other_wiki("sync")
        self.wiki("sync")
        self.assertEqual(len(self.j("notes", "--all")), 2)
        self.assertEqual(self.j("fold")["folded"], 2)
        self.wiki("sync")
        other_wiki("note", "--title", "Second", "--type", "reference", "--body", "written before the pull")
        other_wiki("sync")
        unrelated = mac / "local-draft.md"
        unrelated.write_text("Do not publish this.\n")
        ignored = mac / "pages/local-only.md"
        ignored.write_text("---\ntitle: Confidential title\nsummary: Confidential summary\nkind: topic\n"
                           "scope: global\nupdated: 2026-11-20\n---\n\nPrivate.\n")
        (mac / ".git/info/exclude").write_text("/pages/local-only.md\n")
        self.assertIn("other host fact", "".join(f.read_text() for f in (other / "pages").glob("agent-notes*.md")))
        left = json.loads(other_wiki("notes", "--all", "--json").stdout)
        self.assertEqual([x["title"] for x in left], ["Second"])  # folded notes are gone, the new one survives
        self.wiki("sync")
        self.assertEqual([x["title"] for x in self.j("notes", "--all")], ["Second"])
        self.assertEqual(unrelated.read_text(), "Do not publish this.\n")
        self.assertEqual(git(remote, "ls-tree", "HEAD", "--", unrelated.name), "")
        self.assertEqual(git(remote, "ls-tree", "HEAD", "--", "pages/local-only.md"), "")
        self.assertNotIn("Confidential", git(remote, "show", "HEAD:index.md"))
        self.assertIn("Confidential summary", ignored.read_text())
        tracked = mac / "SCHEMA.md"
        original = tracked.read_bytes()
        tracked.write_bytes(original + b"uncommitted\n")
        head = git(remote, "rev-parse", "HEAD")
        queued = Path(self.j("note", "--title", "Still local", "--type", "user", "--body", "Keep pending")["note"])
        self.assertIn("tracked or staged edits", self.j("sync", ok=(1,))["error"])
        self.assertEqual(git(remote, "rev-parse", "HEAD"), head)
        self.assertEqual(git(mac, "ls-files", "--", f"inbox/{queued.name}"), "")
        self.assertTrue(tracked.read_bytes().endswith(b"uncommitted\n"))
        tracked.write_bytes(original)

    def test_sync_after_a_killed_rebase_keeps_new_notes(self):
        self.wiki("init")

        def g(repo, *args):
            return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        mac, remote = self.tmp / "wiki", self.tmp / "remote2.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        (mac / "shared.md").write_text("base\n")
        g(mac, "add", "-A")
        g(mac, "commit", "-qm", "base")
        g(mac, "remote", "add", "origin", str(remote))
        g(mac, "remote", "set-url", "origin", str(remote))  # the class shares one wiki; another test set a remote
        g(mac, "push", "-q", "origin", "HEAD:main")
        other = self.tmp / "wiki-other2"
        subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
        # both sides change one file, so the Mac's pull stops in a conflicted rebase, as a killed sync would
        (other / "shared.md").write_text("theirs\n")
        g(other, "commit", "-qam", "theirs")
        g(other, "push", "-q", "origin", "HEAD:main")
        (mac / "shared.md").write_text("ours\n")
        g(mac, "commit", "-qam", "ours")
        self.assertNotEqual(g(mac, "pull", "--rebase", "-q", "origin", "main").returncode, 0)
        self.assertTrue((mac / ".git/rebase-merge").exists() or (mac / ".git/rebase-apply").exists())
        self.wiki("note", "--title", "Saved mid-rebase", "--type", "user", "--body", "must survive")
        before = git(mac, "status", "--porcelain")
        aborted = self.py("import contextlib, io\n"
                          "real_git = wiki.git\n"
                          "def fake_git(*args, **kw):\n"
                          "    if args == ('rebase', '--abort'):\n"
                          "        assert kw.get('check', True)\n"
                          "        raise RuntimeError('git rebase --abort: fixture failure')\n"
                          "    return real_git(*args, **kw)\n"
                          "wiki.git = fake_git\n"
                          "with contextlib.redirect_stdout(io.StringIO()) as stdout:\n"
                          "    assert wiki.main(['sync', '--json']) == 1\n"
                          "print(json.dumps(json.loads(stdout.getvalue())))")
        self.assertIn("git rebase --abort: fixture failure", aborted["error"])
        self.assertEqual(git(mac, "status", "--porcelain"), before)
        self.wiki("sync", ok=(1,))  # the conflict is still there, so the pull fails again and is aborted
        self.assertIn("Saved mid-rebase", [x["title"] for x in self.j("notes", "--all")])
        self.assertEqual(g(mac, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertEqual((mac / "shared.md").read_text(), "ours\n")

    def test_sync_skips_while_locked(self):
        self.wiki("init")
        got = self.py("import subprocess, sys\n"
                      "with wiki.Lock():\n"
                      f"    r = subprocess.run([sys.executable, {str(WIKI_PY)!r}, 'sync'], capture_output=True)\n"
                      "print(json.dumps(r.returncode))")
        self.assertIn(got, (2, 4))


class Public(Base):
    """Setup and no-model verbs."""

    def test_page_note_verify_doctor_install_nightly(self):
        self.assertEqual(self.j("import", "--all")["coverage"], 100.0)
        plan = self.wiki("import", "--refresh-all", "--dry-run").stdout
        self.memory(self.beta, "beta-new.md", "---\nname: n\ndescription: d\n---\nrun `beta deploy --prod` since 2026-01-02, "
                    "then `beta check all`, `beta logs -f` and `beta rollback now`\n")
        est = self.wiki("import", "--refresh-all", "--dry-run").stdout
        self.assertIn("estimate for the", est)
        self.assertNotIn("estimate for the", plan)  # nothing left to do, nothing to estimate

        # the new file is not in any page yet: verify shows its details as missing, then found after a refresh
        before = self.j("verify", "--project", self.beta)
        self.assertEqual((before["details"], before["found"]), (5, 0))
        self.assertEqual(self.j("import", "--refresh-all")["failed"], [])

        # a page note lands verbatim, without a model, and is committed
        calls = self.tmp / "calls.txt"
        env = dict(self.env, FAKE_OMP_CALLS=str(calls))
        r = subprocess.run([sys.executable, str(WIKI_PY), "note", "--type", "project", "--title", "Deploy flag",
                            "--page", "beta", "--body", "use `beta deploy --prod` only"], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        page = (self.tmp / "wiki/pages/beta.md").read_text()
        self.assertIn("## Deploy flag (", page)
        self.assertIn("use `beta deploy --prod` only", page)
        self.assertFalse(calls.exists())
        self.assertEqual(git(self.tmp / "wiki", "status", "--porcelain"), "")
        self.assertEqual(self.j("notes", "--all"), [])
        self.wiki("note", "--type", "project", "--title", "x", "--page", "no-such-page", "--body", "y", ok=(2,))
        gated = next(f.stem for f in (self.tmp / "wiki/pages").glob("gated-*.md"))
        self.wiki("note", "--type", "project", "--title", "x", "--page", gated, "--body", "y", ok=(2,))
        # while a model pass holds the lock the note waits in the inbox and names its page
        got = self.py("import subprocess, sys\n"
                      "with wiki.Lock():\n"
                      f"    r = subprocess.run([sys.executable, {str(WIKI_PY)!r}, 'note', '--type', 'project', '--title', "
                      "'Later', '--page', 'beta', '--body', 'queued fact'], capture_output=True, text=True)\n"
                      "print(json.dumps(r.returncode))")
        self.assertEqual(got, 0)
        self.assertIn("page: beta", next((self.tmp / "wiki/inbox").glob("_agent--*.md")).read_text())

        # install: the Claude Code hook is added once, keeps other settings, and comes out again
        settings = self.home / ".claude/settings.json"
        settings.write_text(json.dumps({"model": "x", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}))
        self.wiki("install", "claude-code", "omp")
        self.wiki("install", "claude-code")
        got = json.loads(settings.read_text())
        self.assertEqual(got["model"], "x")
        cmds = [h["command"] for e in got["hooks"]["SessionStart"] for h in e["hooks"]]
        self.assertEqual(len(cmds), 2)
        self.assertTrue(cmds[1].endswith(" hook claude"), cmds[1])
        # Reinstalling over a pre-cap hook must migrate it, not report it as up to date.
        got["hooks"]["SessionStart"][1]["hooks"][0]["command"] = (
            f'{sys.executable} {WIKI_PY} context --cwd "$CLAUDE_PROJECT_DIR" --instructions')
        settings.write_text(json.dumps(got))
        self.wiki("install", "claude-code")
        got = json.loads(settings.read_text())
        self.assertEqual([h["command"] for e in got["hooks"]["SessionStart"] for h in e["hooks"]], cmds)
        ext = (self.home / ".omp/agent/extensions/wiki-memory.ts").read_text()
        self.assertNotIn("__WIKI_COMMAND__", ext)
        self.assertIn(json.dumps(str(WIKI_PY)), ext)
        doc = {c["check"]: c for c in self.j("doctor")["checks"]}
        self.assertEqual(doc["session hook"]["detail"], "Claude Code, omp")
        self.assertTrue(doc["wiki"]["ok"] and doc["model runner"]["ok"])
        self.assertEqual(doc["pending notes"]["detail"].split(";")[0][:1], "1")
        # another command sharing our entry survives the removal; the file keeps its mode
        got["hooks"]["SessionStart"][1]["hooks"].append({"type": "command", "command": "echo neighbour"})
        settings.write_text(json.dumps(got))
        os.chmod(settings, 0o600)
        self.wiki("install", "claude-code", "omp", "--remove")
        self.assertEqual([h["command"] for e in json.loads(settings.read_text())["hooks"]["SessionStart"] for h in e["hooks"]],
                         ["echo hi", "echo neighbour"])
        if os.name != "nt":
            self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        settings.write_text("{not json")
        self.wiki("install", "claude-code", ok=(2,))
        self.assertEqual(settings.read_text(), "{not json")
        settings.write_text("{}")

        # the other agents: hooks go in beside existing ones, answer in each agent's format, and come out again
        droid, agy = self.home / ".factory/settings.json", self.home / ".gemini/config/hooks.json"
        for f, body in ((droid, {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "other start"}]}],
                                           "Stop": [1]}}), (agy, {"other": {"PreInvocation": []}})):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(body))
        agents = ("droid", "codex", "agy", "opencode", "pi", "skill")
        self.wiki("install", *agents)
        self.wiki("install", *agents)
        cmds = [h["command"] for e in json.loads(droid.read_text())["hooks"]["SessionStart"] for h in e["hooks"]]
        self.assertEqual((len(cmds), cmds[0]), (2, "other start"))
        self.assertTrue(cmds[1].endswith("hook droid"))
        self.assertEqual(len(json.loads((self.home / ".codex/hooks.json").read_text())["hooks"]["SessionStart"]), 1)
        self.assertIn("Droid, OpenCode, Pi, Antigravity", {c["check"]: c for c in self.j("doctor")["checks"]}["session hook"]["detail"])
        self.assertIn("name: wiki-memory", (self.home / ".agents/skills/wiki-memory/SKILL.md").read_text())

        def hook(fmt, stdin, **env):
            r = subprocess.run([sys.executable, str(WIKI_PY), "hook", fmt], input=json.dumps(stdin), env={**self.env, **env},
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        got = json.loads(hook("droid", {"cwd": self.beta}))
        self.assertEqual((got["suppressOutput"], got["hookSpecificOutput"]["hookEventName"]), (True, "SessionStart"))
        self.assertIn("wiki note --type", got["hookSpecificOutput"]["additionalContext"])
        self.assertIn("[[beta]]", got["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("suppressOutput", json.loads(hook("codex", {"cwd": self.beta})))
        # Antigravity runs the hook before every model call: one message per conversation
        log = self.tmp / "agy.jsonl"
        first = json.loads(hook("agy", {"workspacePaths": [self.beta], "transcriptPath": str(log)}))["injectSteps"][0]["userMessage"]
        self.assertIn("[[beta]]", first)
        log.write_text(json.dumps({"type": "USER_INPUT", "content": first}, separators=(",", ":")) + "\n")
        self.assertEqual(hook("agy", {"workspacePaths": [self.beta], "transcriptPath": str(log)}).strip(), "{}")
        # a broken wiki never blocks a session
        self.assertEqual((hook("text", {}, WIKI_HOME=str(self.tmp / "nowhere")), hook("agy", {}, WIKI_HOME=str(self.tmp / "nowhere")).strip()),
                         ("", "{}"))
        if shutil.which("node"):  # OpenCode 1: first message, not again, not a subagent session, again after compaction
            js = self.tmp / "oc.mjs"
            js.write_text(f"""import {{ WikiMemoryPlugin }} from "{(self.home / '.config/opencode/plugins/wiki-memory.js').as_uri()}";
const p = await WikiMemoryPlugin({{ directory: "{self.beta}" }});
const send = async (id) => {{ const o = {{ parts: [{{ type: "text", text: "hi" }}] }}; await p["chat.message"]({{ sessionID: id }}, o); return o.parts[0].text; }};
await p.event({{ event: {{ type: "session.created", properties: {{ info: {{ id: "child", parentID: "s1" }} }} }} }});
const r = [await send("s1"), await send("s1"), await send("child")];
await p.event({{ event: {{ type: "session.compacted", properties: {{ sessionID: "s1" }} }} }});
r.push(await send("s1"));
console.log(JSON.stringify(r.map((t) => t.includes("[[beta]]"))));
""")
            r = subprocess.run(["node", str(js)], env=self.env, capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "[true,false,false,true]", r.stderr)
        if shutil.which("bun"):  # Pi: first turn, not again, again after compaction, not after an extension reload
            ts = self.tmp / "pi.ts"
            ts.write_text(f"""import ext from "{P(self.home / '.pi/agent/extensions/wiki-memory.ts')}";
const h: Record<string, Function> = {{}};
ext({{ on: (e: string, f: Function) => (h[e] = f) }} as never);
const turn = async () => Boolean((await h.before_agent_start({{}}, {{ cwd: "{self.beta}" }}))?.message?.content?.includes("[[beta]]"));
const r: boolean[] = [];
await h.session_start({{ reason: "startup" }}); r.push(await turn(), await turn());
await h.session_compact({{}}); r.push(await turn());
await h.session_start({{ reason: "reload" }}); r.push(await turn());
console.log(JSON.stringify(r));
""")
            r = subprocess.run(["bun", str(ts)], env=self.env, capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "[true,false,true,false]", r.stderr)
        plan = self.j("install", "--dry-run")["targets"]
        self.assertEqual((plan[0], plan[-1]), ("bin", "skill"))
        self.wiki("install", "--remove")
        left = json.loads(droid.read_text())["hooks"]
        self.assertEqual(([h["command"] for e in left["SessionStart"] for h in e["hooks"]], left["Stop"]), (["other start"], [1]))
        self.assertEqual(json.loads(agy.read_text()), {"other": {"PreInvocation": []}})
        self.assertNotIn("SessionStart", json.loads((self.home / ".codex/hooks.json").read_text())["hooks"])
        for gone in (".config/opencode/plugins/wiki-memory.js", ".pi/agent/extensions/wiki-memory.ts", ".agents/skills/wiki-memory"):
            self.assertFalse((self.home / gone).exists(), gone)
        self.wiki("install", "nope", ok=(2,))
        # someone else's `wiki` is never replaced
        if os.name == "nt":
            other = self.home / ".local/bin/wiki.cmd"
            other.parent.mkdir(parents=True, exist_ok=True)
            other.write_text("@echo another program\n")
            self.wiki("install", "bin", ok=(2,))
            self.assertEqual(other.read_text(), "@echo another program\n")
        else:
            other = self.home / ".local/bin/wiki"
            other.parent.mkdir(parents=True, exist_ok=True)
            other.symlink_to("/usr/bin/true")
            self.wiki("install", "bin", ok=(2,))
            self.assertEqual(os.readlink(other), "/usr/bin/true")
        other.unlink()
        # a notes-only host queues a page note instead of editing the page
        r = subprocess.run([sys.executable, str(WIKI_PY), "note", "--type", "project", "--title", "From a notes host",
                            "--page", "beta", "--body", "queued too"], env=dict(self.env, WIKI_NOTES_ONLY="1"),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("queued too", (self.tmp / "wiki/pages/beta.md").read_text())
        self.wiki("install", "schedule", "--at", "25:00", ok=(2,))
        # doctor fails without a runner
        r = subprocess.run([sys.executable, str(WIKI_PY), "doctor"], env=dict(self.env, WIKI_RUNNER="nope"),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout)

        # nightly: refresh (nothing stale) and fold the queued note
        res = self.j("nightly")
        self.assertEqual([(x["step"], x["rc"]) for x in res["steps"]], [("import --refresh-all", 0), ("fold", 0)])
        self.assertEqual(self.j("notes", "--all"), [])

    def test_bootstrap_config_instructions(self):
        home = self.tmp / "fresh"
        env = dict(self.env, HOME=str(home), WIKI_HOME=str(home / "wiki"), WIKI_STATE=str(home / "state"),
                   WIKI_PROJECTS=str(home / ".claude/projects"), WIKI_CONFIG=str(home / "config"),
                   WIKI_OMP_SESSIONS=str(home / "none"), FAKE_OMP_BOOTSTRAP="1", WIKI_EXCLUDE=str(home / "exclude.txt"))
        for k in ("WIKI_GLOBAL_DIRS", "WIKI_UMBRELLA"):
            env.pop(k)
        if os.name == "nt":
            env["USERPROFILE"] = str(home)  # the home directory Windows Python reads

        def w(*args, ok=(0,), **extra):
            r = subprocess.run([sys.executable, str(WIKI_PY), *args], env={**env, **extra}, capture_output=True, text=True)
            self.assertIn(r.returncode, ok, r.stdout + r.stderr)
            return r

        w("init")
        # no memory files: import says so and points at bootstrap
        self.assertIn("wiki bootstrap --dry-run", w("import", "--all").stdout)
        self.assertIn("No sessions found", w("bootstrap", "--dry-run").stdout)
        # a real run with nothing to read still seeds the two pages (and would ask the questions on a TTY)
        empty = {"WIKI_HOME": str(home / "wiki-empty")}
        w("init", **empty)
        w("bootstrap", "--json", WIKI_NOTES_ONLY="1", ok=(2,), **empty)
        res = json.loads(w("bootstrap", "--json", **empty).stdout)
        self.assertEqual((res["seeded"], res["runs"]), (["user-profile", "feedback-working-style"], []))
        # two projects with sessions, one of them excluded
        shop, secret = "/srv/wm-test/shop", "/srv/wm-test/secret"  # temp dirs count as smoke sessions and are skipped
        (home / "exclude.txt").write_text(secret + "\n")
        for cwd, n in ((shop, 3), (secret, 1)):
            d = home / ".claude/projects" / slug(cwd)
            d.mkdir(parents=True)
            for i in range(n):
                lines = [json.dumps({"type": "user", "cwd": cwd, "message": {"role": "user", "content": f"deploy talk {i} " * 200}})]
                (d / f"s{i}.jsonl").write_text("\n".join(lines) + "\n")
        plan = json.loads(w("bootstrap", "--dry-run", "--json").stdout)["plan"]
        self.assertEqual([(Path(b["cwd"]).name, b["sessions"]) for b in plan], [("shop", 3)])
        res = json.loads(w("bootstrap", "--max-sessions", "2", "--json").stdout)
        self.assertEqual(res["seeded"], ["user-profile", "feedback-working-style"])
        self.assertEqual([(Path(r["cwd"]).name, r["ok"]) for r in res["runs"]], [("shop", True)])
        hub = (home / "wiki/pages/hub-shop.md").read_text()
        self.assertIn("Hub from 2 sessions.", hub)  # the cap held, and only shop's sessions were offered
        self.assertNotIn("secret", hub)
        ctx = w("context", "--cwd", shop).stdout
        self.assertIn("Nothing is recorded yet", ctx)  # the seed user page loads until facts replace it
        self.assertEqual(json.loads(w("bootstrap", "--json").stdout)["seeded"], [])

        # config: the file is read, the environment wins, unknown keys are refused
        w("config", "set", "WIKI_NIGHTLY", "fold")
        w("config", "set", "WIKI_FOLD_MODEL", "small")
        w("config", "set", "WIKI_USER_NAMES", "Sam,Sam Lee")
        w("config", "set", "WIKI_NOPE", "x", ok=(2,))
        rows = {r["key"]: r for r in json.loads(w("config", "--json").stdout)["settings"]}
        self.assertEqual((rows["WIKI_NIGHTLY"]["value"], rows["WIKI_NIGHTLY"]["source"]), ("fold", "env file"))
        self.assertEqual(rows["WIKI_USER_NAMES"]["value"], "Sam,Sam Lee")
        self.assertEqual(rows["WIKI_HOME"]["source"], "environment")
        self.assertEqual(rows["WIKI_MAX_TIME"]["source"], "default")
        if os.name != "nt":  # Windows has no owner-only file mode
            self.assertEqual(oct((home / "config/env").stat().st_mode & 0o777), "0o600")
        steps = json.loads(w("nightly", "--json").stdout)["steps"]
        self.assertEqual([x["step"] for x in steps], ["fold"])  # no refresh, no dream, no sync
        self.assertEqual(json.loads(w("nightly", "--json", WIKI_NIGHTLY="").stdout)["steps"], [])
        w("nightly", ok=(2,), WIKI_NIGHTLY="fold,sleep")
        got = subprocess.run([sys.executable, "-X", "utf8", "-c", f"import sys, json; sys.path.insert(0, {str(CODE)!r}); import wiki; "
                              "from pathlib import Path; print(json.dumps([wiki.PASS_MODELS, wiki.runner_command('p', Path('/w'), '5m', "
                              "wiki.PASS_MODELS['fold'][0])[-3:]]))"], env=dict(env, WIKI_RUNNER="claude", WIKI_MODEL="big"),
                             capture_output=True, text=True)
        models, tail = json.loads(got.stdout)
        self.assertEqual(models, {"import": ["big"], "fold": ["small"], "dream": ["big"]})
        self.assertEqual(tail[-2:], ["--model", "small"])
        w("config", "unset", "WIKI_NIGHTLY")
        self.assertEqual({r["key"]: r for r in json.loads(w("config", "--json").stdout)["settings"]}["WIKI_NIGHTLY"]["source"],
                         "default")
        # a value the loader would strip (outer quotes) reads back as it was set
        quoted = '"/opt/Agent Runner/agent" "{prompt}"'
        w("config", "set", "WIKI_RUNNER_CMD", quoted)
        self.assertEqual({r["key"]: r for r in json.loads(w("config", "--json").stdout)["settings"]}["WIKI_RUNNER_CMD"]["value"],
                         quoted)
        w("config", "unset", "WIKI_RUNNER_CMD")

        # instruction blocks: written once, replaced in place, removed without touching the user's own text
        md = home / ".claude/CLAUDE.md"
        md.write_text("# My rules\n\nBe brief.\n")
        w("install", "claude-code", "codex")
        w("install", "claude-code")
        text = md.read_text()
        self.assertTrue(text.startswith("# My rules\n\nBe brief.\n"))
        self.assertEqual(text.count("wiki-memory:begin"), 1)
        self.assertIn("wiki note --type", text)
        codex = (home / ".codex/AGENTS.md").read_text()
        self.assertIn("did not open with the wiki memory block", codex)
        self.assertNotIn("did not open with the wiki memory block", text)  # Claude Code's hook always runs
        doc = {c["check"]: c["detail"] for c in json.loads(w("doctor", "--json", ok=(0, 1)).stdout)["checks"]}
        self.assertEqual(doc["instructions"], "claude-code, codex")
        self.assertIn("none under", doc["memory files"])
        w("install", "claude-code", "codex", "--remove")
        self.assertEqual(md.read_text(), "# My rules\n\nBe brief.\n")
        self.assertEqual((home / ".codex/AGENTS.md").read_text(), "")
        w("install", "omp", "--no-instructions")
        self.assertFalse((home / ".omp/agent/AGENTS.md").exists())
        # CRLF text around a block in the middle plus a stale second copy: one block after install,
        # the user's bytes back after --remove
        mine = "# Rules\r\n\r\nBe brief.\r\n\r\n## More\r\n\r\nNo emoji.\r\n"
        stale = "<!-- wiki-memory:begin (managed by `wiki install`; edits here are overwritten) -->\r\nold\r\n<!-- wiki-memory:end -->\r\n"
        md.write_bytes((mine[:24] + "\r\n" + stale + mine[24:] + "\r\n" + stale).encode())
        w("install", "claude-code")
        raw = md.read_bytes().decode()
        self.assertEqual((raw.count("wiki-memory:begin"), raw.count("\n") - raw.count("\r\n"), "old" in raw), (1, 0, False))
        self.assertTrue(raw.startswith(mine[:24]) and raw.endswith(mine[24:]))
        w("install", "claude-code", "--remove")
        self.assertEqual(md.read_bytes().decode(), mine)

    def test_codex_transcript_reads_dialogue_once(self):
        log = self.tmp / "rollout-test.jsonl"
        events = [{"type": "session_meta", "payload": {"cwd": "/srv/shop"}},
                  {"type": "event_msg", "payload": {"type": "user_message", "message": "Which port?"}},
                  {"type": "response_item", "payload": {"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": "Which port?"}]}},
                  {"type": "response_item", "payload": {"type": "function_call_output", "output": "private"}},
                  {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                   "content": [{"type": "output_text", "text": "Port 8443."}]}}]
        log.write_text("".join(json.dumps(event) + "\n" for event in events))
        self.assertEqual(self.j("transcript", str(log))["text"], "[0] user: Which port?\n\n[1] assistant: Port 8443.")

    def test_windows_scope_and_runner_paths(self):
        got = self.py(r'''
wiki.IS_WIN = True
page = wiki.Page(wiki.PAGES / "shop.md", parsed=({"scope": ["c:\\"], "hub-for": ["c:\\"]}, []))
refused = []
for cmd in [["runner.cmd", "a&b"], ["bad%name%.cmd", "ok"], ["runner.bat", "a\nb"]]:
    try:
        wiki.native_argv(cmd)
    except wiki.Usage:
        refused.append(cmd[0])
print(json.dumps([page.scope, page.hub_for, wiki.in_scope(page, "C:/work"), refused,
                  wiki.split_command(r'"C:\Program Files\runner.exe" --ask "a b"')]))
''')
        self.assertEqual(got, [["C:/"], ["C:/"], True, ["runner.cmd", "bad%name%.cmd", "runner.bat"],
                               [r"C:\Program Files\runner.exe", "--ask", "a b"]])

    def test_runner_prompt_file_lifetime(self):
        fake = self.tmp / "read prompt.py"
        fake.write_text("import pathlib, re, sys\n"
                        "p = pathlib.Path(re.search(r'\\b[\\w-]+\\.md\\b', sys.argv[-1])[0])\n"
                        "print(len(p.read_text(encoding='utf-8')))\n")
        got = self.py('''
wiki.IS_WIN = True
work = wiki.STATE / 'work/prompt test'
work.mkdir(parents=True)
log = wiki.STATE / 'logs/prompt.log'
rc, _ = wiki.run_model(chr(0x10400) * 18000, work, log, '1m')
print(json.dumps([rc, log.read_text().strip(), [p.name for p in work.iterdir()]]))
''', WIKI_OMP=f'"{sys.executable}" "{fake}"', WIKI_SANDBOX="0")
        self.assertEqual(got, [0, "18000", []])

    def test_windows_undo_refuses_nonportable_tree_names(self):
        got = self.py(r'''
wiki.IS_WIN = True
refused = []
for path in [r"pages/..\outside.md", "D:/outside.md", "pages/name:stream", "../outside.md"]:
    try:
        with wiki.undo_parent(path):
            pass
    except OSError as exc:
        if "unsafe Windows path" in str(exc):
            refused.append(path)
print(json.dumps(refused))
''')
        self.assertEqual(got, [r"pages/..\outside.md", "D:/outside.md", "pages/name:stream", "../outside.md"])

    def test_windows_schedule_keeps_working_job_on_failure(self):
        got = self.py('''
from unittest.mock import patch
wiki.IS_WIN = True
f = wiki.schedule_files()[0]
f.parent.mkdir(parents=True, exist_ok=True)
f.write_bytes(b'previous job')
with patch.object(wiki, 'win_word', return_value=str(f)), patch('subprocess.run') as run:
    run.return_value.returncode = 1
    run.return_value.stderr = 'failure'
    for value in ['bad"path', 'valid']:
        try:
            wiki.install_schedule_windows(False, 4, 30, {'PATH': value}, wiki.STATE / 'nightly.log')
        except (wiki.Usage, RuntimeError):
            pass
    print(json.dumps([f.read_text(), [call.args[0][1] for call in run.call_args_list]]))
''')
        self.assertEqual(got, ['previous job', ['/Create']])

    def test_runner_commands(self):
        code = ("from pathlib import Path\n"
                "print(json.dumps(wiki.runner_command('PROMPT', Path('/w'), '5m', wiki.PASS_MODELS['import'][0])))")
        def argv(got: list, want: list) -> None:
            if os.name == "nt" and got and Path(got[0]).is_absolute():  # Windows starts the runner by its resolved path
                got = [Path(got[0]).stem.lower(), *got[1:]]
            self.assertEqual(got, want)
        argv(self.py(code, WIKI_RUNNER="claude", WIKI_MODEL="haiku"),
             ["claude", "-p", "PROMPT", "--dangerously-skip-permissions", "--model", "haiku"])
        argv(self.py(code, WIKI_RUNNER="codex", WIKI_MODEL=""),
             ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check",
              "-C", str(Path("/w")), "PROMPT"])
        argv(self.py(code, WIKI_RUNNER="", WIKI_RUNNER_CMD="agent --dir {cwd} --ask {prompt}"),
             ["agent", "--dir", str(Path("/w")), "--ask", "PROMPT"])
        self.assertEqual(self.py("print(json.dumps([wiki.seconds(x) for x in ('50m', '2h', '90')]))"), [3000, 7200, 90])
        # a quoted placeholder in the env file keeps its inner quotes
        cfg = self.tmp / "config-quotes"
        cfg.mkdir()
        (cfg / "env").write_text('WIKI_RUNNER_CMD=agent --ask "{prompt}"\n')
        env = {k: v for k, v in self.env.items() if k not in ("WIKI_RUNNER", "WIKI_RUNNER_CMD")}
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", f"import sys, json; sys.path.insert(0, {str(CODE)!r}); import wiki; "
                            "from pathlib import Path; print(json.dumps(wiki.runner_command('a b', Path('/w'), '5m')))"],
                           env=dict(env, WIKI_CONFIG=str(cfg)), capture_output=True, text=True)
        argv(json.loads(r.stdout), ["agent", "--ask", "a b"])
        # the state dir may not sit inside a protected path: its scratch copies would make that path writable
        got = self.py("try:\n    wiki.sandbox_prefix()\n    print(json.dumps('started'))\n"
                      "except RuntimeError as e:\n    print(json.dumps('overlaps' in str(e)))",
                      WIKI_STATE=str(Path(self.env["WIKI_HOME"]) / "state"), WIKI_SANDBOX="1")
        self.assertIs(got, True)

    def test_env_file(self):
        cfg = self.tmp / "config-env"
        cfg.mkdir()
        (cfg / "env").write_text("# comment\nWIKI_MODEL=from-file\nWIKI_RUNNER=codex\nOTHER=x\n")
        got = self.py("import os\nprint(json.dumps([wiki.MODEL, wiki.RUNNER, os.environ.get('OTHER')]))",
                      WIKI_CONFIG=str(cfg), WIKI_MODEL="")
        self.assertEqual(got, ["", "omp", None])  # the real environment wins, even when empty; other keys are ignored
        env = {k: v for k, v in self.env.items() if k not in ("WIKI_MODEL", "WIKI_RUNNER")}
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", f"import sys, json; sys.path.insert(0, {str(CODE)!r}); import wiki; "
                            "print(json.dumps([wiki.MODEL, wiki.RUNNER]))"], env=dict(env, WIKI_CONFIG=str(cfg)),
                           capture_output=True, text=True)
        self.assertEqual(json.loads(r.stdout), ["from-file", "codex"])


class PageCache(Base):
    def test_edited_and_deleted_pages_are_not_served_from_the_cache(self):
        self.wiki("init")
        pages = Path(self.env["WIKI_HOME"]) / "pages"
        page = "---\ntitle: T\nsummary: {}\nkind: topic\nscope: global\nupdated: 2026-01-01\n---\nBODY {}\n"
        (pages / "cached.md").write_text(page.format("first", "one"))
        (pages / "gone.md").write_text(page.format("going", "x"))
        self.assertIn("first", self.wiki("index").stdout)
        self.assertTrue((Path(self.env["WIKI_HOME"]) / ".git/page-cache.json").exists())
        # same byte length, so only the timestamps tell the cache the page changed
        (pages / "cached.md").write_text(page.format("later", "two"))
        (pages / "gone.md").unlink()
        index = self.wiki("index").stdout
        self.assertIn("later", index)
        self.assertNotIn("first", index)
        self.assertNotIn("gone", index)
        self.assertIn("BODY two", self.wiki("read", "cached").stdout)


class PageNotes(Base):
    """`wiki note --page` and every `wiki hook` format."""

    def note(self, title: str, body: str, *extra: str, code: str = "", **env) -> subprocess.CompletedProcess:
        """`wiki note --page beta`, optionally run in-process after `code` (to fake another host)."""
        argv = ["note", "--type", "project", "--title", title, "--page", "beta", "--body", body, *extra]
        return subprocess.run([sys.executable, "-X", "utf8", "-c", f"import sys; {code}sys.path.insert(0, {str(CODE)!r}); "
                               f"import wiki; sys.exit(wiki.main({argv!r}))"],
                              env={**self.env, **env}, capture_output=True, text=True)

    def test_page_note_lands_now_or_waits_for_the_fold(self):
        self.j("import", "--all")
        wiki_dir = Path(self.env["WIKI_HOME"])
        beta, inbox = wiki_dir / "pages/beta.md", wiki_dir / "inbox"
        # a page note lands verbatim (an indented first line keeps its indent), without a model, and is
        # committed alone: an unrelated file in the wiki stays out of the `note on` commit
        calls = self.tmp / "calls.txt"
        stray = inbox / "stray--x.md"
        stray.write_text("not part of the note\n")
        r = self.note("Deploy flag", "\n    beta deploy --prod\nuse `beta deploy --prod` only\n", WIKI_OMP=f"touch {calls}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        page = beta.read_text()
        self.assertIn("## Deploy flag (", page)
        self.assertIn("\n\n    beta deploy --prod\nuse `beta deploy --prod` only\n", page)
        self.assertIn("  - note/_agent--", page.split("\n---\n", 1)[0])
        self.assertFalse(calls.exists())
        self.assertEqual(git(wiki_dir, "status", "--porcelain").strip(), "?? inbox/stray--x.md")
        self.assertEqual(git(wiki_dir, "log", "-1", "--format=%s").strip(), "note on beta: Deploy flag")
        self.assertEqual(git(wiki_dir, "show", "--name-only", "--format=", "HEAD").split(), ["pages/beta.md"])
        stray.unlink()
        self.assertEqual(self.j("notes", "--all"), [])
        # no such page, a gated page, or --gated with --page: refused, nothing written
        gated = next(f.stem for f in (wiki_dir / "pages").glob("gated-*.md"))
        self.wiki("note", "--type", "project", "--title", "x", "--page", "no-such-page", "--body", "y", ok=(2,))
        self.wiki("note", "--type", "project", "--title", "x", "--page", gated, "--body", "y", ok=(2,))
        self.wiki("note", "--type", "project", "--title", "x", "--page", "beta", "--gated", "T", "--body", "y", ok=(2,))
        self.assertEqual(list(inbox.glob("_agent--*.md")), [])
        # while a model pass holds the lock the note waits in the inbox and names its page
        got = self.py("import subprocess, sys\n"
                      "with wiki.Lock():\n"
                      f"    r = subprocess.run([sys.executable, {str(WIKI_PY)!r}, 'note', '--type', 'project', '--title', "
                      "'Later', '--page', 'beta', '--body', 'queued fact'], capture_output=True, text=True)\n"
                      "print(json.dumps(r.returncode))")
        self.assertEqual(got, 0)
        # so does one saved on a notes-only host: two hosts never edit the same page
        r = self.note("From another host", "queued too", WIKI_NOTES_ONLY="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        page = beta.read_text()
        self.assertNotIn("queued fact", page)
        self.assertNotIn("queued too", page)
        # and so does one for a page with uncommitted edits, which stay uncommitted
        beta.write_text(beta.read_text() + "LOCAL EDIT\n")
        r = self.note("Dirty", "queued third", WIKI_OMP=f"touch {calls}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(beta.read_text().endswith("LOCAL EDIT\n"))
        self.assertNotIn("queued third", beta.read_text())
        self.assertEqual(git(wiki_dir, "status", "--porcelain", "--", "pages").strip(), "M pages/beta.md")
        self.assertEqual(git(wiki_dir, "log", "-1", "--format=%s").strip(), "note on beta: Deploy flag")
        git(wiki_dir, "checkout", "--", "pages/beta.md")
        queued = sorted(f.read_text() for f in inbox.glob("_agent--*.md"))
        self.assertEqual(len(queued), 3)
        self.assertTrue(all("\npage: beta\n" in t for t in queued), queued)
        # the fold takes them like any other note, and puts each fact on the page it names
        self.assertEqual(self.j("fold")["left"], 0)
        self.assertEqual(self.j("notes", "--all"), [])
        self.assertIn("queued fact", beta.read_text())

    def test_fold_requires_the_named_accepted_page(self):
        self.j("import", "--all")
        queued = self.note("Named page", "Only belongs on beta", "--json", WIKI_NOTES_ONLY="1")
        note = Path(json.loads(queued.stdout)["note"])
        original = note.read_bytes()
        for failure in ("wrong-page", "rejected-page"):
            with self.subTest(failure=failure):
                got = self.j("fold", FAKE_OMP_FOLD_FAILURE=failure)
                self.assertEqual(got["folded"], 0)
                self.assertEqual(note.read_bytes(), original)
                self.assertNotIn("Only belongs on beta", (note.parents[1] / "pages/beta.md").read_text())
        self.assertGreaterEqual(self.j("fold")["folded"], 1)
        self.assertFalse(note.exists())
        for f in note.parent.glob("Bad-Slug--*.md"):
            f.unlink()

    def test_hook_formats(self):
        self.j("import", "--all")

        def hook(fmt, stdin, **env):
            r = subprocess.run([sys.executable, str(WIKI_PY), "hook", fmt], input=json.dumps(stdin),
                               env={**self.env, **env}, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        got = json.loads(hook("droid", {"cwd": self.beta}))
        self.assertEqual((got["suppressOutput"], got["hookSpecificOutput"]["hookEventName"]), (True, "SessionStart"))
        self.assertIn("wiki note --type", got["hookSpecificOutput"]["additionalContext"])
        self.assertIn("[[beta]]", got["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("suppressOutput", json.loads(hook("codex", {"cwd": self.beta})))
        claude = json.loads(hook("claude", {"cwd": self.beta}))["hookSpecificOutput"]["additionalContext"]
        self.assertLess(len(claude), 10000)
        self.assertIn("[[beta]]", hook("text", {"cwd": self.beta}))
        # Antigravity names its workspace and runs the hook before every model call: one message per conversation
        log = self.tmp / "agy.jsonl"
        first = json.loads(hook("agy", {"workspacePaths": [self.beta], "transcriptPath": str(log)}))
        first = first["injectSteps"][0]["userMessage"]
        self.assertIn("[[beta]]", first)
        log.write_text(json.dumps({"type": "USER_INPUT", "content": first}, separators=(",", ":")) + "\n")
        self.assertEqual(hook("agy", {"workspacePaths": [self.beta], "transcriptPath": str(log)}).strip(), "{}")
        # a broken wiki never blocks a session
        nowhere = str(self.tmp / "nowhere")
        self.assertEqual((hook("text", {}, WIKI_HOME=nowhere), hook("claude", {}, WIKI_HOME=nowhere),
                          hook("agy", {}, WIKI_HOME=nowhere).strip()), ("", "", "{}"))


class Pending(Base):
    def setUp(self):
        # page text names the user and a machine; these settings tell `pending` who and what they are
        self.env = {**self.env, "WIKI_USER_NAMES": "Sam", "WIKI_HOSTS": "nas"}

    def page(self, slug: str, scope: str, body: str, gated: str = "", tags: str = "[]",
             summary: str = "s") -> None:
        g = f"gated: {gated}\n" if gated else ""
        (Path(self.env["WIKI_HOME"]) / "pages" / f"{slug}.md").write_text(
            f"---\ntitle: {slug}\nsummary: {summary}\nkind: topic\nscope:\n  - {scope}\ntags: {tags}\n"
            f"updated: 2026-11-20\n{g}---\n{body}")

    def test_groups_project_gating_and_mark_done(self):
        self.wiki("init")
        ls = self.dotfiles
        self.page("dotfiles-open-items", ls, "Intro prose is not an item.\n\n## Decisions he owes\n"
                  "- **Ship the site (2026-11-14):** waits for \"ship it\".\n"
                  "- **Storage:** upload or delete the old LoRAs,\n  continued on a second line.\n"
                  "## Closed (do not re-ask)\n- Command Code is cancelled.\n",
                  tags="[open-items]", summary="Infra decisions waiting on Sam")
        self.page("dotfiles-agent-todo", ls, "## Agent can do\n- **Context diet (11-10):** trim the handoff.\n"
                  "- **Next nas boot checks:** the backup log.\n"
                  "- Rotate the router password; needs Sam's call on the new one.\n"
                  "```\n- not an item inside a fence\n```\n", summary="Infra work an agent may pick up")
        self.page("alpha-hub", self.alpha, "## Decisions (2026-11-01)\n- Picked Postgres.\n"
                  "## Card open/close animation\n- Springy.\n## Open (2026-11-16)\n- Measure the cold start.\n")
        self.page("gated-zebra", ls, "## Open\n- ZEBRA SECRET ITEM waiting on Sam\n", gated="ZEBRA IS MENTIONED")
        self.wiki("note", "--title", "Sweep", "--type", "project", "--cwd", ls, "--body",
                  "- Done: deploys on reachable hosts. Still waiting for nas's boot: the archive copy.\n"
                  "- Blocked on Sam: the People folders need a pick.\n"
                  "The cleanup ran fine. Left for Sam's decision: ~/.codex 1.3 GB.\n"
                  "**How to apply:** wait for him before deleting.\n"
                  "Shipped with Sam's approval at 18:00.\n"
                  "The tool reads markers such as `needs Sam` and `next nas boot` in notes.\n")
        self.wiki("note", "--title", "Zebra", "--type", "project", "--cwd", ls, "--gated", "ZEBRA IS MENTIONED",
                  "--body", "ZEBRA NOTE needs Sam")

        res = self.j("pending", "--project", ls)
        texts = {i["text"]: i for i in res["items"]}
        self.assertEqual(texts["**Ship the site (2026-11-14):** waits for \"ship it\"."]["group"], "needs")
        storage = texts["**Storage:** upload or delete the old LoRAs, continued on a second line."]
        self.assertEqual((storage["group"], storage["date"], storage["date_from"]), ("needs", "2026-11-20", "page"))
        diet = texts["**Context diet (11-10):** trim the handoff."]
        self.assertEqual((diet["group"], diet["date"]), ("agent", "2026-11-10"))
        boot = texts["**Next nas boot checks:** the backup log."]
        self.assertEqual((boot["group"], boot["host"]), ("blocked", "nas"))
        self.assertEqual(texts["Rotate the router password; needs Sam's call on the new one."]["group"], "needs")
        note_items = {i["text"]: i["group"] for i in res["items"] if i["kind"] == "note"}
        self.assertEqual(note_items, {"Still waiting for nas's boot: the archive copy.": "blocked",
                                      "Blocked on Sam: the People folders need a pick.": "needs",
                                      "Left for Sam's decision: ~/.codex 1.3 GB.": "needs"})
        joined = json.dumps(res)
        for absent in ("Intro prose", "Command Code", "not an item", "Postgres", "Springy", "cold start",
                       "ZEBRA SECRET", "ZEBRA NOTE"):  # gated pages and notes show only their trigger
            self.assertNotIn(absent, joined)
        self.assertEqual(sorted((g["trigger"], g["items"]) for g in res["gated"]),
                         [("ZEBRA IS MENTIONED", 1), ("ZEBRA IS MENTIONED", 1)])
        human = self.wiki("pending", "--project", ls).stdout
        self.assertIn("Needs you (5)", human)
        self.assertIn("Blocked on host (2)", human)
        self.assertIn("[nas] Next nas boot checks", human)
        self.assertNotIn("ZEBRA SECRET", human)
        self.assertNotIn("ZEBRA NOTE", human)
        everything = self.j("pending")
        self.assertEqual(everything["counts"]["unsorted"], 1)  # alpha's open section, out of dotfiles's scope
        # installed as `pending`: a symlink named so is `wiki pending`
        link = self.tmp / "pending"
        link.symlink_to(WIKI_PY)
        r = subprocess.run([sys.executable, str(link), "--project", ls, "--json"], env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(json.loads(r.stdout)["counts"], res["counts"], r.stderr)

        self.wiki("pending", "--mark-done", diet["id"], ok=(2,))  # no evidence, no mark
        self.wiki("pending", "--mark-done", "beef", "--why", "x", ok=(2,))
        self.wiki("pending", "--why", "x", ok=(2,))
        pages_before = sorted((p.name, p.read_text()) for p in (Path(self.env["WIKI_HOME"]) / "pages").glob("*.md"))
        m = self.j("pending", "--mark-done", diet["id"][:6], "--why", "handoff is 4 KB now")
        self.assertFalse(m["already"])
        note = Path(m["note"]).read_text()
        self.assertIn(f"pending-done: {diet['id']}", note)
        self.assertIn("Done: Context diet (11-10)", note)
        self.assertIn("wiki://dotfiles-agent-todo", note)
        self.assertIn(f"cwd: {ls}", note)
        self.assertEqual(self.j("pending", "--mark-done", diet["id"], "--why", "again")["already"], True)
        after = self.j("pending", "--project", ls)
        self.assertNotIn(diet["id"], [i["id"] for i in after["items"]])
        self.assertEqual(after["done"], [{"id": diet["id"], "note": Path(m["note"]).name,
                                          "source": "dotfiles-agent-todo"}])
        self.assertEqual(len(after["items"]), len(res["items"]) - 1)  # the done note quotes the item, adds none
        self.assertEqual(pages_before,
                         sorted((p.name, p.read_text()) for p in (Path(self.env["WIKI_HOME"]) / "pages").glob("*.md")))


class UndoScope(Base):
    def test_undo_keeps_unrelated_and_conflicting_paths(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])

        def write(slug, summary):
            p = root / "pages" / f"{slug}.md"
            p.write_text(f"---\ntitle: {slug}\nsummary: {summary}\nkind: topic\nscope: global\n"
                         "tags: []\nsources: []\nupdated: 2026-11-20\n---\n\nBody.\n")
            return p

        revert = write("revert", "Original")
        conflict = write("conflict", "Original")
        other = write("other", "Unchanged committed summary")
        tracked = write("staged", "Unchanged committed summary")
        self.py("print(json.dumps(wiki.commit('base for undo')))")
        base = revert.read_bytes()
        write("revert", "Changed by operation")
        write("conflict", "Changed by operation")
        sha = self.py("print(json.dumps(wiki.commit('operation to undo')))")
        after = conflict.read_bytes()
        write("conflict", "Independently staged")
        write("staged", "Unrelated staged version")
        git(root, "add", "--", "pages/conflict.md", "pages/staged.md")
        conflict.write_bytes(after)
        token = "sk-" + "a1B2" * 8
        write("other", f"Local dirty summary {token}")
        untracked = write("untracked", "Untracked summary")
        snapshot = [p.read_bytes() for p in (conflict, other, tracked, untracked)]
        staged = git(root, "diff", "--cached")
        preview = self.j("undo", sha, "--dry-run", ok=(3,))
        self.assertEqual([f["path"] for f in preview["files"]], ["pages/revert.md"])
        self.assertEqual(preview["conflicts"], [{"path": "pages/conflict.md", "reason": "has staged changes"}])
        got = self.j("undo", sha, ok=(3,))
        self.assertEqual(got["files"], preview["files"])
        self.assertEqual(git(root, "show", "--format=", "--name-only", got["result"]["commit"]).split(),
                         ["index.md", "log.md", "pages/revert.md"])
        self.assertEqual(revert.read_bytes(), base)
        self.assertEqual([p.read_bytes() for p in (conflict, other, tracked, untracked)], snapshot)
        self.assertEqual(git(root, "diff", "--cached"), staged)
        index = (root / "index.md").read_text()
        for content in ("Local dirty summary", "Untracked summary", "Unrelated staged version", "Independently staged"):
            self.assertNotIn(content, index)

        write("revert", "Changed by operation")
        text = self.py("import contextlib, io\n"
                       "class ChangeOnLock(wiki.Lock):\n"
                       "    def __enter__(self):\n"
                       "        super().__enter__()\n"
                       "        p = wiki.PAGES / 'revert.md'\n"
                       "        p.write_text(p.read_text() + 'changed after lock\\n')\n"
                       "wiki.Lock = ChangeOnLock\n"
                       "with contextlib.redirect_stdout(io.StringIO()) as stdout:\n"
                       f"    assert wiki.main(['undo', {sha!r}]) == 3\n"
                       "print(json.dumps(stdout.getvalue()))")
        self.assertIn("CONFLICT pages/revert.md", text)
        self.assertNotIn("  revert   pages/revert.md", text)
        self.assertTrue(revert.read_bytes().endswith(b"changed after lock\n"))


class UndoSafety(Base):
    def test_undo_never_follows_symlinks_and_replaces_the_file(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        rels = ("pages/linked.md", "nested/redirected.md", "pages/atomic.md", "pages/historical.md")
        linked, nested, atomic, historical = (root / rel for rel in rels)
        nested.parent.mkdir()
        for path in (linked, nested, atomic, historical):
            path.write_text("original\n")
        git(root, "add", "--", *rels)
        git(root, "commit", "-qm", "before operation")
        for path in (linked, nested, atomic):
            path.write_text("updated\n")
        historical.unlink()
        historical.symlink_to(linked)
        git(root, "add", "--", *rels)
        git(root, "commit", "-qm", "undo operation fixture")
        ref = git(root, "rev-parse", "HEAD").strip()
        outside = self.tmp / "outside"
        outside.mkdir()
        detached = outside / "linked.md"
        detached.write_text("updated\n")
        linked.unlink()
        linked.symlink_to(detached)
        nested.rename(outside / nested.name)
        nested.parent.rmdir()
        nested.parent.symlink_to(outside, target_is_directory=True)
        inode = atomic.stat().st_ino
        preview = self.j("undo", ref, "--dry-run", ok=(3,))
        self.assertEqual({c["path"] for c in preview["conflicts"]}, set(rels) - {"pages/atomic.md"})
        self.assertEqual(self.j("undo", ref, ok=(3,))["conflicts"], preview["conflicts"])
        self.assertEqual([p.read_text() for p in (detached, outside / nested.name)], ["updated\n"] * 2)
        self.assertTrue(linked.is_symlink() and nested.parent.is_symlink() and historical.is_symlink())
        self.assertEqual(atomic.read_text(), "original\n")
        self.assertNotEqual(atomic.stat().st_ino, inode)


class ReaderFixture(Base):
    def reader_results(self, *args):
        yield self.j(*args)
        if rust := os.environ.get("WIKI_RS"):
            r = subprocess.run([rust, *args, "--json"], env={**self.env, "WIKI_PY": str(WIKI_PY)},
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            yield json.loads(r.stdout)

    def page(self, slug, scope, body, kind="project", tags="[]"):
        (Path(self.env["WIKI_HOME"]) / "pages" / f"{slug}.md").write_text(
            f"---\ntitle: {slug}\nsummary: About {slug}\nkind: {kind}\nscope: {scope}\n"
            f"tags: {tags}\nupdated: 2026-11-20\n---\n\n{body}\n")

class ImportedHubs(ReaderFixture):
    def test_imported_hub_survives_later_basename_collision(self):
        self.wiki("init")
        self.j("import", "--project", self.alpha)
        root = Path(self.env["WIKI_HOME"])
        self.assertIn(f"hub-for:\n  - {self.alpha}\n", git(root, "show", "HEAD:pages/alpha.md"))
        self.page("projects-alpha", self.alpha, "A topic that resembles the heuristic hub.")
        new = P(Path(self.beta) / "alpha")
        self.memory(new, "new-work.md", "---\nname: New\ndescription: Other alpha\n---\nNew work.\n")
        self.j("import", "--project", new)
        self.assertIn(f"hub-for:\n  - {new}\n", git(root, "show", "HEAD:pages/beta-alpha.md"))
        self.memory(self.alpha, "late-fact.md", "---\nname: Late\ndescription: Alpha fact\n---\nNew guidance.\n")
        self.j("import", "--refresh-all")
        for cwd, expected in ((self.alpha, "alpha"), (new, "beta-alpha")):
            for data in self.reader_results("context", "--cwd", cwd):
                self.assertEqual(data["hubs"][0], expected)
                self.assertEqual(data["pagesIncluded"][0], expected)


class SearchRanking(ReaderFixture):
    def test_search_finds_overlapping_exact_occurrences(self):
        self.wiki("init")
        self.page("overlap", "global", "First: xa.a.\nThen: xa.a.a\nNow: xé.é.é", kind="topic")
        for query, snippet in (("a.a", "Then: xa.a.a"), ("é.é", "Now: xé.é.é")):
            for data in self.reader_results("search", query):
                hit = data["hits"][0]
                self.assertEqual((hit["exactMatched"], hit["snippet"]), (1, snippet))

    def test_search_prefers_literal_matches_and_the_strongest_snippet(self):
        self.wiki("init")
        self.page("tls", "global", "First: specialist ntls.\nRotate the TLS key.\n", kind="topic")
        self.page("acme", "global", "cats ntls " * 20, kind="topic")
        self.page("deployment", self.alpha, "Old paths: /opt/wiki-old.\nUse `deploy --force` with `/opt/wiki`.\n",
                  kind="topic")
        self.page("a-secret", "global", "Use `deploy --force` with `/opt/wiki`.", kind="topic", tags="[gated]")
        gated = Path(self.env["WIKI_HOME"]) / "pages/a-secret.md"
        gated.write_text(gated.read_text().replace("tags: [gated]", "gated: quoted trigger\ntags: [gated]"))

        for got in self.reader_results("search", "tls", "tls", "ca", "--read"):
            top, distractor = got["hits"]
            self.assertEqual((top["slug"], top["matched"], top["exactMatched"]), ("tls", 1, 1))
            self.assertEqual(top["snippet"], "Rotate the TLS key.")
            self.assertEqual((distractor["matched"], distractor["exactMatched"]), (2, 0))
            self.assertEqual(got["pages"][0]["slug"], "tls")
        for got in self.reader_results("search", "deployment", "--cwd", self.alpha):
            self.assertEqual(got["hits"][0]["slug"], "deployment")
        for got in self.reader_results("search", "ploym", "--cwd", self.alpha):
            self.assertEqual(got["hits"][0]["slug"], "deployment")
            self.assertEqual(got["hits"][0]["exactMatched"], 0)
        for query in ("deploy --force", "/opt/wiki"):
            for got in self.reader_results("search", query, "--gated", "--read", "--cwd", self.alpha):
                by_slug = {hit["slug"]: hit for hit in got["hits"]}
                self.assertEqual(by_slug["deployment"]["snippet"], "Use `deploy --force` with `/opt/wiki`.")
                self.assertEqual(by_slug["a-secret"]["snippet"], "DO NOT READ UNLESS quoted trigger")
                self.assertEqual([p["slug"] for p in got["pages"]], ["deployment"])
            for got in self.reader_results("search", query, "--gated", "--read", "--cwd", self.beta):
                self.assertEqual([p["slug"] for p in got["hits"]], ["a-secret"])
                self.assertEqual(got["pages"], [])


class ContextRanking(ReaderFixture):
    def test_context_prefers_canonical_hubs_and_collisions(self):
        self.wiki("init")
        child = f"{self.alpha}/child"
        other = f"{self.beta}/alpha"
        self.page("alpha", self.alpha, "Canonical alpha guidance.")
        self.page("aaa-topic", self.alpha, "This topical page is not the hub.")
        self.page("child", child, "Nested project guidance.")
        for got in self.reader_results("context", "--cwd", self.alpha):
            self.assertEqual(got["hubs"], ["alpha", "aaa-topic", "child"])
            self.assertIn("Canonical alpha guidance.", got["text"])
            self.assertNotIn("This topical page is not the hub.", got["text"])
        self.page("projects-alpha", self.alpha, "Collision-resolved alpha guidance.")
        self.page("beta-alpha", other, "Another alpha project's guidance.")
        self.page("aaa-second-topic", other, "Not the other hub.")
        for root, want in ((self.alpha, "projects-alpha"), (child, "child"), (f"{child}/inner", "child"),
                           (other, "beta-alpha")):
            for got in self.reader_results("index", "--cwd", root):
                self.assertEqual(got["hubs"][0], want)
                self.assertTrue(got["sections"][0]["lines"][0].startswith(f"- [[{want}]]"))
        manifest = self.py(f"wiki.recent_sessions = lambda *a: [{{'cwd': {self.alpha!r}, 'mtime': 0,"
                           " 'agent': 'fixture', 'kb': 2, 'title': 'Session', 'path': 'session.jsonl'}]\n"
                           "print(json.dumps(wiki.dream_manifest(0)[0]))")
        self.assertIn("hub: `projects-alpha`", manifest)
        self.assertIn({"scope": self.alpha, "canonical": "projects-alpha", "pages": ["aaa-topic", "alpha", "projects-alpha"]},
                      self.j("lint", ok=(3,))["projectHubs"])

    def test_context_reserves_link_and_project_head_before_globals(self):
        self.wiki("init")
        self.page("dotfiles", self.dotfiles, "Important project guidance.\n\n" + "Long context paragraph.\n" * 200)
        self.page("large-core", "global", "Core " * 1080, kind="feedback", tags="[core]")
        for n in range(60):
            self.page(f"topic-{n}", self.dotfiles, "An index entry.", kind="topic")
        for n in range(4):
            self.wiki("note", "--title", f"Recent {n}", "--type", "project", "--cwd", self.dotfiles,
                      "--body", f"Pending fact {n}. " + "word " * 160)
        for got in self.reader_results("context", "--cwd", self.dotfiles, "--budget-chars", "6400"):
            self.assertIn("Project hub: [[dotfiles]]", got["text"])
            self.assertIn("Important project guidance.", got["text"])
            self.assertIn("Pending fact", got["text"])
            self.assertEqual(got["pagesIncluded"][0], "dotfiles")
            self.assertEqual(got["truncated"], ["dotfiles"])
            self.assertTrue(got["notesIncluded"])
            self.assertEqual(got["chars"], len(got["text"]))
            self.assertLessEqual(got["chars"], 6400)
        for got in self.reader_results("context", "--cwd", self.dotfiles, "--budget-chars", "40"):
            self.assertIn("Project hub: [[dotfiles]]", got["text"])
            self.assertEqual((got["pagesIncluded"], got["truncated"], got["headerCut"]), ([], [], True))
        for got in self.reader_results("context", "--cwd", self.dotfiles, "--budget-chars", "1"):
            self.assertEqual((got["pagesIncluded"], got["chars"]), ([], 1))
        for got in self.reader_results("context", "--cwd", str(self.home / "standalone"), "--budget-chars", "6400"):
            self.assertNotIn("Project hub:", got["text"])
            self.assertEqual(got["hubs"], [])


class WriterHost(Base):
    def test_read_only_commands_remain_available_off_host(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        page = root / "pages/ready.md"
        page.write_text("---\ntitle: Ready\nsummary: Ready to test\nkind: topic\nscope: global\n"
                        "updated: 2026-11-20\n---\n\nBody.\n")
        ref = self.py("print(json.dumps(wiki.commit('add ready page')))")
        before = page.read_bytes()

        def run(notes_only, *args):
            r = subprocess.run([sys.executable, str(WIKI_PY), *args], env={**self.env, "WIKI_NOTES_ONLY": notes_only},
                               capture_output=True, text=True)
            return r.returncode, r.stdout

        for args in (("undo", ref), ("lint", "--fix")):
            code, output = run("1", *args)
            self.assertEqual(code, 2, output)
            self.assertIn("WIKI_NOTES_ONLY=1", output)
        self.assertIn("delete   pages/ready.md", run("1", "undo", ref, "--dry-run")[1])
        self.assertIn(run("1", "lint")[0], (0, 3))
        self.assertEqual(git(root, "rev-parse", "HEAD").strip(), ref)
        self.assertEqual(page.read_bytes(), before)
        self.assertEqual(run("", "undo", ref)[0], 0)
        self.assertFalse(page.exists())
        self.assertIn(run("0", "lint", "--fix")[0], (0, 3))


class DreamPromotion(Base):
    def test_only_valid_dream_promotes_pages(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        user, topic = root / "pages/user-profile.md", root / "pages/dream-note.md"
        user.write_text("---\ntitle: User\nsummary: About user\nkind: user\nscope: global\n"
                        "tags: []\nsources: []\nupdated: 2026-11-20\n---\n\nProtected.\n")
        topic.write_text("---\ntitle: Topic\nsummary: About a topic\nkind: topic\nscope: global\n"
                         "tags: []\nsources: []\nupdated: 2026-11-20\n---\n\nOld fact. [[preexisting-dangling]]\n")
        head = self.py("print(json.dumps(wiki.commit('dream fixture')))")
        original = {p.name: p.read_bytes() for p in (user, topic)}
        work = []
        for mode, error in (("nonzero", "exit 1"), ("protected", "cannot delete protected page user-profile"),
                            ("missing", "missing or empty Markdown report"), ("malformed", "invalid JSON report"),
                            ("structural", "dangling link [[new-dangling-link]] in dream-note")):
            with self.subTest(mode=mode):
                failed = self.j("dream", ok=(1,), FAKE_OMP_DREAM_FAILURE=mode)
                self.assertIn(error, failed["errors"])
                self.assertFalse(failed["ok"])
                self.assertIsNone(failed["commit"])
                self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
                self.assertEqual({p.name: p.read_bytes() for p in (user, topic)}, original)
                work.append(Path(failed["work"]))
        self.assertEqual(len(set(work)), len(work))
        self.assertTrue(all(p.is_dir() for p in work))

        success = self.j("dream")
        self.assertTrue(success["ok"])
        self.assertEqual(success["changes"], {"updated": ["dream-note"]})
        self.assertIn(b"Updated in the dream", topic.read_bytes())
        self.j("undo", success["commit"])
        self.assertEqual(topic.read_bytes(), original[topic.name])

    def test_dream_does_not_delete_unversioned_pages(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        page = root / "pages/local-only.md"
        page.write_text("---\ntitle: Local\nsummary: Not shared\nkind: topic\nscope: global\n"
                        "updated: 2026-11-20\n---\n\nPrivate.\n")
        head = git(root, "rev-parse", "HEAD")
        original = page.read_bytes()
        for ignored in (False, True):
            if ignored:
                (root / ".git/info/exclude").write_text("/pages/local-only.md\n")
            failed = self.j("dream", ok=(1,), FAKE_OMP_DREAM_FAILURE="unversioned")
            self.assertIn("cannot delete unversioned page local-only", failed["errors"])
            self.assertEqual(page.read_bytes(), original)
            self.assertEqual(git(root, "rev-parse", "HEAD"), head)
        page.unlink()

    def test_dream_reports_every_source_preserving_deletion(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        duplicate = root / "pages/duplicate.md"
        target = root / "pages/dream-note.md"
        registry = root / "page-redirects.json"
        before_redirects = registry.read_bytes() if registry.exists() else None
        for page in (duplicate, target):
            page.write_text(f"---\ntitle: {page.stem}\nsummary: A topic\nkind: topic\nscope: global\n"
                            "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nA durable fact.\n")
        head = self.py("print(json.dumps(wiki.commit('duplicate dream fixture')))")
        original = target.read_bytes()
        failure = self.j("dream", ok=(1,), FAKE_OMP_DREAM_FAILURE="unreported-delete")
        self.assertIn("deletion of duplicate needs an accepted merge destination", failure["errors"])
        self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
        self.assertEqual(target.read_bytes(), original)
        self.assertTrue(duplicate.exists())
        accepted = self.j("dream", FAKE_OMP_DREAM_FAILURE="reported-delete")
        self.assertEqual(accepted["changes"]["deleted"], ["duplicate"])
        self.assertEqual(json.loads(git(root, "show", "HEAD:page-redirects.json")), {"duplicate": "dream-note"})
        self.j("undo", accepted["operation"])
        self.assertTrue(duplicate.exists())
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(registry.read_bytes() if registry.exists() else None, before_redirects)

    def test_dream_merge_cannot_strand_a_note_queued_during_the_run(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        old, target = (root / "pages" / f"{slug}.md" for slug in ("duplicate", "dream-note"))
        for p in (old, target):
            p.write_text(f"---\ntitle: {p.stem}\nsummary: Stable topic\nkind: topic\nscope: global\n"
                         "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nOriginal.\n")
        self.py("print(json.dumps(wiki.commit('duplicate note fixture')))")
        data = self.py("import contextlib, io\n"
                       "real = wiki.run_model\nqueued = None\n"
                       "def save_after_model(*a, **kw):\n"
                       "    global queued\n"
                       "    result = real(*a, **kw)\n"
                       "    with contextlib.redirect_stdout(io.StringIO()) as out:\n"
                       "        assert wiki.main(['note', '--title', 'Late note', '--type', 'project', '--page', 'duplicate',"
                       " '--body', 'Keep this fact', '--json']) == 0\n"
                       "    queued = json.loads(out.getvalue())['note']\n"
                       "    return result\n"
                       "wiki.run_model = save_after_model\n"
                       "with contextlib.redirect_stdout(io.StringIO()) as out:\n"
                       "    assert wiki.main(['dream', '--json']) == 0\n"
                       "print(json.dumps({'dream': json.loads(out.getvalue()), 'note': queued}))",
                       FAKE_OMP_DREAM_FAILURE="reported-delete")
        self.assertEqual(data["dream"]["changes"]["deleted"], ["duplicate"])
        self.assertFalse(old.exists())
        note = Path(data["note"])
        self.assertIn("page: duplicate", note.read_text())
        self.assertEqual(self.j("fold")["consumed"], [note.name])
        self.assertIn("Keep this fact", target.read_text())
        self.assertIn(f"note/{note.name}", target.read_text())

    def test_stable_dream_ref_resolves_after_rebase(self):
        self.wiki("init")
        local = Path(self.env["WIKI_HOME"])
        (local / "pages/user-profile.md").write_text("---\ntitle: User\nsummary: About user\nkind: user\n"
                                                   "scope: global\nupdated: 2026-11-20\n---\n\nProtected.\n")
        self.py("print(json.dumps(wiki.commit('dream fixture')))")
        remote, peer, receiver = (self.tmp / name for name in ("dream.git", "dream-peer", "dream-receiver"))
        git(local, "init", "-q", "--bare", "-b", "main", str(remote))
        git(local, "remote", "add", "origin", remote.as_uri())
        git(local, "push", "-qu", "origin", "HEAD:main")
        git(local, "clone", "-q", remote.as_uri(), str(peer))
        before = self.j("dream")
        latest = self.j("dream")
        self.assertEqual(before["date"], latest["date"])
        self.assertNotEqual(before["operation"], latest["operation"])
        (peer / "inbox/peer.md").write_text("Peer note.\n")
        git(peer, "add", "--", "inbox/peer.md")
        git(peer, "commit", "-qm", "peer note")
        git(peer, "push", "-q", "origin", "HEAD:main")
        self.j("sync")
        git(local, "clone", "-q", remote.as_uri(), str(receiver))
        env = {"WIKI_HOME": str(receiver), "WIKI_STATE": str(self.tmp / "receiver-state")}
        op = latest["operation"]
        rebased = git(receiver, "rev-parse", "HEAD").strip()
        self.assertNotEqual(latest["commit"], rebased)
        self.j("diff", latest["commit"], ok=(2,), **env)
        self.assertEqual(self.j("diff", op, **env)["ref"], rebased)
        self.assertEqual(self.j("diff", before["operation"], **env)["ref"], git(receiver, "rev-parse", "HEAD^").strip())
        undo = self.j("undo", op, "--dry-run", **env)
        self.assertEqual(undo["undo"], rebased)
        self.assertEqual([f["path"] for f in undo["files"]], ["pages/dream-note.md"])
        git(receiver, "commit", "-q", "--allow-empty", "-m", "duplicate", "-m", f"Wiki-Operation: {op}")
        self.assertIn("ambiguous wiki operation", self.j("diff", op, ok=(2,), **env)["error"])


class RedirectedPageNotes(Base):
    def test_unsynced_peer_page_note_follows_the_committed_redirect(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        for slug in ("duplicate", "dream-note"):
            (root / "pages" / f"{slug}.md").write_text(
                f"---\ntitle: {slug}\nsummary: A topic\nkind: topic\nscope: global\n"
                "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nDurable fact.\n")
        self.py("print(json.dumps(wiki.commit('peer redirect fixture')))")
        remote, peer = self.tmp / "peer.git", self.tmp / "peer"
        git(root, "init", "-q", "--bare", "-b", "main", str(remote))
        git(root, "remote", "add", "origin", str(remote))
        git(root, "push", "-qu", "origin", "HEAD:main")
        git(root, "clone", "-q", str(remote), str(peer))
        env = {"WIKI_HOME": str(peer), "WIKI_STATE": str(self.tmp / "peer-state")}
        note = Path(self.py("import contextlib, io\nwiki.writer_host = lambda: False\n"
                            "with contextlib.redirect_stdout(io.StringIO()) as out:\n"
                            "    assert wiki.main(['note', '--title', 'Peer note', '--type', 'project', '--page', 'duplicate',"
                            " '--body', 'Keep the peer fact', '--json']) == 0\n"
                            "print(json.dumps(json.loads(out.getvalue())['note']))", **env))
        original = note.read_bytes()
        self.j("sync", **env)
        local_note = root / "inbox" / note.name
        self.assertFalse(local_note.exists())
        dream = self.j("dream", FAKE_OMP_DREAM_FAILURE="reported-delete")
        self.assertEqual(dream["changes"]["deleted"], ["duplicate"])
        self.j("sync")
        self.assertEqual(json.loads(git(remote, "show", "HEAD:page-redirects.json")), {"duplicate": "dream-note"})
        self.assertEqual(local_note.read_bytes(), original)
        folded = self.j("fold")
        self.assertEqual(folded["consumed"], [note.name])
        page = git(root, "show", "HEAD:pages/dream-note.md")
        self.assertIn("Keep the peer fact", page)
        self.assertIn(f"note/{note.name}", page)
        self.j("undo", folded["runs"][0]["commit"])
        self.assertEqual(local_note.read_bytes(), original)
        self.j("undo", dream["operation"])
        self.assertFalse((root / "page-redirects.json").exists())
        self.assertTrue((root / "pages/duplicate.md").exists())


class RedirectUndo(Base):
    def test_undo_only_reverses_redirects_for_restored_sources(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        first, blocked, survivor = (root / "pages" / f"{s}.md" for s in ("first", "blocked", "survivor"))
        for p in (first, blocked, survivor):
            p.write_text(f"---\ntitle: {p.stem}\nsummary: A topic\nkind: topic\nscope: global\n"
                         "updated: 2026-11-20\n---\n\nOriginal fact.\n")
        self.py("print(json.dumps(wiki.commit('version source pages')))")
        first.unlink()
        blocked_original = blocked.read_bytes()
        blocked.unlink()
        registry = root / "page-redirects.json"
        registry.write_text(json.dumps({"first": "survivor", "blocked": "survivor"}) + "\n")
        merge = self.py("print(json.dumps(wiki.commit('merge sources fixture')))")
        registry.write_text(json.dumps({"first": "survivor", "blocked": "survivor", "later": "survivor"}) + "\n")
        self.py("print(json.dumps(wiki.commit('unrelated later redirect')))")

        staged = blocked_original + b"Independent staged edit.\n"
        blocked.write_bytes(staged)
        git(root, "add", "--", "pages/blocked.md")
        blocked.unlink()
        preview = self.j("undo", merge, "--dry-run", ok=(3,))
        preview_registry = next(f for f in preview["files"] if f["path"] == registry.name)
        self.assertEqual(preview_registry["redirects"], ["first"])
        result = self.j("undo", merge, ok=(3,))
        self.assertEqual(result["files"], preview["files"])
        self.assertIn({"path": "pages/blocked.md", "reason": "merge blocked skipped; conflicts: pages/blocked.md"}, result["conflicts"])
        self.assertTrue(first.exists())
        self.assertFalse(blocked.exists())
        self.assertEqual(git(root, "show", ":pages/blocked.md").encode(), staged)
        self.assertEqual(json.loads(git(root, "show", "HEAD:page-redirects.json")),
                         {"blocked": "survivor", "later": "survivor"})

        git(root, "update-index", "--force-remove", "--", "pages/blocked.md")
        retry = self.j("undo", merge, ok=(3,))  # first was already restored
        self.assertIsNotNone(retry["result"])
        self.assertEqual(blocked.read_bytes(), blocked_original)
        self.assertEqual(json.loads(git(root, "show", "HEAD:page-redirects.json")), {"later": "survivor"})


class RedoRedirects(Base):
    def test_redo_preserves_source_if_its_redirect_cannot_be_restored(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        source, survivor = (root / "pages" / f"{slug}.md" for slug in ("duplicate", "dream-note"))
        for p in (source, survivor):
            p.write_text(f"---\ntitle: {p.stem}\nsummary: A topic\nkind: topic\nscope: global\n"
                         "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nOriginal fact.\n")
        self.py("print(json.dumps(wiki.commit('redo baseline')))")
        original = source.read_bytes()
        dream = self.j("dream", FAKE_OMP_DREAM_FAILURE="reported-delete")
        undo = self.j("undo", dream["operation"])["result"]["commit"]
        survivor_before_redo = survivor.read_bytes()
        registry = root / "page-redirects.json"
        staged = '{"unrelated": "dream-note"}\n'
        registry.write_text(staged)
        git(root, "add", "--", registry.name)
        preview = self.j("undo", undo, "--dry-run", ok=(3,))
        result = self.j("undo", undo, ok=(3,))
        self.assertEqual(result["files"], preview["files"])
        self.assertEqual(result["files"], [])
        self.assertIsNone(result["result"])
        self.assertIn({"path": "pages/duplicate.md", "reason": "merge duplicate skipped; conflicts: page-redirects.json"},
                      result["conflicts"])
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(git(root, "show", f":{registry.name}"), staged)
        self.assertEqual(git(root, "ls-tree", "HEAD", "--", registry.name), "")

        git(root, "update-index", "--force-remove", "--", registry.name)
        registry.unlink()
        failed = self.py("import contextlib, io\n"
                         "restore = wiki.restore_undo_file\n"
                         "def fail_registry(entry):\n"
                         "    return 'fixture registry failure' if entry['path'] == wiki.PAGE_REDIRECTS else restore(entry)\n"
                         "wiki.restore_undo_file = fail_registry\n"
                         "with contextlib.redirect_stdout(io.StringIO()) as out:\n"
                         f"    assert wiki.main(['undo', {undo!r}, '--json']) == 3\n"
                         "print(json.dumps(json.loads(out.getvalue())))")
        self.assertIsNone(failed["result"])
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(survivor.read_bytes(), survivor_before_redo)
        self.assertFalse(registry.exists())

        result = self.j("undo", undo)
        self.assertIsNotNone(result["result"])
        self.assertFalse(source.exists())
        self.assertEqual(json.loads(git(root, "show", f"HEAD:{registry.name}")), {"duplicate": "dream-note"})


class MergeUnitUndo(Base):
    def test_conflicting_member_keeps_the_unique_fact_in_both_directions(self):
        fact = "Only the source recorded the fallback approval code.\n"
        for direction in ("undo", "redo"):
            with self.subTest(direction=direction):
                root = self.tmp / direction
                env = {"WIKI_HOME": str(root), "WIKI_STATE": str(self.tmp / f"{direction}-state")}
                self.wiki("init", **env)
                source, target, other = (root / "pages" / f"{s}.md" for s in ("source", "survivor", "other"))
                for p, body in ((source, fact), (target, "Baseline.\n"), (other, "Unrelated baseline.\n")):
                    p.write_text(f"---\ntitle: {p.stem}\nsummary: A topic\nkind: topic\nscope: global\n"
                                 f"updated: 2026-11-20\n---\n\n{body}")
                original, baseline, unrelated = (p.read_bytes() for p in (source, target, other))
                self.py("print(json.dumps(wiki.commit('merge unit baseline')))", **env)
                source.unlink()
                merged = baseline + fact.encode()
                target.write_bytes(merged)
                unrelated_edit = unrelated + b"Unrelated change.\n"
                other.write_bytes(unrelated_edit)
                registry = root / "page-redirects.json"
                registry.write_text('{"source": "survivor"}\n')
                merge = self.py("print(json.dumps(wiki.commit('merge unit fixture')))", **env)
                if direction == "undo":
                    ref = merge
                    source.write_bytes(original + b"Independent staged change.\n")
                    git(root, "add", "--", "pages/source.md")
                    source.unlink()
                else:
                    ref = self.j("undo", merge, **env)["result"]["commit"]
                    target.write_bytes(baseline + b"Independent staged change.\n")
                    git(root, "add", "--", "pages/survivor.md")
                    target.write_bytes(baseline)
                staged = git(root, "diff", "--cached")
                preview = self.j("undo", ref, "--dry-run", ok=(3,), **env)
                result = self.j("undo", ref, ok=(3,), **env)
                self.assertEqual([f["path"] for f in result["files"]], ["pages/other.md"])
                self.assertEqual(result["conflicts"], preview["conflicts"])
                self.assertEqual(git(root, "diff", "--cached"), staged)
                if direction == "undo":
                    self.assertFalse(source.exists())
                    self.assertEqual(target.read_bytes(), merged)
                    self.assertEqual(json.loads(git(root, "show", "HEAD:page-redirects.json")), {"source": "survivor"})
                    self.assertEqual(other.read_bytes(), unrelated)
                else:
                    self.assertEqual(source.read_bytes(), original)
                    self.assertEqual(target.read_bytes(), baseline)
                    self.assertFalse(registry.exists())
                    self.assertEqual(other.read_bytes(), unrelated_edit)


class UndoMergeSurvivor(Base):
    def test_partial_undo_keeps_a_new_survivor_while_the_source_is_blocked(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        source = root / "pages/old-topic.md"
        source.write_text("---\ntitle: Old\nsummary: A topic\nkind: topic\nscope: global\n"
                          "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nOriginal fact.\n")
        self.j("note", "--title", "Pending", "--type", "user", "--body", "Keep me")
        self.py("print(json.dumps(wiki.commit('source fixture')))")
        merge = self.j("fold", FAKE_OMP_FOLD_FAILURE="merge-ok")["runs"][0]["commit"]
        source.write_text("Independently staged.\n")
        git(root, "add", "--", "pages/old-topic.md")
        source.unlink()
        preview = self.j("undo", merge, "--dry-run", ok=(3,))
        result = self.j("undo", merge, ok=(3,))
        self.assertEqual(result["conflicts"], preview["conflicts"])
        self.assertEqual(result["files"], [])
        self.assertIsNone(result["result"])
        self.assertTrue((root / "pages/survivor.md").exists())
        self.assertEqual(json.loads(git(root, "show", "HEAD:page-redirects.json")), {"old-topic": "survivor"})



class RedirectPromotion(Base):
    def test_fold_and_dream_leave_pages_alone_when_registry_is_staged(self):
        for mode in ("fold", "dream"):
            with self.subTest(mode=mode):
                root = self.tmp / mode
                env = {"WIKI_HOME": str(root), "WIKI_STATE": str(self.tmp / f"{mode}-state")}
                self.wiki("init", **env)
                source, survivor = (root / "pages" / f"{slug}.md" for slug in
                                    (("old-topic", "survivor") if mode == "fold" else ("duplicate", "dream-note")))
                for p in (source, survivor):
                    p.write_text(f"---\ntitle: {p.stem}\nsummary: A topic\nkind: topic\nscope: global\n"
                                 "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nOriginal fact.\n")
                if mode == "fold":
                    self.j("note", "--title", "Pending", "--type", "user", "--body", "Keep me", **env)
                head = self.py("print(json.dumps(wiki.commit('merge fixture')))", **env)
                original = [p.read_bytes() for p in (source, survivor)]
                path = "page-redirects.json"
                staged = '{"independent": "survivor"}\n'
                (root / path).write_text(staged)
                git(root, "add", "--", path)
                if mode == "fold":
                    got = self.j("fold", ok=(1,), FAKE_OMP_FOLD_FAILURE="merge-ok", **env)
                    error = got["runs"][0]["error"]
                    self.assertEqual(got["consumed"], [])
                else:
                    got = self.j("dream", ok=(1,), FAKE_OMP_DREAM_FAILURE="reported-delete", **env)
                    error = got["errors"][0]
                self.assertIn(f"cannot update {path}", error)
                self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
                self.assertEqual(git(root, "show", f":{path}"), staged)
                self.assertEqual([p.read_bytes() for p in (source, survivor)], original)


class RedoProof(Base):
    def test_redo_rechecks_an_unchanged_proof_page(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        fact = "Blue fixtures use the backup port."
        note = Path(self.j("note", "--title", "Port fact", "--type", "user", "--body", fact)["note"])
        original = note.read_bytes()
        page = root / "pages/port-reference.md"
        header = ("---\ntitle: Port reference\nsummary: Backup port\nkind: topic\nscope: global\n"
                  f"updated: 2026-11-20\nsources: [note/{note.name}]\n---\n\n")
        proved = header + fact + "\n"
        page.write_text(proved)
        self.py("print(json.dumps(wiki.commit('already cited fixture')))")
        folded = self.j("fold", FAKE_OMP_FOLD_FAILURE="unlink")
        self.assertEqual(folded["consumed"], [note.name])
        fold_ref = folded["runs"][0]["commit"]
        self.assertEqual(git(root, "show", "--format=", "--name-only", fold_ref, "--", "pages"), "")
        message = git(root, "show", "-s", "--format=%b", fold_ref)
        receipt = next((line for line in message.splitlines() if line.startswith("Wiki-Proof: ")), "")
        self.assertTrue(receipt, repr(message))
        self.assertIn("pages/port-reference.md", receipt)
        undo = self.j("undo", fold_ref)["result"]["commit"]
        self.assertIn(receipt, git(root, "show", "-s", "--format=%b", undo))
        for citation in (False, True):
            with self.subTest(citation=citation):
                page.write_text((header if citation else header.replace(f"note/{note.name}", "")) + "Other facts.\n")
                head = self.py("print(json.dumps(wiki.commit('proof no longer holds')))")
                preview = self.j("undo", undo, "--dry-run", ok=(3,))
                result = self.j("undo", undo, ok=(3,))
                self.assertEqual(result["files"], [])
                self.assertEqual(result["conflicts"], preview["conflicts"])
                self.assertIn("no valid fold proof", result["conflicts"][0]["reason"])
                self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
                self.assertEqual(note.read_bytes(), original)
        page.write_text(proved)
        self.py("print(json.dumps(wiki.commit('restore proof')))")
        self.j("undo", undo)
        self.assertFalse(note.exists())


class NoteDependencyUndo(Base):
    def test_fold_note_and_page_stay_together_on_undo_and_redo(self):
        fact = "The queued note uniquely records the fixture fact."
        for direction in ("undo", "redo"):
            with self.subTest(direction=direction):
                root = self.tmp / direction
                env = {"WIKI_HOME": str(root), "WIKI_STATE": str(self.tmp / f"{direction}-state")}
                self.wiki("init", **env)
                note = Path(self.j("note", "--title", "Pending", "--type", "user", "--body", fact, **env)["note"])
                original = note.read_bytes()
                result = self.j("fold", **env)
                self.assertEqual(result["consumed"], [note.name])
                ref = result["runs"][0]["commit"]
                page = root / "pages/agent-notes.md"
                self.assertIn(fact, page.read_text())
                self.assertIn("Wiki-Unit:", git(root, "show", "-s", "--format=%b", ref))
                if direction == "undo":
                    note.write_bytes(original + b"Independent staging.\n")
                    git(root, "add", "--", f"inbox/{note.name}")
                    note.unlink()
                else:
                    ref = self.j("undo", ref, **env)["result"]["commit"]
                    page.write_text("Independently staged page.\n")
                    git(root, "add", "--", "pages/agent-notes.md")
                    page.unlink()
                staged = git(root, "diff", "--cached")
                head = git(root, "rev-parse", "HEAD")
                preview = self.j("undo", ref, "--dry-run", ok=(3,), **env)
                attempt = self.j("undo", ref, ok=(3,), **env)
                self.assertEqual(attempt["files"], [])
                self.assertEqual(attempt["conflicts"], preview["conflicts"])
                self.assertEqual(git(root, "rev-parse", "HEAD"), head)
                self.assertEqual(git(root, "diff", "--cached"), staged)
                if direction == "undo":
                    self.assertIn(fact, page.read_text())
                    self.assertFalse(note.exists())
                else:
                    self.assertEqual(note.read_bytes(), original)
                    self.assertFalse(page.exists())

    def test_fold_rolls_back_one_note_unit_when_its_delete_fails(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        blocked = Path(self.j("note", "--title", "Blocked", "--type", "user", "--body", "Pending fact")["note"])
        independent = Path(self.j("note", "--title", "Independent", "--type", "project", "--cwd", self.alpha,
                                  "--body", "Independent fact")["note"])
        original = blocked.read_bytes()
        result = self.py("import contextlib, io\n"
                         "restore = wiki.restore_undo_file\n"
                         "def fail_one(entry):\n"
                         f"    if entry['path'] == 'inbox/{blocked.name}' and entry['mode'] == '000000':\n"
                         "        return 'fixture unlink failure'\n"
                         "    return restore(entry)\n"
                         "wiki.restore_undo_file = fail_one\n"
                         "with contextlib.redirect_stdout(io.StringIO()) as out:\n"
                         "    assert wiki.main(['fold', '--json']) == 1\n"
                         "print(json.dumps(json.loads(out.getvalue())))", WIKI_BATCH_CHARS="10000")
        self.assertEqual(result["consumed"], [independent.name])
        self.assertEqual(blocked.read_bytes(), original)
        self.assertFalse((root / "pages/agent-notes.md").exists())
        self.assertIn("Independent fact", git(root, "show", "HEAD:pages/agent-notes-alpha.md"))
        self.assertTrue(any("fixture unlink failure" in r.get("error", "") for r in result["runs"]))


class FoldUndo(Base):
    def test_fold_undo_restores_unsynced_notes(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        page = root / "pages/beta.md"
        page.write_text("---\ntitle: Beta\nsummary: Beta project\nkind: project\nscope: global\n"
                        "tags: []\nsources: []\nupdated: 2026-11-20\n---\n\nBaseline body.\n")
        self.py("print(json.dumps(wiki.commit('fixture page')))")
        base = page.read_bytes()

        plain = Path(self.j("note", "--title", "Plain", "--type", "user", "--body", "Ordinary fact")['note'])
        targeted = Path(self.py("name, meta, body = wiki.new_note('Targeted', 'project', 'Targeted fact', None)\n"
                                "meta['page'] = 'beta'\nprint(json.dumps(str(wiki.write_note(name, meta, body))))"))
        gated = Path(self.j("note", "--title", "Gated", "--type", "reference", "--gated", "zebra",
                            "--body", "    indented code\nkeep these spaces  ")['note'])
        originals = {p.name: p.read_bytes() for p in (plain, targeted, gated)}
        before = git(root, "rev-parse", "HEAD").strip()
        self.j("fold", "--dry-run")
        self.assertEqual(git(root, "rev-parse", "HEAD").strip(), before)

        data = self.py("import contextlib, io\n"
                       "orig = wiki.run_model\nlate = None\n"
                       "def run_model(*a, **kw):\n"
                       "    global late\n"
                       "    if late is None:\n"
                       "        late = wiki.save_note('Late arrival', 'user', 'Keep pending', None)[0].name\n"
                       "    return orig(*a, **kw)\n"
                       "wiki.run_model = run_model\n"
                       "with contextlib.redirect_stdout(io.StringIO()) as stdout:\n"
                       "    assert wiki.main(['fold', '--json']) == 0\n"
                       "print(json.dumps({**json.loads(stdout.getvalue()), 'late': late}))")
        self.assertEqual(set(data["selected"]), set(originals))
        self.assertEqual(set(data["consumed"]), set(originals))
        self.assertEqual((data["remaining"], data["folded"]), ([data["late"]], 3))
        gated_page, = (root / "pages").glob("gated-notes-*.md")
        self.assertTrue(gated_page.read_bytes().endswith(b"\n\n    indented code\nkeep these spaces  \n"))
        self.assertEqual(git(root, "log", "--format=%H", "--", f"inbox/{data['late']}"), "")
        receipts = [line.split()[0] for line in git(root, "log", "--format=%H %s", f"{before}..HEAD").splitlines()
                    if line.split(maxsplit=1)[1].startswith(("import merge-", "fold gated notes"))]
        self.assertGreaterEqual(len(receipts), 2)
        for ref in receipts:
            self.j("undo", ref)
        for name, body in originals.items():
            self.assertEqual((root / "inbox" / name).read_bytes(), body)
        self.assertEqual(page.read_bytes(), base)
        self.assertFalse(gated_page.exists())
        self.assertFalse((root / "pages/agent-notes.md").exists())

    def test_fold_refuses_to_consume_a_changed_tracked_input(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        note = Path(self.j("note", "--title", "Tracked", "--type", "user", "--body", "Fact")["note"])
        self.py("print(json.dumps(wiki.commit('fixture note')))")
        note.write_bytes(note.read_bytes() + b"Uncommitted change\n")
        before = note.read_bytes()
        head = git(root, "rev-parse", "HEAD")
        self.assertIn("uncommitted edits", self.j("fold", ok=(1,))["error"])
        self.assertEqual(git(root, "rev-parse", "HEAD"), head)
        self.assertEqual(note.read_bytes(), before)
        note.unlink()
        self.py("print(json.dumps(wiki.commit('remove fixture note')))")


    def test_fold_refuses_to_consume_an_ignored_input(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        note = Path(self.j("note", "--title", "Ignored", "--type", "user", "--body", "Fact")["note"])
        exclude = root / ".git/info/exclude"
        exclude.write_text(f"/inbox/{note.name}\n")
        before = note.read_bytes()
        head = git(root, "rev-parse", "HEAD")
        self.assertIn("cannot checkpoint ignored fold input", self.j("fold", ok=(1,))["error"])
        self.assertEqual(git(root, "rev-parse", "HEAD"), head)
        self.assertEqual(note.read_bytes(), before)
        note.unlink()


class FoldPageMerges(Base):
    def test_fold_applies_only_valid_page_merges(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        source = root / "pages/old-topic.md"
        successor = root / "pages/survivor.md"
        note = Path(self.j("note", "--title", "Pending", "--type", "user", "--body", "Keep me")['note'])
        content = ("---\ntitle: Old\nsummary: Old topic\nkind: {kind}\nscope: global\n"
                   "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nA durable fact.\n")
        for mode, kind, error in (("delete-protected", "feedback", "cannot delete protected page old-topic"),
                                  ("merge-loses-sources", "topic", "missing sources from old-topic")):
            source.write_text(content.format(kind=kind))
            head = self.py("print(json.dumps(wiki.commit('fold merge fixture')))")
            failed = self.j("fold", ok=(1,), FAKE_OMP_FOLD_FAILURE=mode)
            self.assertIn(error, failed["runs"][0]["error"])
            self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
            self.assertEqual(source.read_text(), content.format(kind=kind))
            self.assertFalse(successor.exists())
            self.assertTrue(note.exists())
        (root / ".git/info/exclude").write_text("/pages/survivor.md\n")
        successor.write_text(content.format(kind="topic"))
        rejected = self.j("fold", ok=(1,), FAKE_OMP_FOLD_FAILURE="merge-local-target")
        self.assertIn("merge destination survivor would not be versioned", rejected["runs"][0]["error"])
        self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
        self.assertTrue(source.exists())
        successor.unlink()
        (root / ".git/info/exclude").write_text("")
        accepted = self.j("fold", FAKE_OMP_FOLD_FAILURE="merge-ok")
        self.assertEqual(accepted["runs"][0]["deleted"], ["old-topic"])
        self.assertFalse(source.exists())
        self.assertIn("archive/original.md", successor.read_text())
        self.assertTrue(note.exists())
        note.unlink()

    def test_updated_merge_survivor_keeps_its_independent_staging(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        old, survivor = (root / "pages" / f"{s}.md" for s in ("old-topic", "survivor"))
        for p in (old, survivor):
            p.write_text(f"---\ntitle: {p.stem}\nsummary: Stable topic\nkind: topic\nscope: global\n"
                         "sources: [archive/original.md]\nupdated: 2026-11-20\n---\n\nOriginal.\n")
        note = Path(self.j("note", "--title", "Pending", "--type", "user", "--body", "Keep me")["note"])
        head = self.py("print(json.dumps(wiki.commit('stage fixture baseline')))")
        original = survivor.read_bytes()
        staged = original + b"Independent staged work.\n"
        survivor.write_bytes(staged)
        git(root, "add", "--", "pages/survivor.md")
        survivor.write_bytes(original)
        for mode in ("merge-local-target", "merge-ok"):
            with self.subTest(mode=mode):
                result = self.j("fold", ok=(1,), FAKE_OMP_FOLD_FAILURE=mode)
                self.assertIn("merge destination survivor has uncommitted changes", result["runs"][0]["error"])
                self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
                self.assertEqual(git(root, "show", ":pages/survivor.md").encode(), staged)
                self.assertEqual(survivor.read_bytes(), original)
                self.assertTrue(old.exists())
                self.assertTrue(note.exists())


class FoldPromotionPaths(Base):
    def test_fold_preflights_ignored_note_destination_before_writes(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        ignored = root / "pages/agent-notes.md"
        (root / ".git/info/exclude").write_text("/pages/agent-notes.md\n")
        note = Path(self.j("note", "--title", "Pending", "--type", "user", "--body", "Keep me")["note"])
        head = self.py("print(json.dumps(wiki.commit('queued note fixture')))")
        original = note.read_bytes()
        page = (b"---\ntitle: Local\nsummary: Local draft\nkind: topic\nscope: global\nsources: []\n"
                b"updated: 2026-11-20\n---\n\nPrivate.\n")
        for existing in (False, True):
            if existing:
                ignored.write_bytes(page)
            result = self.j("fold", ok=(1,))
            self.assertEqual((result["folded"], result["left"]), (0, 1))
            self.assertIn("page agent-notes would not be versioned", result["runs"][0]["error"])
            self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
            self.assertEqual(note.read_bytes(), original)
            self.assertEqual(ignored.exists(), existing)
            if existing:
                self.assertEqual(ignored.read_bytes(), page)
            self.assertEqual(git(root, "diff", "--cached"), "")
        note.unlink()
        self.py("print(json.dumps(wiki.commit('remove fixture note')))")

    def test_fold_retains_note_when_only_ignored_page_already_cites_it(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        note = Path(self.j("note", "--title", "Pending", "--type", "user", "--body", "Keep me")["note"])
        head = self.py("print(json.dumps(wiki.commit('queued note fixture')))")
        path = root / "pages/proof-only.md"
        (root / ".git/info/exclude").write_text("/pages/proof-only.md\n")
        path.write_text("---\ntitle: Proof-only page\nsummary: Local draft\nkind: topic\nscope: global\n"
                        f"sources: [note/{note.name}]\nupdated: 2026-11-20\n---\n\nKeep me\n")
        result = self.j("fold", ok=(1,), FAKE_OMP_FOLD_FAILURE="unlink")
        self.assertEqual(result["consumed"], [])
        self.assertIn("page proof-only would not be versioned", result["runs"][0]["error"])
        self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
        self.assertTrue(note.exists())
        note.unlink()
        self.py("print(json.dumps(wiki.commit('remove fixture note')))")

    def test_gated_fold_preflights_ignored_destination(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        (root / ".git/info/exclude").write_text("/pages/gated-notes-*.md\n")
        note = Path(self.j("note", "--title", "Gated", "--type", "user", "--gated", "fixture",
                           "--body", "Keep me")["note"])
        head = git(root, "rev-parse", "HEAD")
        original = note.read_bytes()
        result = self.j("fold", ok=(1,))
        self.assertIn("would not be versioned", result["error"])
        self.assertEqual(git(root, "rev-parse", "HEAD"), head)
        self.assertEqual(note.read_bytes(), original)
        self.assertEqual(list((root / "pages").glob("gated-notes-*.md")), [])
        note.unlink()


class DirtyInboxClosure(Base):
    def test_dirty_tracked_inbox_never_proves_closure(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        task = root / "inbox/_agent--zzz-open-task.md"
        task.write_text("---\ntitle: Tracked task\ntype: project\n---\n"
                        "- Waiting on the user to renew the fixture.\n\n" + "background " * 60 + "\n")
        item, = self.j("pending")["items"]
        receipt = Path(self.j("pending", "--mark-done", item["id"], "--why", "Requested")['note'])
        self.assertLess(receipt.name, task.name)
        head = self.py("print(json.dumps(wiki.commit('track both inbox inputs')))")
        original = task.read_bytes()
        changed = original.replace(b"- Waiting on the user to renew the fixture.\n", b"")
        task.write_bytes(changed)
        calls = self.tmp / "model-calls"
        result = self.j("fold", ok=(1,), FAKE_OMP_CALLS=str(calls), FAKE_OMP_FOLD_FAILURE="unlink")
        self.assertIn(f"fold input has uncommitted edits or staging: inbox/{task.name}", result["error"])
        self.assertEqual(git(root, "rev-parse", "HEAD").strip(), head)
        self.assertFalse(calls.exists())
        self.assertTrue(receipt.exists())
        task.write_bytes(original)

        result = self.py("real = wiki.run_model\n"
                         "def dirty_after_checkpoint(*a, **kw):\n"
                         f"    (wiki.INBOX / {task.name!r}).write_bytes({changed!r})\n"
                         "    return real(*a, **kw)\n"
                         "wiki.run_model = dirty_after_checkpoint\n"
                         f"notes = [wiki.read_note(wiki.INBOX / {receipt.name!r})]\n"
                         "with wiki.Lock():\n"
                         "    print(json.dumps(wiki.run_merge_pass('merge-fixture', notes, '')))\n",
                         FAKE_OMP_FOLD_FAILURE="unlink")
        self.assertEqual(result["inboxDone"], [])
        self.assertTrue(receipt.exists())
        self.assertEqual(task.read_bytes(), changed)
        self.assertEqual(git(root, "show", f"HEAD:inbox/{task.name}").encode(), original)


class PendingFold(Base):
    def test_fold_keeps_unapplied_inputs(self):
        self.wiki("init")
        note = Path(self.j("note", "--title", "A fact", "--type", "user", "--body", "Remember this.")["note"])
        original = note.read_bytes()
        for mode, rc in (("unlink", 0), ("nonzero", 1)):
            got = self.j("fold", ok=(rc,), FAKE_OMP_FOLD_FAILURE=mode)
            self.assertEqual((got["folded"], got["left"]), (0, 1))
            self.assertEqual(note.read_bytes(), original)
            self.assertFalse((note.parents[1] / "pages/agent-notes.md").exists())
        self.assertEqual(self.j("fold")["folded"], 1)

    def test_done_receipt_does_not_use_uncommitted_closure(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        path = root / "pages/dirty-open-items.md"
        page = ("---\ntitle: Dirty fixture\nsummary: Test task\nkind: topic\nscope: global\n"
                "updated: 2026-11-20\n---\n\n## Open items\n- Renew the item.\n")
        path.write_text(page)
        self.py("print(json.dumps(wiki.commit('version open task')))")
        ident = next(i["id"] for i in self.j("pending")["items"] if i["source"] == path.stem)
        note = Path(self.j("pending", "--mark-done", ident, "--why", "Task verified")["note"])
        receipt = note.read_bytes()
        path.write_text(page.replace("- Renew the item.\n", ""))
        self.assertEqual(self.j("fold", FAKE_OMP_FOLD_FAILURE="unlink")["consumed"], [])
        self.assertEqual(note.read_bytes(), receipt)
        self.assertEqual(git(root, "show", "HEAD:pages/dirty-open-items.md"), page)
        path.write_text(page)
        self.assertEqual(self.j("fold")["consumed"], [note.name])
        self.assertNotIn("Renew the item", git(root, "show", "HEAD:pages/dirty-open-items.md"))

    def test_fold_closes_an_item_only_for_a_done_note(self):
        """The merge prompt gives each note's parsed kind; only a `done` note closes an item. A page note that
        also carries a `pending-done:` line folds as a page note, and a note with prose after its marker as a
        plain note: their items stay open, as `pending` said."""
        self.wiki("init")
        wiki_dir = Path(self.env["WIKI_HOME"])
        todo = wiki_dir / "pages/alpha-agent-todo.md"
        todo.write_text(f"---\ntitle: Alpha agent todo\nsummary: Alpha work an agent may pick up\nkind: topic\n"
                        f"scope:\n  - {self.alpha}\ntags: []\nupdated: 2026-11-20\n---\n## Agent can do\n"
                        "- Trim the alpha handoff.\n- Measure the alpha cold start.\n- Rotate the alpha keys.\n")
        self.py("print(json.dumps(wiki.commit('pending page fixture')))")
        ids = {i["text"]: i["id"] for i in self.j("pending")["items"]}
        trim, cold, keys = ids["Trim the alpha handoff."], ids["Measure the alpha cold start."], ids["Rotate the alpha keys."]
        done = Path(self.j("pending", "--mark-done", trim, "--why", "the handoff is 4 KB now")["note"]).name
        before = self.j("pending")
        # A scratch unlink cannot consume a receipt while its task is still open in the page.
        failed = self.j("fold", FAKE_OMP_FOLD_FAILURE="done")
        self.assertEqual((failed["folded"], failed["left"]), (0, 1))
        self.assertEqual(self.j("pending")["done"], before["done"])
        self.assertTrue((wiki_dir / "inbox" / done).exists())
        self.assertIn("Trim the alpha handoff.", todo.read_text())
        mixed = "_agent--20261129-120000-box-mixed.md"
        (wiki_dir / "inbox" / mixed).write_text(
            f"---\ntitle: Cold start\ntype: project\ncwd: {self.alpha}\nhost: box\ncreated: 2026-11-29T12:00:00+05:30\n"
            f"page: alpha-agent-todo\n---\nThe alpha cold start is 2 s. Done with wiki://alpha-agent-todo.\n\n"
            f"Item: Measure the alpha cold start.\n\npending-done: {cold}\n")
        trailing = "_agent--20261129-120001-box-trailing.md"
        (wiki_dir / "inbox" / trailing).write_text(
            f"---\ntitle: Keys\ntype: project\ncwd: {self.alpha}\nhost: box\ncreated: 2026-11-29T12:00:01+05:30\n"
            f"---\nThe alpha keys rotate by script, from wiki://alpha-agent-todo.\n\nItem: Rotate the alpha keys.\n\n"
            f"pending-done: {keys}\n\nThe script lives in ~/bin.\n")
        before = self.j("pending")
        self.assertEqual([d["id"] for d in before["done"]], [trim])
        self.assertTrue({cold, keys} <= {i["id"] for i in before["items"]})

        prompt = self.tmp / "fold-prompt.txt"
        r = subprocess.run([sys.executable, str(WIKI_PY), "fold", "--json"], env={**self.env, "FAKE_OMP_PROMPT": str(prompt)},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["left"], 0)
        text = prompt.read_text()
        self.assertIn(f"- `wiki/inbox/{done}` (kind: done)", text)
        self.assertIn(f"- `wiki/inbox/{mixed}` (kind: page)", text)
        self.assertIn(f"- `wiki/inbox/{trailing}` (kind: plain)", text)
        page = todo.read_text()
        self.assertNotIn("Trim the alpha handoff.", page)
        self.assertIn("Measure the alpha cold start.", page)
        self.assertIn("Rotate the alpha keys.", page)
        self.assertIn("The alpha cold start is 2 s.", page)
        after = self.j("pending")
        self.assertEqual(after["done"], [])
        self.assertTrue({cold, keys} <= {i["id"] for i in after["items"]})


class Units(Base):
    def test_gate_detection(self):
        d = self.tmp / "gate"
        d.mkdir()
        cases = {
            "folded.md": ("---\nname: x\ndescription: >-\n  only when asked. DO NOT\n  READ UNLESS the user mentions KIWI\n"
                          "---\nbody\n", "the user mentions KIWI"),
            "plain-continued.md": ("---\nname: x\ndescription: first line\n  do not read unless MANGO\n---\nbody\n",
                                   "MANGO"),
            "do-not-read-unless-plum.md": ("---\nname: x\ndescription: y\n---\nbody\n", "plum"),
            "broken.md": ("---\nname: x\nnot yaml at all\n---\nDO NOT READ UNLESS FIG\n", "FIG"),
            "broken-wrapped.md": ("---\nname: x\nnot yaml at all\n---\nDO NOT READ\nUNLESS FIG\n", "FIG"),
            "no-frontmatter.md": ("# title\nDO NOT READ UNLESS LIME\n", "LIME"),
            "body-only.md": ("---\nname: x\ndescription: y\n---\nsays do not read unless in the body\n", None),
        }
        for name, (text, _) in cases.items():
            (d / name).write_text(text)
        got = self.py(f"from pathlib import Path\nprint(json.dumps({{f.name: wiki.gate_trigger(f) "
                      f"for f in Path({str(d)!r}).glob('*.md')}}))")
        self.assertEqual(got, {name: trig for name, (_, trig) in cases.items()})

    def test_provider_limit_lines(self):
        cases = {
            "omp": ('Working...\n429 {"type":"error","error":{"type":"rate_limit_error","message":"slow down"}} '
                    "retry-after-ms=60000\n", 1, True),
            "plain": ("Working...\n429 Rate limit exceeded\n", 1, True),
            "status_code": ('{"statusCode":429,"message":"Rate limit exceeded"}\n', 1, True),
            "quota": ("402 Payment Required: usage limit reached\n", 1, True),
            "claude": ("You've hit your limit · resets 10pm\n", 1, True),
            "codex": ("ERROR: You've hit your usage limit. Try again later.\n", 1, True),
            "discussion": ("The page documents the usage limit.\nError: tool failed\n", 1, False),
            "quoted": ("the docs say HTTP 429 means rate_limit_error; we retry on it\nError: tool failed\n", 1, False),
            "clean_exit": ("429 Rate limit exceeded\n", 0, False),
        }
        logs = self.tmp / "limit-logs"
        logs.mkdir()
        for name, (text, _, _) in cases.items():
            (logs / name).write_text(text)
        rcs = {name: rc for name, (_, rc, _) in cases.items()}
        got = self.py(f"from pathlib import Path\nout = {{}}\nfor n, rc in {rcs!r}.items():\n"
                      f"    wiki.LIMIT.clear()\n    out[n] = wiki.check_limit(rc, Path({str(logs)!r}) / n)\n"
                      "print(json.dumps({'out': out, 'retry': len(wiki._LIMIT_AT)}))")
        self.assertEqual(got["out"], {name: hit for name, (_, _, hit) in cases.items()})
        self.assertEqual(got["retry"], 1)  # only the omp line carries a retry-after

    def test_no_spawn_after_limit(self):
        calls = self.tmp / "spawn-calls"
        got = self.py("wiki.init_repo()\nwork = wiki.STATE / 'work/gate'\nwork.mkdir(parents=True, exist_ok=True)\n"
                      "wiki.LIMIT.set()\n"
                      "print(json.dumps(wiki.run_model('x', work, wiki.STATE / 'logs/gate.log', '1m', stoppable=True)))",
                      FAKE_OMP_CALLS=str(calls))
        self.assertEqual(got, [None, 0.0])
        self.assertFalse(calls.exists())

    def test_model_fallback_chain(self):
        fake = self.tmp / "chain_omp.py"
        fake.write_text("import sys\nmodel = sys.argv[sys.argv.index('--model') + 1]\n"
                        "if model.startswith('limited/'):\n"
                        "    print('429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\"}}'); sys.exit(1)\n"
                        "if model.startswith('broken/'):\n    print('The page documents the usage limit.')\n"
                        "    print('Error: tool failed'); sys.exit(1)\n"
                        "print('done by', model)\n")
        code = ("wiki.init_repo()\nwork = wiki.STATE / 'work/chain'\nwork.mkdir(parents=True, exist_ok=True)\n"
                "log = wiki.STATE / 'logs/chain.log'\nrc, _ = wiki.run_model('x', work, log, '1m')\n"
                "print(json.dumps({'rc': rc, 'model': wiki.model_used(log), 'log': log.read_text(), "
                "'kept': sorted(p.name for p in log.parent.glob('chain.*.log'))}))")
        env = dict(WIKI_OMP=f'"{sys.executable}" "{fake}"', WIKI_SANDBOX="0")
        # a provider limit hands the run to the next model; the failed attempt's log is kept beside it
        got = self.py(code, WIKI_MODEL="limited/a, good/b", **env)
        self.assertEqual((got["rc"], got["model"], got["log"]), (0, "omp/good/b", "done by good/b\n"))
        self.assertEqual(got["kept"], ["chain.limited-a.log"])
        # the fold's own setting wins over WIKI_MODEL for a fold pass
        fold = code.replace("'1m')", "'1m', kind='fold')")
        got = self.py(fold, WIKI_MODEL="broken/a", WIKI_FOLD_MODEL="limited/x,good/c", **env)
        self.assertEqual((got["rc"], got["model"]), (0, "omp/good/c"))
        # a failure in the work itself is the run's result: no second model redoes it
        got = self.py(code, WIKI_MODEL="broken/a,good/b", **env)
        self.assertEqual((got["rc"], got["model"]), (1, "omp/broken/a"))

    def test_gated_slug_collision(self):
        self.memory(self.beta, "DO NOT READ UNLESS ZEBRA IS MENTIONED.md", "---\nname: z\ndescription: g\n---\nZEBRA 2\n")
        got = self.py("wiki.init_repo()\nfirst = wiki.copy_gated(wiki.source_projects())\n"
                      "again = wiki.copy_gated(wiki.source_projects())\n"
                      "print(json.dumps({'first': first, 'again': again, 'pages': {s: p.sources for s, p in "
                      "wiki.load_pages().items() if p.gated}}))")
        self.assertEqual(len(got["first"]), 2)
        self.assertEqual(got["again"], [])  # stable: a second pass finds each file's own page
        self.assertEqual(sorted(len(s) for s in got["pages"].values()), [1, 1])
        self.assertEqual(len({s[0] for s in got["pages"].values()}), 2)
        self.assertIn("gated-zebra-is-mentioned", got["pages"])

    def test_exclusion_boundaries(self):
        root = self.home / "Development/projects"  # the fixture excludes root/secret
        for d in ("secret-tools", "secretkit", "secret/sub"):
            (root / d).mkdir(parents=True)
        for d in ("secret-tools", "secretkit", "secret/sub", "secret-gone"):
            self.memory(str(root / d), "m.md", "---\nname: m\ndescription: d\n---\nfact\n", session=False)
        got = self.py("print(json.dumps([p['slug'] for p in wiki.source_projects()]))")
        self.assertIn(slug(str(root / "secret-tools")), got)  # an existing sibling, not below secret
        self.assertIn(slug(str(root / "secretkit")), got)
        self.assertNotIn(slug(str(root / "secret/sub")), got)
        self.assertNotIn(slug(str(root / "secret-gone")), got)  # no session, no dir: the slug decides, closed
        self.assertNotIn(slug(str(root / "secret")), got)

    def test_conflict_notes_unique(self):
        got = self.py("wiki.init_repo()\np = wiki.PAGES / 'shared.md'\np.write_text('---\\ntitle: Shared\\n---\\nlive\\n')\n"
                      "for i in range(2):\n"
                      "    work, base = wiki.prepare_work('w%d' % i)\n"
                      "    p.write_text(p.read_text() + 'moved on %d\\n' % i)\n"
                      "    (work / 'wiki/pages/shared.md').write_text('---\\ntitle: Shared\\n---\\nrun %d\\n' % i)\n"
                      "    wiki.integrate(work, base, 'same-tag')\n"
                      "print(json.dumps(sorted(f.name for f in wiki.INBOX.glob('shared--*.md'))))")
        self.assertEqual(got, ["shared--same-tag-2.md", "shared--same-tag.md"])

    def test_note_kinds(self):
        """Each inbox note shape is told apart once, by read_note, from its name, first line and frontmatter."""
        d = self.tmp / "note-kinds"
        d.mkdir()
        fm = "---\ntitle: T\ntype: project\ncreated: 2026-11-29T10:00:00+05:30\n"
        cases = {
            "_agent--20261129-100000-mac-aa.md": (fm + "---\nA fact.\n", "plain"),
            "_agent--20261129-100001-mac-bb.md": (fm + "page: open-notes\n---\nA fact for that page.\n", "page"),
            "_agent--20261129-100002-mac-cc.md": (fm + "---\nThe item is done.\n\npending-done: deadbeef\n", "done"),
            "shared--merge-01.md": ("<!-- conflict: batch merge-01 edited this page from an older copy; fold its new "
                                    "facts and sources into pages/shared.md -->\n---\ntitle: Shared\n---\nrun\n",
                                    "conflict"),
            "shared--alpha-01.md": ("- a fact for shared\n\nsources:\n- alpha/memory/a.md\n", "target"),
        }
        for name, (text, _) in cases.items():
            (d / name).write_text(text)
        got = self.py(f"from pathlib import Path\nprint(json.dumps({{f.name: wiki.read_note(f)['kind'] "
                      f"for f in Path({str(d)!r}).glob('*.md')}}))")
        self.assertEqual(got, {name: kind for name, (_, kind) in cases.items()})

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "macOS sandbox-exec")
    def test_sandbox_and_redaction(self):
        for d in (self.home / ".claude/projects/-probe-proj/memory", self.home / ".omp/agent", self.home / "dotfiles"):
            d.mkdir(parents=True, exist_ok=True)
        (self.home / "dotfiles/AGENTS.md").write_text("rules\n")
        (self.home / ".omp/agent/AGENTS.md").symlink_to(self.home / "dotfiles/AGENTS.md")
        code = ("wiki.init_repo()\nwork = wiki.STATE / 'work/probe'\nwork.mkdir(parents=True, exist_ok=True)\n"
                "rc, _ = wiki.run_model('probe', work, wiki.STATE / 'logs/probe.log', '1m')\n"
                "s = next((wiki.STATE / 'sessions').glob('*_probe.jsonl')).read_text()\n"
                "print(json.dumps({'rc': rc, 'log': (wiki.STATE / 'logs/probe.log').read_text(), 'session': s}))")
        probe = f"{sys.executable} {CODE / 'tests/sandbox_probe.py'}"
        got = self.py(code, WIKI_OMP=probe)
        for name in ("projects", "claude_md", "agents_md", "agents_md_unlink", "claude_rename", "omp_agent_rename",
                     "wiki_git"):
            self.assertIn(f"probe {name} denied", got["log"])
        for name in ("scratch", "sessions", "omp_state", "transcript"):  # a runner's own transcript stays writable
            self.assertIn(f"probe {name} written", got["log"])
        self.assertEqual((self.home / "dotfiles/AGENTS.md").read_text(), "rules\n")
        self.assertTrue((self.home / ".omp/agent/AGENTS.md").is_symlink())
        for text in (got["log"], got["session"]):
            self.assertIn("[REDACTED-SECRET]", text)
            for leak in ("ghp_aaaa", "sk-bbbb", "b3BlbnNzaC1rZXktdjEAAAAA", "AAAAAAAAAA==", "END OPENSSH"):
                self.assertNotIn(leak, text)
        for line in got["session"].splitlines():
            json.loads(line)  # redaction keeps the JSONL valid
        off = self.py(code, WIKI_OMP=probe, WIKI_SANDBOX="0")
        self.assertIn("probe projects written", off["log"])


class IntegrateCasing(Base):
    """A scratch page that differs from a live page only in case never overwrites it."""

    def page(self, slug: str, meta: str, body: str) -> None:
        pages = Path(self.env["WIKI_HOME"]) / "pages"
        pages.mkdir(parents=True, exist_ok=True)
        (pages / f"{slug}.md").write_text(f"---\ntitle: {slug}\n{meta}kind: topic\nscope: global\n"
                                          f"updated: 2026-11-23\n---\n{body}\n")

    def test_integrate_refuses_another_casing_of_a_live_page(self):
        self.wiki("init")
        self.page("gated-thing", "summary: x\ngated: THING IS MENTIONED\n", "GATED THING BODY")
        gated = Path(self.env["WIKI_HOME"]) / "pages/gated-thing.md"
        before = gated.read_text()
        # macOS folds case: a scratch `Gated-Thing.md` written as-is would overwrite the gated page
        res = self.py(
            "work, base = wiki.prepare_work('case1', [])\n"
            "(work / 'wiki/pages/Gated-Thing.md').write_text('---\\ntitle: hijack\\nsummary: x\\nkind: topic\\n"
            "scope: global\\nupdated: 2026-11-23\\n---\\nHijacked\\n')\n"
            "print(json.dumps(wiki.integrate(work, base, 'case1', [])))"
        )
        self.assertEqual((res["added"], res["updated"], res["conflicts"]), ([], [], ["Gated-Thing"]))
        self.assertEqual(gated.read_text(), before)
        for f in (Path(self.env["WIKI_HOME"]) / "inbox").glob("Gated-Thing--case1*.md"):
            f.unlink()
        gated.unlink()




class HybridSearchAndMcp(ReaderFixture):
    def make_fake_dejavu(self, name: str, body: str) -> Path:
        return script(self.tmp / name, body)

    def test_read_uses_the_same_page_as_the_search(self):
        self.wiki("init")
        self.page("changing", "global", "Original fact.", kind="topic")
        page = Path(self.env["WIKI_HOME"]) / "pages/changing.md"
        fake = self.make_fake_dejavu("replace.py", f"from pathlib import Path\n"
                                     f"Path({str(page)!r}).write_text('---\\ngated: private\\n---\\nNew secret.')\n"
                                     "print('[]')\n")
        data = self.j("search", "Original", "--semantic", "--read", WIKI_DEJAVU=str(fake))
        self.assertIn("Original fact.", data["pages"][0]["body"])
        self.assertNotIn("New secret", json.dumps(data))

    def test_search_stopword_filtering_and_fallback(self):
        self.wiki("init")
        self.page("demo-dash", "global", "demo-dash listens on port 8080 on the server.", kind="tool")
        self.page("chatter", "global", "which does the what is how why " * 30, kind="topic")
        for data in self.reader_results("search", "which", "port", "does", "demo-dash", "use?"):
            self.assertEqual(data["hits"][0]["slug"], "demo-dash")
        # stopword-only query falls back to the cleaned words instead of returning nothing
        for data in self.reader_results("search", "what", "is", "the"):
            self.assertEqual(data["hits"][0]["slug"], "chatter")

    def test_search_semantic_rrf_fusion_and_gated_isolation(self):
        self.wiki("init")
        self.page("keyword-hit", "global", "gpu dashboard server settings", kind="tool")
        self.page("semantic-hit", "global", "graphics card controller endpoint 8787", kind="tool")
        self.page("beta-only", self.beta, "graphics card controller endpoint 8787", kind="tool")
        self.page("gated-hit", "global", "xylophone graphics card port", kind="topic")
        gp = Path(self.env["WIKI_HOME"]) / "pages/gated-hit.md"
        gp.write_text(gp.read_text().replace("tags: []", "gated: SECRET_TRIGGER\ntags: [gated]"))

        log = self.tmp / "dejavu-queries.jsonl"
        fake = self.make_fake_dejavu(
            "fake-dejavu.py",
            f"import json, os, sys\n"
            f"with open({str(log)!r}, 'a') as fh:\n"
            f"    fh.write(json.dumps({{'argv': sys.argv[1:], 'home': os.environ.get('HOME')}}) + '\\n')\n"
            f"print(json.dumps([\n"
            f"    {{'source': 'wiki', 'name': 'semantic-hit.md'}},\n"
            f"    {{'source': 'wiki', 'name': 'beta-only.md'}},\n"
            f"    {{'source': 'wiki', 'name': 'gated-hit.md'}},\n"
            f"    {{'source': 'claude', 'name': 'semantic-hit.md'}},\n"
            f"    {{'source': 'wiki', 'name': 'keyword-hit.md'}},\n"
            f"]))\n",
        )
        dj_home = str(self.tmp / "server-home")
        extra_env = {"WIKI_SEMANTIC": "1", "WIKI_DEJAVU": str(fake), "WIKI_DEJAVU_HOME": dj_home}

        for cmd_exe in ([sys.executable, str(WIKI_PY)], *([[os.environ["WIKI_RS"]]] if os.environ.get("WIKI_RS") else [])):
            # Default semantic fusion: sends raw query (including stopwords) with WIKI_DEJAVU_HOME, drops out-of-scope & gated
            log.write_text("")
            r = subprocess.run([*cmd_exe, "search", "which", "gpu", "dashboard?", "--cwd", self.alpha, "--json"],
                               env={**self.env, **extra_env, "WIKI_PY": str(WIKI_PY)}, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            got = json.loads(r.stdout)
            slugs = [h["slug"] for h in got["hits"]]
            self.assertEqual(slugs, ["keyword-hit", "semantic-hit"])
            self.assertEqual(got["hits"][0]["semanticRank"], 2)
            self.assertEqual(got["hits"][1]["semanticRank"], 1)
            self.assertNotIn("warnings", got)
            calls = [json.loads(ln) for ln in log.read_text().splitlines() if ln.strip()]
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["home"], dj_home)
            self.assertEqual(calls[0]["argv"],
                             ["memory", "search", "--json", "-n", "30", "-q", "--", "which gpu dashboard?"])

            # Text output shows ~<rank>
            rt = subprocess.run([*cmd_exe, "search", "which", "gpu", "dashboard?", "--cwd", self.alpha],
                                env={**self.env, **extra_env, "WIKI_PY": str(WIKI_PY)}, capture_output=True, text=True)
            self.assertEqual(rt.returncode, 0, rt.stdout + rt.stderr)
            self.assertIn("[[semantic-hit]] (tool) ~1", rt.stdout)

            # --no-semantic never calls dejavu
            log.write_text("")
            rn = subprocess.run([*cmd_exe, "search", "gpu", "dashboard", "--no-semantic", "--json"],
                                env={**self.env, **extra_env, "WIKI_PY": str(WIKI_PY)}, capture_output=True, text=True)
            self.assertEqual(rn.returncode, 0, rn.stdout + rn.stderr)
            self.assertEqual(log.read_text(), "")
            self.assertNotIn("semanticRank", json.loads(rn.stdout)["hits"][0])

            # --gated never calls dejavu (even with explicit --semantic)
            log.write_text("")
            rg = subprocess.run([*cmd_exe, "search", "xylophone", "--gated", "--semantic", "--json"],
                                env={**self.env, **extra_env, "WIKI_PY": str(WIKI_PY)}, capture_output=True, text=True)
            self.assertEqual(rg.returncode, 0, rg.stdout + rg.stderr)
            self.assertEqual(log.read_text(), "")
            gdata = json.loads(rg.stdout)
            self.assertEqual([h["slug"] for h in gdata["hits"]], ["gated-hit"])
            self.assertIn("warnings", gdata)

            # Failing dejavu: silent fallback by default, warning with explicit --semantic
            bad = self.make_fake_dejavu("bad-dejavu.py", "import sys; sys.exit(7)\n")
            bad_env = {**self.env, "WIKI_SEMANTIC": "1", "WIKI_DEJAVU": str(bad), "WIKI_PY": str(WIKI_PY)}
            rb1 = subprocess.run([*cmd_exe, "search", "gpu", "--json"], env=bad_env, capture_output=True, text=True)
            self.assertEqual(rb1.returncode, 0, rb1.stdout + rb1.stderr)
            self.assertNotIn("warnings", json.loads(rb1.stdout))
            rb2 = subprocess.run([*cmd_exe, "search", "gpu", "--semantic", "--json"], env=bad_env, capture_output=True, text=True)
            self.assertEqual(rb2.returncode, 0, rb2.stdout + rb2.stderr)
            self.assertIn("dejavu exited 7", json.loads(rb2.stdout)["warnings"][0])

    def test_mcp_stdio_end_to_end(self):
        rust = os.environ.get("WIKI_RS")
        if not rust and (CODE / "rs/target/release/wiki").is_file():
            rust = str(CODE / "rs/target/release/wiki")
        if not rust:
            self.skipTest("no Rust wiki binary for MCP test")
        self.wiki("init")
        self.page("alpha-hub", self.alpha, "Alpha hub links [[alpha-topic]].", kind="project")
        self.page("alpha-topic", self.alpha, "Alpha topic port 9911.", kind="topic")
        self.page("gated-mcp", "global", "Top secret 7777. Links [[alpha-topic]].", kind="topic")
        gp = Path(self.env["WIKI_HOME"]) / "pages/gated-mcp.md"
        gp.write_text(gp.read_text().replace("tags: []", "gated: MCP_TRIGGER\ntags: [gated]"))

        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "wiki_search", "arguments": {"query": "9911", "semantic": False}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "wiki_search", "arguments": {"query": "7777", "semantic": False}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "wiki_read", "arguments": {"slugs": ["alpha-topic"]}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "wiki_backlinks", "arguments": {"slug": "alpha-topic"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": "wiki_context", "arguments": {"cwd": self.alpha}}},
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
             "params": {"name": "wiki_read", "arguments": {"slugs": ["gated-mcp"]}}},
        ]
        r = subprocess.run([rust, "mcp"], input="\n".join(json.dumps(x) for x in reqs) + "\n",
                           env={**self.env, "WIKI_REMOTE_URL": "", "WIKI_PY": str(WIKI_PY)},
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        replies = {m["id"]: m for m in (json.loads(ln) for ln in r.stdout.splitlines() if ln.strip())}
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual([t["name"] for t in replies[2]["result"]["tools"]],
                         ["wiki_search", "wiki_read", "wiki_backlinks", "wiki_context"])
        self.assertIn("alpha-topic", replies[3]["result"]["content"][0]["text"])
        self.assertFalse(replies[3]["result"]["isError"])
        # gated page never appears in wiki_search over MCP
        self.assertEqual(replies[4]["result"]["content"][0]["text"], "no hits")
        self.assertFalse(replies[4]["result"]["isError"])
        self.assertIn("Alpha topic port 9911.", replies[5]["result"]["content"][0]["text"])
        self.assertIn("[[alpha-hub]]", replies[6]["result"]["content"][0]["text"])
        self.assertNotIn("gated-mcp", replies[6]["result"]["content"][0]["text"])
        ctx_text = replies[7]["result"]["content"][0]["text"]
        self.assertIn("DO NOT READ UNLESS MCP_TRIGGER", ctx_text)
        self.assertNotIn("Top secret 7777", ctx_text)
        self.assertTrue(replies[8]["result"]["isError"])
        self.assertNotIn("Top secret 7777", replies[8]["result"]["content"][0]["text"])


class FactPreservation(Base):
    def test_check_work_catches_lost_facts_and_accepts_superseded(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        (root / "pages/ops-tool.md").write_text(
            "---\ntitle: Ops tool\nsummary: ops\nkind: tool\nscope: global\ntags: []\nupdated: 2026-12-01\n---\n\n"
            "Config at `/etc/ops-tool/config.toml` listening on port 8793.\n")
        self.wiki("note", "--type", "reference", "--title", "New ops flags",
                  "--body", "Pass `--prefill auto` and check `/var/log/ops-tool.log` on port 9944.")
        [note_file] = [f.name for f in (root / "inbox").glob("_agent--*.md")]
        got = self.py(
            f"work, _ = wiki.prepare_work('fp1', [{note_file!r}])\n"
            f"(work / 'wiki/inbox' / {note_file!r}).unlink()\n"
            f"(work / 'wiki/pages/ops-tool.md').write_text("
            f"'---\\ntitle: Ops tool\\nsummary: ops\\nkind: tool\\nscope: global\\ntags: []\\nupdated: 2026-12-13\\n---\\n\\n"
            f"Config at `/etc/ops-tool/config.toml`. Pass `--prefill auto`.\\n')\n"
            f"p1 = wiki.check_work(work)['problems']\n"
            f"(work / 'superseded.json').write_text(json.dumps({{'pages/ops-tool': ['8793'], {note_file!r}: ['/var/log/ops-tool.log', '9944']}}))\n"
            f"p2 = wiki.check_work(work)['problems']\n"
            f"print(json.dumps({{'before': p1, 'after': p2}}))"
        )
        self.assertTrue(any(f"lost facts of inbox/{note_file}" in p and "9944" in p for p in got["before"]), got["before"])
        self.assertTrue(any("lost facts of pages/ops-tool" in p and "8793" in p for p in got["before"]), got["before"])
        self.assertEqual(got["after"], [])

    def test_keep_lost_notes_appends_thinned_note_verbatim_and_skips_uncited(self):
        self.wiki("init")
        root = Path(self.env["WIKI_HOME"])
        (root / "pages/keep-target.md").write_text(
            "---\ntitle: Keep target\nsummary: target\nkind: topic\nscope: global\ntags: []\nupdated: 2026-12-01\n---\n\nInitial.\n")
        self.wiki("note", "--type", "reference", "--title", "Thinned plain note",
                  "--body", "Binary at `/opt/special/bin` listens on 44321 running v2.9.4.")
        self.wiki("note", "--type", "reference", "--title", "Uncited page note", "--page", "keep-target",
                  "--body", "Only on page: `/srv/only/page` port 55112.", WIKI_NOTES_ONLY="1")
        notes = sorted(f.name for f in (root / "inbox").glob("_agent--*.md"))
        plain_name = next(n for n in notes if "Thinned plain note" in (root / "inbox" / n).read_text())
        page_name = next(n for n in notes if "Uncited page note" in (root / "inbox" / n).read_text())
        got = self.py(
            f"ns = [wiki.read_note(wiki.INBOX / n) for n in {notes!r}]\n"
            f"work, _ = wiki.prepare_work('fp2', {notes!r})\n"
            f"blobs = {{n: (work / 'wiki/inbox' / n).read_bytes() for n in {notes!r}}}\n"
            # Model cites plain_name on keep-target but drops all its facts; model deletes page_name without citing it
            f"(work / 'wiki/inbox' / {plain_name!r}).unlink()\n"
            f"(work / 'wiki/inbox' / {page_name!r}).unlink()\n"
            f"(work / 'wiki/pages/keep-target.md').write_text("
            f"'---\\ntitle: Keep target\\nsummary: target\\nkind: topic\\nscope: global\\ntags: []\\n"
            f"sources:\\n  - note/{plain_name}\\nupdated: 2026-12-13\\n---\\n\\nSummarized away.\\n')\n"
            f"kept = wiki.keep_lost_notes(work, ns, blobs)\n"
            f"text = (work / 'wiki/pages/keep-target.md').read_text()\n"
            f"print(json.dumps({{'kept': kept, 'text': text}}))"
        )
        self.assertEqual(got["kept"], [plain_name])
        self.assertIn("/opt/special/bin", got["text"])
        self.assertIn("44321", got["text"])
        self.assertIn("v2.9.4", got["text"])
        self.assertNotIn(page_name, got["text"])
        self.assertNotIn("/srv/only/page", got["text"])

    def test_recall_eval_runs_all_arms(self):
        self.wiki("init")
        self.j("import", "--all")
        self.wiki("note", "--type", "reference", "--title", "Alpha deploy port 8443", "--cwd", self.alpha,
                  "--body", "Alpha deploy listens on port 8443 at `/srv/alpha/bin` with `--strict` flag (v3.1.2).")
        self.j("fold")
        denied = self.j("recall-eval", "--no-dejavu", WIKI_NOTES_ONLY="1", ok=(2,))
        self.assertIn("WIKI_NOTES_ONLY", denied["error"])
        fake = script(self.tmp / "fake-dj-eval.py", "import json\n"
                      "print(json.dumps([{'source': 'wiki', 'name': 'agent-notes-alpha.md'}]))\n")
        data = self.j("recall-eval", "--no-generate", "-n", "5", WIKI_DEJAVU=str(fake))
        self.assertEqual(data["n"], 1)
        for arm in ("keyword", "grep", "dejavu", "hybrid"):
            self.assertEqual(data["arms"]["title"][arm]["hit@1"], 1.0, (arm, data["arms"]["title"]))
        self.assertTrue(Path(data["report"]).is_file())
        script(self.tmp / "fake-dj-eval.py", "raise SystemExit(1)\n")
        failed = self.j("recall-eval", "--no-generate", "-n", "5", WIKI_DEJAVU=str(fake))
        self.assertEqual(failed["arms"]["title"]["keyword"]["n"], 1)
        self.assertEqual(failed["arms"]["title"]["hybrid"], {"n": 0})

    def test_promotion_rejects_lost_fact_even_if_scratch_baseline_removed(self):
        self.wiki("init")
        result = self.py(
            "p = wiki.PAGES / 'old.md'\n"
            "head = ('---\\ntitle: Old\\nsummary: Original\\nkind: topic\\nscope: global\\n'"
            "        'tags: []\\nupdated: 2026-12-13\\n---\\n\\n')\n"
            "p.write_text(head + 'Serves port 9944.\\n')\n"
            "(wiki.PAGES / 'draft.md').write_text(head + 'Uncommitted copy of 9944.\\n')\n"
            "work, base = wiki.prepare_work('promote-facts')\n"
            "facts = wiki.load_fact_baseline(work)\n"
            "(work / wiki.FACT_BASELINE).unlink()\n"
            "scratch = work / 'wiki/pages'\n"
            "(scratch / 'old.md').write_text(head + 'Now serves port 19944.\\n')\n"
            "try:\n"
            "    wiki.integrate(work, base, 'promote-facts', destinations={}, fact_baseline=facts)\n"
            "except wiki.PromotionRejected as e:\n"
            "    print(json.dumps({'error': str(e), 'unchanged': p.read_text().endswith(' 9944.\\n')}))\n"
        )
        self.assertTrue(result["unchanged"])
        self.assertIn("lost fact of pages/old: 9944", result["error"])

if __name__ == "__main__":
    unittest.main()
