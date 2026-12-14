#!/usr/bin/env python3
"""Parity of the Rust read path (rs/) with wiki.py: byte-identical stdout and stderr and
the same exit code for search, read, context, hook, index and backlinks.

  python3 tests/parity.py [--rust BIN] [--wiki DIR] [--corpus FILE] [--jobs N] [--every K]

Cases: every page slug (read, read --json, backlinks), searches built from page titles and tags plus
fixed argument shapes (--cwd, --gated, --read [N], --json, -n, odd argv that the Rust side hands to
wiki.py), context and hook for every scope directory the pages name, and the same again on a temp
copy of the wiki without the page cache, with edge-case pages and notes added (gated pages, CRLF,
quoted lists, list titles, naive note times), and once more with settings from an env file
(WIKI_CONFIG: WIKI_HOME and WIKI_UMBRELLA). --corpus adds argv lists (a JSON array of arrays, e.g.
historical `wiki ...` calls) on both wikis; each corpus `search` also runs with --json, --gated,
--read 2 and --cwd <this repo>. --every K keeps every Kth generated case (a quick check).
BIN defaults to $WIKI_RS, then rs/target/release/wiki. DIR defaults to the wiki wiki.py uses.
Exit 0 when every case matches, 1 with the first diffs otherwise, 2 when no Rust binary is found.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
import wiki  # noqa: E402  (page parsing for case generation only)


def find_rust(arg: str | None) -> Path | None:
    for c in (arg, os.environ.get("WIKI_RS"), CODE / "rs/target/release/wiki"):
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return Path(c)
    return None


def scope_dirs(pages: dict) -> list[str]:
    dirs = set()
    for p in pages.values():
        if isinstance(p.scope, list):
            dirs.update(p.scope)
    return sorted(dirs)


def words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z][A-Za-z0-9.+-]{2,}", text)


def cases_for(pages: dict, every: int) -> list[tuple[list[str], str | None]]:
    """(argv, stdin) pairs; stdin None means no input (a closed pipe)."""
    slugs = sorted(pages)
    gated = [s for s in slugs if pages[s].gated]
    dirs = scope_dirs(pages)
    home = str(Path.home())
    out: list[tuple[list[str], str | None]] = []
    for s in slugs:
        out += [(["read", s], None), (["read", s, "--json"], None), (["backlinks", s], None)]
    if len(slugs) >= 3:
        out.append((["read", f"{slugs[1]}.md", slugs[2]], None))
    if slugs:
        out += [(["read", f"wiki://{slugs[0]}"], None), (["read", "no-such-page", slugs[0], "nope2"], None),
                (["backlinks", f"wiki://{slugs[0]}#x"], None)]
    out += [(["read", "--json", "no-such-page"], None), (["backlinks", "no-such-page"], None)]
    for g in gated:
        out += [(["read", g], None), (["search", *words(pages[g].gated)[:2], "--gated"], None),
                (["search", *words(pages[g].gated)[:2], "--gated", "--read", "3"], None),
                (["search", *words(pages[g].gated)[:2], "--gated", "--json", "--read"], None)]
    for i, s in enumerate(slugs):
        p = pages[s]
        terms = (words(p.title) + p.tags)[:1 + i % 3]
        if not terms:
            continue
        flags = [[], ["--json"], ["--cwd", dirs[i % len(dirs)]] if dirs else [], ["--gated"], ["--read"],
                 ["--read", "2"], ["--read=3", "--json"], ["-n", "3"], ["-n", "-2"], ["--cwd", "."]][i % 10]
        out.append((["search", *terms, *flags], None))
    out += [(["search", "wiki", "memory"], None), (["search", "WIKI", "--read", "2", "memory"], None),
            (["search", "which", "wiki", "memory", "does", "it", "use?"], None),
            (["search", "what", "is", "the"], None), (["search", "wiki", "--no-semantic"], None),
            (["search", "zzzz-no-hit"], None), (["search", "zzzz-no-hit", "--json"], None), (["search", " "], None),
            (["search", "2026", "--read"], None), (["search", "--read", "2", "wiki"], None),
            (["search", "a", "--read", "0"], None), (["search", "a", "--read=-1"], None), (["search", "x", "--js"], None),
            (["search", "a", "--json", "b"], None), (["search", "-n5", "wiki"], None), (["search", "--", "wiki"], None),
            (["search"], None), (["search", "wiki", "-n", "0"], None), (["search", "wiki", "--cwd", "~/projects"], None),
            (["search", "wiki", "--cwd="], None), (["read"], None), (["index", "extra"], None), (["hook", "agy"], None),
            (["context", "--budget-chars", "0"], None), (["context", "--budget-chars", "-3", "--json"], None),
            (["context", "--budget-chars", "1_000"], None), (["--json", "index"], None), (["search", "--help"], None)]
    budgets = ["1", "20", "40", "120", "300", "700", "1500", "3000", "6000", "16000", "40000"]
    targets = [*dirs, *sorted(wiki.UMBRELLA - {home}), home, "/", "/tmp", f"{home}/nonexistent-x"]
    for i, d in enumerate(targets):
        out += [(["context", "--cwd", d], None), (["context", "--cwd", d, "--instructions"], None),
                (["context", "--cwd", d, "--json", "--budget-chars", budgets[i % len(budgets)]], None),
                (["context", "--cwd", d, "--budget-chars", budgets[(i + 3) % len(budgets)], "--instructions"], None),
                (["index", "--cwd", d], None), (["index", "--cwd", d, "--json"], None)]
        for fmt in ("claude", "droid", "codex", "text"):
            out.append((["hook", fmt], json.dumps({"cwd": d, "hook_event_name": "SessionStart"})))
    out += [(["index"], None), (["index", "--json"], None), (["context"], None), (["context", "--cwd", ""], None),
            (["hook", "claude"], ""), (["hook", "claude"], "not json"), (["hook", "droid"], "[1, 2]"),
            (["hook", "text"], '{"cwd": 5}'), (["hook", "codex", "--json"], "{}")]
    return out[::every] if every > 1 else out


EDGE_PAGES = {
    "zz-edge-crlf": "---\r\ntitle: CRLF page\r\nsummary: carriage   returns\r\nkind: topic\r\nscope: global\r\n"
                    "tags: [edge, 'qu''oted', \"a,b\" , c d]\r\nupdated: 2026-11-22\r\n---\r\nbody with Edge words\r\n",
    "zz-edge-list-title": "---\ntitle:\n  - one\n  - \"two's\"\nsummary: \"json \\u00e9 \\\"esc\\\"\"\nkind: TOOL\n"
                          "scope:\n  - ~/projects/demo/\n  - /tmp\ntags: core\nupdated: x\n---\n\n# Edge\n\n"
                          "Edge [[zz-edge-crlf]] [[zz-edge-crlf|alias]] [[wiki://zz-edge-gated]] \u00c9DGE \u03a3\u03a3 caf\u00e9\n",
    "zz-edge-gated": "---\ntitle: Gated edge\nsummary: secret summary words\nkind: topic\nscope: [/tmp]\n"
                     "gated: when the task is about edge triggers\nupdated: 2026-11-22\n---\nEdge secret body line\n",
    "zz-edge-nofm": "no frontmatter at all, edge\n",
    "zz-edge-bad": "---\ntitle: 'single'\nweird line here\n- orphan item\nkind: project\nscope: /tmp/edge-proj\n"
                   "summary: [x, \"y\"\nupdated: 2026-11-22\n---\nEdge project hub\x1cwith separators\u2028and more\n",
    "zz-edge-hub": "---\ntitle: Edge hub\nsummary: hub for the edge dir\nkind: project\nscope:\n  - /tmp/edge-proj/sub\n"
                   "tags: [hub]\nupdated: 2026-11-22\n---\n" + ("A long hub line about edge things.\n" * 600),
}
EDGE_NOTES = {
    "_agent--20261122-000001-edge-aaaaaa.md": "---\ntitle: Naive time edge\ntype: project\ncwd: /tmp/edge-proj\n"
                                               "host: edge\ncreated: 2026-11-22T10:00:00\n---\nnaive note edge body\n",
    "_agent--20261122-000002-edge-bbbbbb.md": "---\ntitle: Gated note\ntype: user\ncwd: /tmp\nhost: edge\n"
                                               "created: 2026-11-22T10:00:00+05:30\ngated: edge secrets\n---\nhidden\n",
    "_agent--20261122-000003-edge-cccccc.md": "---\ntitle: Long note\ntype: feedback\ncwd: /tmp/elsewhere\nhost: edge\n"
                                               "created: 2026-11-21T23:59:59Z\n---\n" + ("word " * 400) + "\n",
    "_agent--20261122-000004-edge-dddddd.md": "no frontmatter edge note\n",
}


def fixture(src: Path) -> Path:
    """A copy of the wiki with no page cache (.git is a file: ensure_repo passes, the cache is off)."""
    tmp = Path(tempfile.mkdtemp(prefix="wiki-parity-"))
    shutil.copytree(src / "pages", tmp / "pages")
    shutil.copytree(src / "inbox", tmp / "inbox") if (src / "inbox").is_dir() else (tmp / "inbox").mkdir()
    (tmp / ".git").write_text("gitdir: none\n")
    for slug, text in EDGE_PAGES.items():
        (tmp / "pages" / f"{slug}.md").write_bytes(text.encode())
    for name, text in EDGE_NOTES.items():
        (tmp / "inbox" / name).write_text(text)
    return tmp


def run(cmd: list[str], stdin: str | None, env: dict, cwd: str) -> tuple[int, bytes, bytes]:
    r = subprocess.run(cmd, input=(stdin or "").encode(), capture_output=True, env=env, cwd=cwd, timeout=120)
    return r.returncode, r.stdout, r.stderr


def compare(rust: Path, wiki_home: Path | None, cases, jobs: int, label: str, extra_env: dict | None = None) -> list[str]:
    """wiki_home None: WIKI_HOME and WIKI_UMBRELLA come from the env file extra_env's WIKI_CONFIG names."""
    env = {**os.environ, "WIKI_HOME": str(wiki_home), "WIKI_PY": str(CODE / "wiki.py"),
           "WIKI_REMOTE_URL": "", "WIKI_SEMANTIC": "0", **(extra_env or {})}
    if wiki_home is None:
        env.pop("WIKI_HOME")
        env.pop("WIKI_UMBRELLA", None)
    cwd = str(CODE)

    def one(case):
        argv, stdin = case
        py = run([sys.executable, str(CODE / "wiki.py"), *argv], stdin, env, cwd)
        rs = run([str(rust), *argv], stdin, env, cwd)
        if py == rs:
            return None
        what = [k for k, a, b in zip(("exit", "stdout", "stderr"), py, rs) if a != b]
        detail = ""
        if py[1] != rs[1]:
            a, b = py[1], rs[1]
            i = next((i for i in range(min(len(a), len(b))) if a[i] != b[i]), min(len(a), len(b)))
            detail = f" first stdout diff at byte {i}: py {a[max(0, i - 40):i + 60]!r} rs {b[max(0, i - 40):i + 60]!r}"
        return f"[{label}] wiki {' '.join(argv)} (stdin {stdin!r:.40}): {', '.join(what)} differ (exit py {py[0]} rs {rs[0]}){detail}"

    with ThreadPoolExecutor(jobs) as ex:
        return [d for d in ex.map(one, cases) if d]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--rust")
    ap.add_argument("--wiki", default=str(wiki.WIKI))
    ap.add_argument("--corpus", help="JSON array of argv lists to replay as well")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    ap.add_argument("--every", type=int, default=1)
    ap.add_argument("--no-fixture", action="store_true", help="skip the temp-copy pass")
    args = ap.parse_args()
    rust = find_rust(args.rust)
    if rust is None:
        print("parity: no Rust binary (build rs/ or set WIKI_RS)", file=sys.stderr)
        return 2
    live = Path(os.path.expanduser(args.wiki))
    extra = []
    for a in json.load(open(args.corpus)) if args.corpus else []:
        extra.append((list(a), None))
        if a and a[0] == "search":
            extra += [([*a, *v], None) for v in (["--json"], ["--gated"], ["--read", "2"], ["--cwd", str(CODE)])]
    passes = [("live", live, None)]
    if not args.no_fixture:
        passes.append(("fixture", fixture(live), None))
    total, diffs = 0, []
    try:
        for label, home, _ in passes:
            pages = wiki.load_pages(home / "pages")
            cases = cases_for(pages, args.every) + extra
            total += len(cases)
            diffs += compare(rust, home, cases, args.jobs, label)
            if label == "fixture":
                fake = home / "fake-dejavu.py"
                slugs = [s for s in sorted(pages) if not pages[s].gated][:4]
                fake.write_text("#!/usr/bin/env python3\nimport json, sys, time\n"
                                "query = sys.argv[-1]\n"
                                "if query == 'broken edge': print('{}'); sys.exit(0)\n"
                                "if query == 'slow edge': time.sleep(3)\n"
                                f"print(json.dumps([{{'source':'wiki','name':s+'.md'}} for s in {slugs!r}]))\n")
                fake.chmod(0o755)
                sem_cases = [
                    (["search", "which", "edge", "words?"], None),
                    (["search", "which", "edge", "words?", "--json"], None),
                    (["search", "which", "edge", "words?", "--semantic", "--read", "2"], None),
                    (["search", "edge", "--gated", "--semantic", "--json"], None),
                    (["search", "edge", "--no-semantic", "--json"], None),
                    (["search", "broken", "edge", "--semantic", "--json"], None),
                    (["search", "slow", "edge", "--semantic", "--json"], None),
                    (["read", "--ungated-only", "zz-edge-gated", "--json"], None),
                    (["backlinks", "--ungated-only", "zz-edge-gated", "--json"], None),
                ]
                total += len(sem_cases)
                diffs += compare(rust, home, sem_cases, args.jobs, "fixture-semantic",
                                 {"WIKI_SEMANTIC": "1", "WIKI_DEJAVU": str(fake), "WIKI_SEMANTIC_TIMEOUT": "1"})
                missing = [(["search", "edge", "--semantic", "--json"], None)]
                total += len(missing)
                diffs += compare(rust, home, missing, args.jobs, "fixture-semantic-missing",
                                 {"WIKI_DEJAVU": str(home / "missing-dejavu")})
                conf = home / "config"
                conf.mkdir()
                (conf / "env").write_text(f"# settings as `wiki config` writes them\nWIKI_HOME=\"{home}\"\n"
                                          f" WIKI_UMBRELLA = '/tmp/edge-proj{os.pathsep}~/projects/' \n"
                                          "WIKI_SEMANTIC=1\nWIKI_UMBRELLA=/ignored-second-line\n")
                env_cases = [(["context", "--cwd", d, *f], None) for d in ("/tmp/edge-proj", "/tmp/edge-proj/sub")
                             for f in ([], ["--json"])]
                env_cases += [(["config", "--json"], None), (["index", "--cwd", "/tmp/edge-proj/sub"], None),
                              (["search", "edge", "--cwd", "/tmp/edge-proj/sub"], None),
                              (["hook", "text"], json.dumps({"cwd": "/tmp"}))]
                total += len(env_cases)
                diffs += compare(rust, None, env_cases, args.jobs, "fixture-env-file",
                                 {"WIKI_CONFIG": str(conf), "WIKI_SEMANTIC": "0"})
    finally:
        for label, home, _ in passes:
            if label == "fixture":
                shutil.rmtree(home, ignore_errors=True)
    for d in diffs[:30]:
        print(d)
    print(f"parity: {total - len(diffs)}/{total} cases identical ({rust})")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
