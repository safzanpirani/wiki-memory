#!/usr/bin/env python3
"""wiki-memory: a wiki of topic pages as the long-term memory of coding agents.

Read (no model):
  wiki context [--cwd PATH] [--budget-chars N] [--instructions]   the block a session loads at start
  wiki search <terms>... [--cwd PATH] [--gated] [--no-semantic] [--read [N]]   ranked search: words, fused
            with dejavu meaning search when dejavu is on PATH (--no-semantic for words only; --gated searches
            gated pages, by words only); --read N also prints the top N non-gated pages (put it after the terms)
  wiki read <slug>...  |  wiki index [--cwd PATH]  |  wiki backlinks <slug>  |  wiki log [-n N]
            (a slug or its address, wiki://<slug>)
  wiki status  |  wiki doctor  |  wiki lint [--fix]  |  wiki verify [--project CWD]
  wiki graph [-o FILE] [--cwd PATH] [--anon] [--open]   the pages and their links as one HTML page
  wiki pending [--project CWD]                 open work from pages and notes: needs you / agent can do / blocked
  wiki notes-audit [--since DATE] [--top N] [--judge [N]]   every note ever added: folded, thin, dropped (git only)
  wiki recall-eval [-n N] [--no-dejavu]        how often context and each search arm surface the page a folded
                                               note landed on (model-written questions, cached in the state dir)
  wiki serve [--port N]                        browse the wiki in a web browser (read-only, localhost)

Write (no model):
  wiki note --type user|feedback|project|reference --title T [--body TEXT] [--cwd PATH]
            [--page SLUG | --gated TRIGGER]    save one fact: to inbox/ for the next fold, or with
                                               --page straight onto a page, verbatim
  wiki notes [--cwd PATH | --all]              notes not folded yet
  wiki pending --mark-done ID --why TEXT       close an open item with a note the next fold acts on
  wiki sync                                    commit notes, pull --rebase, push (a wiki shared by machines)
  wiki history <slug>  |  wiki diff [ref]  |  wiki undo <ref> [--dry-run]

Model passes (a headless agent run in a sandbox; one at a time):
  wiki import --all | --project CWD [--dry-run] [--parallel N]   compile Claude Code memory files into pages
  wiki import --refresh-all | --refresh-project CWD | --refresh PATH...   re-import files that changed
  wiki import --gaps | --report | --mark-ingested
  wiki fold [--dry-run]                        fold inbox notes into pages
  wiki dream [--since-hours N] [--dry-run]     read recent sessions and update pages
  wiki nightly                                 sync, refresh, fold, sync: what the scheduled job runs
  wiki transcript <session.jsonl> [--from-event N]   a session's dialogue, bounded (dream reads with it)

Setup:
  wiki init                                    create the data repo
  wiki install [bin|claude-code|codex|droid|opencode|pi|omp|agy|skill|schedule ...] [--remove] [--dry-run]
               [--no-instructions] [--at HH:MM]   no target: bin, every agent found here and the skill
  wiki hook claude|droid|codex|agy|text        the memory block in one agent's hook format (hooks run it)
  wiki config [set KEY VALUE | unset KEY]      settings, their values and where each comes from
  wiki bootstrap [--dry-run] [--days N] [--project CWD]   (model) first pages from session history

Settings are WIKI_* environment variables, or the same lines in ~/.config/wiki-memory/env:
WIKI_HOME, WIKI_STATE, WIKI_PROJECTS, WIKI_RUNNER (claude, codex, omp), WIKI_RUNNER_CMD, WIKI_MODEL
(one model, or a comma-separated fallback chain), WIKI_SANDBOX=0, WIKI_NOTES_ONLY=1, WIKI_EXCLUDE,
WIKI_GLOBAL_DIRS, WIKI_UMBRELLA, WIKI_BATCH_CHARS, WIKI_MAX_TIME. See README.md.

Every verb takes --json. Exit codes: 0 ok, 1 failed, 2 usage, 3 lint issues or undo conflicts left,
4 another run holds the lock, 5 stopped on a provider quota or rate limit (running batches finish, no
new one starts).
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import enum
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Optional

IS_WIN = os.name == "nt"

if IS_WIN:
    import msvcrt

    if __name__ == "__main__" and not sys.flags.utf8_mode:
        # Pages, notes and configs are UTF-8; Windows' default text encoding is the ANSI code page. Run
        # again in UTF-8 mode, which every command this CLI writes (hooks, shim, schedule) already asks for.
        sys.exit(subprocess.call([sys.executable, "-X", "utf8", *sys.argv]))

    def _write_text_lf(self, data, encoding=None, errors=None, newline=None):
        """Path.write_text that keeps `\\n` (Python 3.9 has no newline argument): pages and notes stay
        byte-identical across platforms, so hashes, git diffs and the model's own edits agree."""
        with self.open("w", encoding=encoding, errors=errors, newline="\n" if newline is None else newline) as fh:
            return fh.write(data)

    Path.write_text = _write_text_lf
else:
    import fcntl


def lock_file(fh, blocking: bool) -> None:
    """An exclusive lock on an open file, released by unlock_file or by the process ending. Raises
    BlockingIOError when another process holds it and blocking is False."""
    if not IS_WIN:
        fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    fh.seek(0)
    while True:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except PermissionError:  # _LK_NBLCK reports contention as EACCES; other errors are fatal
            if not blocking:
                raise BlockingIOError("locked by another process")
            time.sleep(0.05)


def unlock_file(fh) -> None:
    if not IS_WIN:
        fcntl.flock(fh, fcntl.LOCK_UN)
        return
    fh.seek(0)
    with contextlib.suppress(OSError):
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def fspath(p) -> str:
    """A path as the string the CLI compares, stores in scopes and matches by prefix: forward slashes
    and an upper-case drive letter on Windows, unchanged elsewhere."""
    s = os.fspath(p)
    if IS_WIN:
        s = s.replace("\\", "/")
        if len(s) >= 2 and s[1] == ":":
            s = s[0].upper() + s[1:]
    return s


def _scope_path(p) -> str:
    s = fspath(p)
    # C: is drive-relative, not the root C:/. Synced pages can carry either platform's paths.
    return s[:3] if re.fullmatch(r"[A-Za-z]:/+", s) else s.rstrip("/") or "/"


def is_abs_path(s: str) -> bool:
    return s.startswith("/") or re.match(r"[A-Za-z]:/", s) is not None


def split_command(s: str) -> list[str]:
    """A command line from a setting (WIKI_OMP, WIKI_RUNNER_CMD) as argv. POSIX shell rules, except on
    Windows, where a backslash is a path separator: quotes group words and are dropped."""
    if not IS_WIN:
        return shlex.split(s)
    return [w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "'\"" else w for w in shlex.split(s, posix=False)]


def _path(var: str, default: Path) -> Path:
    return Path(os.path.expanduser(os.environ.get(var) or str(default)))


HOME = Path.home()
CODE = Path(__file__).resolve().parent
CONFIG = _path("WIKI_CONFIG", HOME / ".config/wiki-memory")


FROM_FILE: set[str] = set()  # WIKI_* keys whose value came from the env file


def _load_env_file() -> None:
    """`~/.config/wiki-memory/env`: WIKI_* settings, one KEY=VALUE per line. The real environment wins."""
    try:
        lines = (CONFIG / "env").read_text().splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key.startswith("WIKI_") and not key.startswith("#"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]  # one matching pair of outer quotes
            if key.strip() not in os.environ:
                os.environ[key.strip()] = value
                FROM_FILE.add(key.strip())


_load_env_file()


def _dirs(var: str) -> list[str]:
    return [_scope_path(os.path.expanduser(d)) for d in os.environ.get(var, "").split(os.pathsep) if d.strip()]


WIKI = _path("WIKI_HOME", HOME / ".local/share/wiki-memory/wiki")
STATE = _path("WIKI_STATE", HOME / ".local/share/wiki-memory/state")
PROJECTS = _path("WIKI_PROJECTS", HOME / ".claude/projects")
OMP_SESSIONS = _path("WIKI_OMP_SESSIONS", HOME / ".omp/agent/sessions")
DROID_SESSIONS = _path("WIKI_DROID_SESSIONS", HOME / ".factory/sessions")
CODEX_SESSIONS = _path("WIKI_CODEX_SESSIONS", HOME / ".codex/sessions")
EXCLUDE_FILE = _path("WIKI_EXCLUDE", CONFIG / "exclude.txt")
# The headless agent that does the model passes: claude (`claude -p`), codex (`codex exec`), omp (`omp -p`),
# or WIKI_RUNNER_CMD, a command line with {prompt}, {cwd} and {model} placeholders.
RUNNER_BINS = ("claude", "codex", "omp")
RUNNER_CMD = split_command(os.environ.get("WIKI_RUNNER_CMD", ""))
RUNNER = os.environ.get("WIKI_RUNNER") or ("custom" if RUNNER_CMD else
                                           next((r for r in RUNNER_BINS if shutil.which(r)), ""))


def _models(value: str) -> list[str]:
    """One model, or a fallback chain separated by commas; empty means the runner's own default."""
    return [m.strip() for m in value.split(",") if m.strip()] or [""]


MODEL = os.environ.get("WIKI_MODEL", "")  # empty: the runner's own default
# One model (or chain) per kind of pass; each falls back to WIKI_MODEL. A run that fails on the provider
# (auth, plan or rate limit, overload) goes to the next model in the chain.
PASS_MODELS = {k: _models(os.environ.get(f"WIKI_{k.upper()}_MODEL") or MODEL) for k in ("import", "fold", "dream")}
NIGHTLY_STEPS = ("sync", "refresh", "dream", "fold")  # the order they run in; a second sync closes the pass
NIGHTLY = [x.strip() for x in os.environ.get("WIKI_NIGHTLY", "sync,refresh,fold").split(",") if x.strip()]
THINKING = os.environ.get("WIKI_THINKING", "high")  # omp only
MAX_TIME = os.environ.get("WIKI_MAX_TIME", "50m")
DREAM_MAX_TIME = os.environ.get("WIKI_DREAM_MAX_TIME", "60m")
BATCH_CHARS = int(os.environ.get("WIKI_BATCH_CHARS", "220000"))
PAGES, INBOX = WIKI / "pages", WIKI / "inbox"
PAGE_REDIRECTS = "page-redirects.json"
RUN_LABEL = RUNNER + (f"/{MODEL}" if MODEL else "")

KINDS = ("user", "feedback", "machine", "project", "tool", "topic")
HEADINGS = {"user": "User", "feedback": "Feedback", "machine": "Machines", "project": "Projects",
            "tool": "Tools", "topic": "Topics"}
ORDER = ("title", "summary", "kind", "scope", "hub-for", "tags", "sources", "updated", "gated")
REQUIRED = ("title", "summary", "kind", "scope", "updated")
OVERSIZE = 8000
SUMMARY_MAX = 200
# Umbrella dirs: a page scoped to one applies only there, not to every project below it.
# WIKI_UMBRELLA adds more (a parent folder that holds many repos), separated by the path separator.
UMBRELLA = {fspath(HOME), *_dirs("WIKI_UMBRELLA")}
# Memory dirs whose facts are mostly cross-project: imported first, serially, with full edit rights.
# WIKI_GLOBAL_DIRS adds more (a dotfiles or ops repo whose memory is about everything).
GLOBAL_TIER = tuple(dict.fromkeys([*_dirs("WIKI_GLOBAL_DIRS"), *(fspath(p) for p in (HOME, HOME / ".claude", HOME / ".omp")),
                                   *sorted(UMBRELLA)]))
SKIP_CWD = ("/tmp", "/private/tmp", "/private/var/folders", "/var/folders")
# A PEM private key is redacted whole, BEGIN through END; with no END line, through the base64 body.
SECRET = re.compile(r"(?<![A-Za-z])sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]+"
                    r"|xox[bap]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}"
                    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----(?s:.*?)-----END [A-Z ]*PRIVATE KEY-----"
                    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[A-Za-z0-9+/=\s\\]*")
LINK = re.compile(r"\[\[([^\]|#\n]+)(?:[#|][^\]\n]*)?\]\]")
SOURCE_REF = re.compile(r"(?<![\w/])(-[\w.-]+/memory/[^\s`\"'\])]+\.md)")
GATE = re.compile(r"(?i)\bdo[\s_-]+not[\s_-]+read[\s_-]+unless\b[\s:,_-]*(.*)")
LOG_HEAD = re.compile(r"^## \[(\d{4}-\d{2}-\d{2})\] (\S+) \| (.*)$")
SLUG_OK = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class Usage(Exception):
    """Bad argument or ref: exit 2."""


def today() -> str:
    return date.today().isoformat()


def out(args, data, text: str) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False) if args.json else text)


def sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


# ---- frontmatter -------------------------------------------------------------------------------

FM = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)


def _scalar(v: str):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        try:
            return json.loads(v)
        except ValueError:
            return v[1:-1]
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def parse_frontmatter(text: str) -> tuple[dict, str, list[str]]:
    """A small YAML subset: `key: scalar`, `key: [a, b]`, and `key:` followed by `- item` lines."""
    m = FM.match(text)
    if not m:
        return {}, text, ["no frontmatter block"]
    meta, errors, key = {}, [], None
    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"^\s*-\s+(.*?)\s*$", line)
        if item and key is not None and isinstance(meta.get(key), list):
            meta[key].append(_scalar(item.group(1)))
            continue
        kv = re.match(r"^([A-Za-z_][\w-]*):(?:\s+(.*))?$", line)
        if not kv:
            errors.append(f"unparsed frontmatter line: {line.strip()[:60]}")
            continue
        key, v = kv.group(1), (kv.group(2) or "").strip()
        if v.startswith("#"):
            v = ""
        if v == "":
            meta[key] = []
        elif v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            meta[key] = [_scalar(x) for x in next(csv.reader([inner], skipinitialspace=True))] if inner else []
        else:
            meta[key] = _scalar(v)
    return meta, text[m.end():], errors


def _quote(v) -> str:
    v = str(v)
    plain = (v and v == v.strip() and v[0] not in "[]{}\"'#&*!|>%@`,?:-" and ": " not in v
             and " #" not in v and v.lower() not in ("true", "false", "null", "yes", "no", "~"))
    return v if plain else json.dumps(v, ensure_ascii=False)


def dump_frontmatter(meta: dict) -> str:
    lines = ["---"]
    for k in [*ORDER, *sorted(k for k in meta if k not in ORDER)]:
        if k not in meta:
            continue
        v = meta[k]
        if k == "scope" and v in ("global", ["global"]):
            lines.append("scope: global")
        elif k == "tags" and isinstance(v, list):
            lines.append("tags: [" + ", ".join(_quote(x) for x in v) + "]")
        elif isinstance(v, list):
            lines.append(f"{k}:")
            lines += [f"  - {_quote(x)}" for x in v]
        else:
            lines.append(f"{k}: {_quote(v)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def as_list(v) -> list:
    if v is None or v == "":
        return []
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]


def norm_source(s: str) -> str:
    s = fspath(s.strip().strip("`"))
    for root in (fspath(PROJECTS) + "/", "~/.claude/projects/", fspath(HOME / ".claude/projects") + "/"):
        if s.startswith(root):
            return s[len(root):]
    return s[2:] if s.startswith("./") else s


# ---- pages -------------------------------------------------------------------------------------

class Page:
    def __init__(self, path: Path, text: Optional[str] = None, parsed: Optional[tuple[dict, list[str]]] = None):
        """`parsed` is (meta, errors) from the page cache: the file is then read only if text or body is used."""
        self.path, self.slug = path, path.stem
        self._text, self._body = text, None
        if parsed is None:
            self.meta, self._body, self.errors = parse_frontmatter(self.text)
        else:
            self.meta, self.errors = parsed

    @property
    def text(self) -> str:
        if self._text is None:
            self._text = self.path.read_text(errors="replace")
        return self._text

    @property
    def body(self) -> str:
        if self._body is None:
            m = FM.match(self.text)
            self._body = self.text[m.end():] if m else self.text
        return self._body

    title = property(lambda s: str(s.meta.get("title") or s.slug))
    summary = property(lambda s: " ".join(str(s.meta.get("summary") or "").split()))
    kind = property(lambda s: str(s.meta.get("kind") or "").lower())
    tags = property(lambda s: [t.lower() for t in as_list(s.meta.get("tags"))])
    sources = property(lambda s: [norm_source(x) for x in as_list(s.meta.get("sources"))])
    gated = property(lambda s: str(s.meta.get("gated") or "").strip() if not isinstance(s.meta.get("gated"), list)
                     else " ".join(s.meta.get("gated")).strip())
    hub_for = property(lambda s: [_scope_path(x) for x in as_list(s.meta.get("hub-for"))])

    @property
    def scope(self):
        v = self.meta.get("scope")
        if v in (None, "", []):
            return None
        if v in ("global", ["global"]):
            return "global"
        return [_scope_path(os.path.expanduser(x)) for x in as_list(v)]

    def links(self) -> list[str]:
        return [link_target(t) for t in LINK.findall(self.body)]

    def index_line(self) -> str:
        if self.gated:
            return f"- [[{self.slug}]] — DO NOT READ UNLESS {self.gated}"
        return f"- [[{self.slug}]] — {self.summary or '(no summary)'}"


WIKI_SCHEME = "wiki://"


def link_target(t: str) -> str:
    """A slug from a slug, a `<slug>.md` name or a `wiki://<slug>` address."""
    t = t.strip()
    if t.startswith(WIKI_SCHEME):
        t = t[len(WIKI_SCHEME):].split("#")[0].strip("/")
    return t[:-3] if t.endswith(".md") else t


def address(slug: str) -> str:
    return WIKI_SCHEME + slug


PAGE_CACHE_VERSION = 1


def load_pages(root: Optional[Path] = None) -> dict[str, Page]:
    """Every page under root. For the live wiki, parsed frontmatter is cached in WIKI/.git/page-cache.json,
    keyed on each file's mtime, ctime and size, so an unchanged page is neither read nor parsed. The cache
    lives inside .git because the sandbox denies model runs writes there (a forged cache could ungate a
    page) and git never stages it."""
    root = root or PAGES
    if not root.exists():
        return {}
    files = sorted(root.glob("*.md"))
    if root != PAGES or not (WIKI / ".git").is_dir():
        return {p.stem: Page(p) for p in files}
    cache_file = WIKI / ".git/page-cache.json"
    old = {}
    try:
        data = json.loads(cache_file.read_text())
        if data["version"] == PAGE_CACHE_VERSION and data["root"] == str(root) and isinstance(data["pages"], dict):
            old = data["pages"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    pages, new = {}, {}
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue  # deleted since the glob
        sig = [st.st_mtime_ns, st.st_ctime_ns, st.st_size]
        hit = old.get(p.name)
        if isinstance(hit, dict) and hit.get("sig") == sig:
            page = Page(p, parsed=(hit["meta"], hit["errors"]))
        else:
            page = Page(p)
        pages[p.stem] = page
        new[p.name] = {"sig": sig, "meta": page.meta, "errors": page.errors}
    if new != old:
        tmp = WIKI / f".git/page-cache.json.{os.getpid()}.tmp"
        try:
            tmp.write_text(json.dumps({"version": PAGE_CACHE_VERSION, "root": str(root), "pages": new}))
            os.replace(tmp, cache_file)
        except OSError:
            tmp.unlink(missing_ok=True)  # sandboxed or read-only: the cache is an optimization
    return pages


def normalized_text(page: Page) -> str:
    """Canonical frontmatter (missing title/scope/tags/sources/updated filled) + the untouched body."""
    meta = dict(page.meta)
    meta.setdefault("title", page.slug.replace("-", " ").title())
    if isinstance(meta.get("kind"), str):
        meta["kind"] = meta["kind"].strip().lower()
    scope = page.scope
    meta["scope"] = "global" if scope in (None, "global") else list(dict.fromkeys(scope))
    meta["tags"] = list(dict.fromkeys(t.strip().lower() for t in as_list(meta.get("tags")) if t.strip()))
    meta["sources"] = list(dict.fromkeys(norm_source(s) for s in as_list(meta.get("sources")) if s.strip()))
    if isinstance(meta.get("summary"), str):
        meta["summary"] = " ".join(meta["summary"].split())
    upd = str(meta.get("updated") or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", upd):
        meta["updated"] = today()
    body = page.body.lstrip("\n")
    return dump_frontmatter(meta) + "\n" + body.rstrip() + "\n"


def page_errors(p: Page) -> list[str]:
    errs = list(p.errors)
    if not SLUG_OK.match(p.slug):
        errs.append("slug is not lowercase kebab-case")
    if p.errors == ["no frontmatter block"]:
        return errs
    for k in REQUIRED:
        if p.meta.get(k) in (None, "", []):
            errs.append(f"missing {k}")
    if p.kind and p.kind not in KINDS:
        errs.append(f"invalid kind {p.kind!r}")
    upd = p.meta.get("updated")
    if upd and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(upd)):
        errs.append(f"invalid updated {upd!r}")
    sc = p.scope
    if isinstance(sc, list) and any(not is_abs_path(s) for s in sc):
        errs.append("scope entries must be absolute paths or `global`")
    if len(p.summary) > SUMMARY_MAX:
        errs.append(f"summary longer than {SUMMARY_MAX} chars")
    return errs


# ---- index, scope, context ---------------------------------------------------------------------

def render_index(pages: dict[str, Page]) -> str:
    lines = ["# Wiki index", "", "Generated by the `wiki` CLI from page frontmatter; never edit by hand.", ""]
    ps = sorted(pages.values(), key=lambda p: p.slug)
    groups = [(HEADINGS[k], [p for p in ps if not p.gated and p.kind == k]) for k in KINDS]
    groups.append(("Other", [p for p in ps if not p.gated and p.kind not in KINDS]))
    groups.append(("Gated", [p for p in ps if p.gated]))
    for head, members in groups:
        if members:
            lines += [f"## {head}", "", *(p.index_line() for p in members), ""]
    return "\n".join(lines)


def write_index(pages: Optional[dict[str, Page]] = None) -> bool:
    text = render_index(load_pages() if pages is None else pages)
    f = WIKI / "index.md"
    if f.exists() and f.read_text() == text:
        return False
    f.write_text(text)
    return True


def path_related(scope_path: str, cwd: str) -> bool:
    if scope_path == cwd:
        return True
    if cwd.startswith(scope_path.rstrip("/") + "/") and scope_path not in UMBRELLA:
        return True  # working inside the project
    return scope_path.startswith(cwd.rstrip("/") + "/") and cwd not in UMBRELLA  # a sub-project


def in_scope(p: Page, cwd: Optional[str]) -> bool:
    if cwd is None or p.scope in (None, "global"):
        return True
    return any(path_related(s, cwd) for s in p.scope)


def project_page_scopes(pages: dict[str, Page]) -> dict[str, list[Page]]:
    by_scope = {}
    for p in pages.values():
        scope = p.scope
        if p.kind == "project" and not p.gated and isinstance(scope, list):
            for s in dict.fromkeys(scope):
                by_scope.setdefault(s, []).append(p)
    return by_scope


def persisted_hubs(by_scope: dict[str, list[Page]]) -> dict[str, str]:
    """The importer's scope-to-slug choice follows the hub page through Git and export."""
    known = {}
    for scope, pages in by_scope.items():
        if slug := min((p.slug for p in pages if scope in p.hub_for), default=None):
            known[scope] = slug
    return known


def hubs_for(pages: dict[str, Page], cwd: str) -> list[Page]:
    """Project hubs for cwd, best first: exact scope match, then the nearest enclosing project, then
    sub-projects (shallowest first). A sub-project never outranks a project that encloses cwd."""
    def rank(s: str) -> tuple[int, int]:
        if s == cwd:
            return (0, 0)
        if cwd.startswith(s.rstrip("/") + "/"):
            return (1, -len(s))  # enclosing: the deepest (nearest) first
        return (2, len(s))  # a sub-project of cwd

    by_scope = project_page_scopes(pages)
    canonical = hub_slugs(list(by_scope), persisted_hubs(by_scope))
    ranked = {}
    for scope, candidates in by_scope.items():
        if not path_related(scope, cwd):
            continue
        for p in candidates:
            key = (*rank(scope), p.slug != canonical[scope], p.slug)
            if p.slug not in ranked or key < ranked[p.slug]:
                ranked[p.slug] = key
    return [pages[s] for s in sorted(ranked, key=ranked.__getitem__)]


def here() -> str:
    """The directory the CLI acts for: WIKI_CWD (the hosted API sets it to its client's directory), else ours."""
    return fspath(os.environ.get("WIKI_CWD") or os.getcwd())


def resolve_cwd(path: Optional[str]) -> Optional[str]:
    if path is None:
        return None
    return _scope_path(Path(os.path.expanduser(path)).resolve())


def scoped_index(pages: dict[str, Page], cwd: str, hubs: Optional[list[Page]] = None) -> list[tuple[str, list[str]]]:
    ps = sorted(pages.values(), key=lambda p: p.slug)
    hub_slugs = [h.slug for h in (hubs_for(pages, cwd) if hubs is None else hubs)]
    local = [p for p in ps if not p.gated and isinstance(p.scope, list) and in_scope(p, cwd)]
    local.sort(key=lambda p: (p.slug not in hub_slugs, hub_slugs.index(p.slug) if p.slug in hub_slugs else 0,
                              KINDS.index(p.kind) if p.kind in KINDS else 9, p.slug))
    sections = [("This project", [p.index_line() for p in local])]
    sections.append(("Gated (open only when the task matches the trigger)",
                     [p.index_line() for p in ps if p.gated and in_scope(p, cwd)]))
    for kind in ("feedback", "user", "machine", "tool", "topic", "project"):
        sections.append((f"Global {HEADINGS[kind].lower()}",
                         [p.index_line() for p in ps if not p.gated and p.scope in (None, "global") and p.kind == kind]))
    return [(h, lines) for h, lines in sections if lines]


def page_block(p: Page) -> str:
    return f"### [[{p.slug}]] — {p.title}\n\n{p.body.strip()}\n"


def build_context(cwd: str, budget: int) -> dict:
    pages = load_pages()
    hubs = hubs_for(pages, cwd)
    head = (f"# Wiki memory for {cwd}\n\n"
            f"Agent wiki at `{WIKI}` (pages/<slug>.md, one topic per page). This block holds the scoped "
            "index plus the project hub and core pages. Open more with `wiki read <slug>`; find with "
            "`wiki search <terms> --cwd .`. Gated pages: read only when the task matches the trigger.")
    hub = hubs[0] if hubs else None
    hub_link = f"Project hub: [[{hub.slug}]]" if hub else ""
    if hub and len(head) + len(hub_link) + 3 > budget >= len(hub_link) + 1:
        return {"cwd": cwd, "budget": budget, "chars": len(hub_link) + 1, "hubs": [h.slug for h in hubs],
                "pagesIncluded": [], "truncated": [], "headerCut": True, "text": hub_link + "\n"}
    if hub and len(head) + len(hub_link) + 3 <= budget:
        head += "\n\n" + hub_link
    sections = scoped_index(pages, cwd, hubs)
    bodies = []
    seen = {hub.slug} if hub else set()
    core = [p for p in pages.values() if not p.gated and "core" in p.tags and in_scope(p, cwd)]
    users = [p for p in pages.values() if not p.gated and p.kind == "user" and in_scope(p, cwd)]
    for p in [*sorted(core, key=lambda p: (p.kind != "user", p.slug)), *sorted(users, key=lambda p: p.slug)]:
        if p.slug not in seen:
            seen.add(p.slug)
            bodies.append(p)
    used = len(head)
    index_cap = int(budget * 0.4)
    kept: list[tuple[str, list[str], int]] = []  # heading, kept lines, total lines

    def take_lines(cap: int) -> None:
        nonlocal used
        for i, (h, lines) in enumerate(sections):
            if i >= len(kept):
                kept.append((h, [], len(lines)))
            have = kept[i][1]
            for line in lines[len(have):]:
                cost = len(line) + 1 + (len(h) + 6 if not have else 0)
                if used + cost > cap:
                    return
                have.append(line)
                used += cost

    included, truncated, page_texts = [], [], []
    if hub and (body := hub.body.strip()):
        room = min(budget // 4, budget - used - 40)
        heading = f"### [[{hub.slug}]] — {hub.title}\n\n"
        suffix = f"\n… (truncated; `wiki read {hub.slug}`)\n"
        if len(heading) + len(body) + 1 <= room:
            page_texts.append(heading + body + "\n")
        elif (body_room := room - len(heading) - len(suffix)) >= 80:
            cut = body[:body_room].rstrip()
            cut = cut.rpartition("\n")[0].rstrip() or cut
            page_texts.append(heading + cut + suffix)
            truncated.append(hub.slug)
        if page_texts:
            included.append(hub.slug)
            used += len(page_texts[0]) + 1
    reserved = len(page_texts)
    take_lines(index_cap)
    # The reserved hub head stays even when the index and core pages fill the rest.
    for p in bodies:
        block = page_block(p)
        room = budget - used - 40
        if len(block) <= room:
            page_texts.append(block)
            used += len(block) + 1
            included.append(p.slug)
    take_lines(budget - 120)  # leftover budget goes back to the index

    def assemble() -> str:
        parts = [head]
        if kept:
            parts.append("## Index")
        for (h, have, total) in kept:
            if not have:
                parts.append(f"### {h}\n(+{total} pages: `wiki index --cwd {cwd}`)")
                continue
            more = f"\n(+{total - len(have)} more: `wiki index --cwd {cwd}`)" if total > len(have) else ""
            parts.append(f"### {h}\n" + "\n".join(have) + more)
        if page_texts:
            parts.append("## Pages\n\n" + "\n".join(page_texts))
        return "\n\n".join(parts).rstrip() + "\n"

    text = assemble()
    while len(text) > budget:  # the estimates above ignore separators; trim index lines, then pages
        many = next((have for _, have, _ in reversed(kept) if len(have) > 1), None)
        if many:
            many.pop()
        elif len(page_texts) > reserved:
            page_texts.pop()
            included.pop()
        elif any(have for _, have, _ in kept):
            next(have for _, have, _ in reversed(kept) if have).pop()
        elif kept:
            kept.pop()  # an index section reduced to its "+N pages" stub
        else:
            break
        text = assemble()
    header_cut = len(text) > budget
    if header_cut:  # the budget is below the minimal header: cut the header itself, with a note
        note = f"\n… (header cut to --budget-chars {budget}; it needs {len(text)})\n"
        text = text[:budget - len(note)].rstrip() + note if budget > len(note) + 20 else text[:budget]
    return {"cwd": cwd, "budget": budget, "chars": len(text), "hubs": [h.slug for h in hubs],
            "pagesIncluded": included, "truncated": truncated, "headerCut": header_cut, "text": text}


NOTE_PREFIX = "_agent--"
NOTE_TYPES = ("user", "feedback", "project", "reference")


def writer_host() -> bool:
    """Pages are rewritten on one host only, so two hosts that share the wiki never edit the same page.
    Every other host sets WIKI_NOTES_ONLY=1: it then only adds notes and syncs."""
    return os.environ.get("WIKI_NOTES_ONLY") != "1"


def require_writer(operation: str) -> None:
    if not writer_host():
        raise Usage(f"WIKI_NOTES_ONLY=1: {operation} changes pages; this host only adds notes (`wiki note`) "
                    "and syncs (`wiki sync`). Run it on the host that owns the pages")


class NoteKind(str, enum.Enum):
    """What an inbox note is. read_note decides it once, from the file name, the first line and the
    frontmatter; everything that treats notes differently branches on it."""
    PLAIN = "plain"        # `wiki note`
    PAGE = "page"          # `wiki note --page` that had to wait: `page: <slug>` names its page
    DONE = "done"          # `wiki pending --mark-done`: `pending-done: <id>` closes an open item
    CONFLICT = "conflict"  # a page version integrate could not take (CONFLICT_HEAD); named for its page
    TARGET = "target"      # an import run's facts for another page: `<target-slug>--<batch>.md`


CONFLICT_HEAD = "<!-- conflict: batch "


def note_kind(name: str, text: str, meta: dict, body: str) -> NoteKind:
    """Classify a note by its file name, conflict header and frontmatter or done marker."""
    if text.startswith(CONFLICT_HEAD):
        return NoteKind.CONFLICT
    if not name.startswith(NOTE_PREFIX):
        return NoteKind.TARGET
    if meta.get("page") not in (None, ""):
        return NoteKind.PAGE
    return NoteKind.DONE if note_done_id(body) else NoteKind.PLAIN


def note_done_id(body: str) -> Optional[str]:
    """The item a done note closes: the id on its last line, `pending-done: <id>` (as `--mark-done` writes it).
    A marker with more text after it closes nothing."""
    m = PEND_DONE.fullmatch(body.strip().rsplit("\n", 1)[-1])
    return m.group(1) if m else None


def note_gate_of(meta: dict) -> Optional[str]:
    """The trigger in a note's frontmatter, None for an open note."""
    return " ".join(str(meta.get("gated") or "").split()) or None


def note_gate(f: Path) -> Optional[str]:
    """The trigger of an inbox note as the file says now. A note that cannot be read counts as gated."""
    try:
        meta, _, _ = parse_frontmatter(f.read_text(errors="replace"))
    except OSError:
        return "unreadable"
    return note_gate_of(meta)


def read_note(f: Path, text: Optional[str] = None) -> Optional[dict]:
    """One inbox note with its kind; None if a fold removed it after the listing."""
    if text is None:
        try:
            text = f.read_text(errors="replace")
        except OSError:
            return None
    meta, verbatim, _ = parse_frontmatter(text)
    body = verbatim.strip()
    kind = note_kind(f.name, text, meta, body)
    return {"file": f.name, "kind": kind, "title": str(meta.get("title") or f.stem),
            "type": str(meta.get("type") or ""), "cwd": str(meta.get("cwd") or ""), "host": str(meta.get("host") or ""),
            "created": str(meta.get("created") or ""), "gated": note_gate_of(meta), "page": meta.get("page"), "body": body,
            "verbatim": verbatim.strip("\r\n")}


def pending_notes(*, read_text=None) -> list[dict]:
    """Agent notes waiting in inbox/ for `wiki fold`, newest first."""
    notes = []
    for f in INBOX.glob(f"{NOTE_PREFIX}*.md"):
        try:
            n = read_note(f, read_text(f) if read_text is not None else None)
        except OSError:
            continue
        if n:
            notes.append(n)

    def when(n: dict) -> float:  # hosts write their own UTC offsets, so compare instants, not strings
        try:
            return datetime.fromisoformat(n["created"]).timestamp()
        except ValueError:
            return 0.0
    notes.sort(key=lambda n: (when(n), n["file"]), reverse=True)
    return notes


def fold_gated_notes(selected: Optional[set[str]]) -> list[str]:
    """Gated agent notes go into gated pages verbatim, without any model seeing them: one page of
    notes per trigger (`gated-notes-<trigger>-<hash>`), apart from the verbatim copies of gated memory
    files, which a refresh rewrites whole. Returns the note files folded."""
    ready = []
    for n in reversed(pending_notes()):
        if not n["gated"] or selected is not None and n["file"] not in selected:
            continue
        words = re.sub(r"[^a-z0-9]+", "-", n["gated"].lower()).strip("-").split("-")
        # the hash keeps two triggers that start alike on separate pages
        f = PAGES / ("-".join(["gated-notes", *words[:6], sha(n["gated"].lower())[:6]]) + ".md")
        if not f.exists() or Page(f).gated.lower() == n["gated"].lower():
            ready.append((n, f))
    if ready:
        slugs = {f.stem for _, f in ready}
        tracked, dirty = promotion_page_state()
        preflight_promoted_pages(slugs, slugs, {}, tracked, dirty)
    checkpoint_notes([n["file"] for n, _ in ready], "checkpoint gated notes before fold")
    writes, related = {}, {}
    for n, f in ready:
        src = f"note/{n['file']}"
        entry = f"\n## {n['title']} ({n['created'][:10]}, {n['host']}, {n['type']})\n\n{n['verbatim']}\n"
        path = f.relative_to(WIKI).as_posix()
        related[n["file"]] = {path, f"inbox/{n['file']}"}
        if path in writes or f.exists():
            page = Page(f, writes[path].decode()) if path in writes else Page(f)
            if src in page.sources:  # a previous write reached the page but did not remove the note
                continue
            meta = dict(page.meta)
            meta["sources"] = list(dict.fromkeys([*page.sources, src]))
            meta["updated"] = today()
            if n["cwd"] and isinstance(page.scope, list) and n["cwd"] not in page.scope:
                meta["scope"] = [*page.scope, n["cwd"]]
            text = dump_frontmatter(meta) + page.body.rstrip("\n") + "\n" + entry
        else:
            meta = {"title": f"Gated notes: {n['gated'][:70]}", "summary": f"DO NOT READ UNLESS {n['gated']}"[:SUMMARY_MAX],
                    "kind": "topic", "scope": [n["cwd"]] if n["cwd"] else "global", "tags": ["gated"],
                    "sources": [src], "updated": today(), "gated": n["gated"]}
            text = (dump_frontmatter(meta) + "\nNotes agents saved with `wiki note --gated`, placed here by the "
                    "wiki CLI without any model reading them.\n" + entry)
        writes[path] = text.encode()
    applied, units, failures = promote_dependency_units(writes, {f"inbox/{n}" for n in related}, list(related.values()), {})
    done = [n for n in related if f"inbox/{n}" in applied]
    if done:
        append_log("fold", "gated notes", [f"{len(done)} gated notes placed verbatim, no model"])
        proofs = {n: {p: proof_digest(Page(WIKI / p)) for p in related[n] if p.startswith("pages/")} for n in done}
        commit_paths("fold gated notes", sorted(applied), metadata=True, units=units, proofs=proofs)
    if failures:
        raise PromotionRejected("; ".join(f"{f['path']}: {f['reason']}" for f in failures))
    return done


def note_in_scope(n: dict, cwd: Optional[str]) -> bool:
    if n["gated"]:
        return False
    if cwd is None or n["type"] in ("user", "feedback") or not n["cwd"]:
        return True
    return n["cwd"] == cwd or path_related(n["cwd"], cwd)


def notes_block(cwd: str, cap: int) -> tuple[str, list[str]]:
    notes = [n for n in pending_notes() if note_in_scope(n, cwd)]
    if not notes or cap < 200:
        return "", []
    head = ("## Recent notes (saved by agents, not yet folded into pages)\n\n"
            "Newer than the pages above; when they disagree, the note wins.\n")
    more = "\n(+{} more: `wiki notes`)\n"
    parts, used, shown = [head], len(head) + len(more) + 4, []  # the footer is part of the cap
    for n in notes:
        body = n["body"] if len(n["body"]) <= 900 else n["body"][:880].rsplit(" ", 1)[0] + " …"
        block = f"\n### {n['title']} ({n['type'] or 'note'}, {n['created'][:10]}, {n['host']})\n{body}\n"
        if used + len(block) > cap:
            break
        parts.append(block)
        used += len(block)
        shown.append(n["file"])
    if not shown:
        return "", []
    if len(shown) < len(notes):
        parts.append(more.format(len(notes) - len(shown)))
    return "".join(parts), shown


def context_with_notes(cwd: str, budget: int) -> dict:
    block, shown = notes_block(cwd, min(4000, budget // 4))
    data = build_context(cwd, budget - len(block) - 2 if block else budget)  # block <= budget / 4
    if block:
        data["text"] = (data["text"].rstrip() + "\n\n" + block).rstrip()
        data["chars"] = len(data["text"])
    data["notesIncluded"] = shown
    return data


# ---- git, lock, log ----------------------------------------------------------------------------

def git(*args: str, check: bool = True, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(cwd or WIKI), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r


def git_bytes(*args: str) -> Optional[bytes]:
    r = subprocess.run(["git", "-C", str(WIKI), *args], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def ensure_repo() -> None:
    if not (WIKI / ".git").exists():
        raise Usage(f"no wiki at {WIKI}; run `wiki init`")


def init_repo() -> bool:
    created = not (WIKI / ".git").exists()
    PAGES.mkdir(parents=True, exist_ok=True)
    INBOX.mkdir(exist_ok=True)
    for d in (PAGES, INBOX):
        (d / ".gitkeep").touch()
    if not (WIKI / "SCHEMA.md").exists():
        shutil.copy(CODE / "schema.md", WIKI / "SCHEMA.md")
    if not (WIKI / "log.md").exists():
        (WIKI / "log.md").write_text("# Wiki log\n\nAppend-only. The `wiki` CLI adds one entry per import batch, "
                                     "merge, dream, lint fix and undo.\n")
    if not (WIKI / ".gitattributes").exists():
        # pages stay byte-for-byte LF in every clone, also where Git for Windows converts line endings
        (WIKI / ".gitattributes").write_text("* -text\n")
    if created:
        git("init", "-q", "-b", "main")
        git("config", "core.autocrlf", "false")
    write_index()
    if created:
        append_log("init", "wiki created", [f"home {WIKI}"])
        commit("init")
    return created


class Lock:
    """One import/dream/undo/fix at a time, across processes."""

    def __init__(self):
        STATE.mkdir(parents=True, exist_ok=True)
        self.fh = open(STATE / "wiki.lock", "w")

    def __enter__(self):
        try:
            lock_file(self.fh, blocking=False)
        except BlockingIOError:
            raise Locked()
        return self

    def __exit__(self, *exc):
        unlock_file(self.fh)
        self.fh.close()


class Locked(Exception):
    pass


class StoreWrite:
    """Held while the live store changes: a model pass integrating and committing its pages, an undo,
    and every note landing in inbox/ (the hosted API's notes too). It is held for seconds, never for a
    whole model run (that is Lock's job), so a note written during a dream waits for the dream's
    integration or commit to end instead of landing in the middle of it. Blocking, and reentrant
    within one process (the flock is taken once; threads queue on the RLock)."""
    _rlock = threading.RLock()
    _depth = 0
    _fh = None

    def __enter__(self):
        StoreWrite._rlock.acquire()
        try:
            if StoreWrite._depth == 0:
                STATE.mkdir(parents=True, exist_ok=True)
                fh = open(STATE / "store-write.lock", "w")
                lock_file(fh, blocking=True)
                StoreWrite._fh = fh
            StoreWrite._depth += 1
        except BaseException:
            StoreWrite._rlock.release()
            raise
        return self

    def __exit__(self, *exc):
        StoreWrite._depth -= 1
        if StoreWrite._depth == 0:
            unlock_file(StoreWrite._fh)
            StoreWrite._fh.close()
            StoreWrite._fh = None
        StoreWrite._rlock.release()


def store_write(fn):
    """Run fn holding StoreWrite."""
    def held(*args, **kwargs):
        with StoreWrite():
            return fn(*args, **kwargs)
    held.__name__, held.__doc__ = fn.__name__, fn.__doc__
    return held


def append_log(op: str, title: str, lines: list[str]) -> None:
    with open(WIKI / "log.md", "a", newline="\n") as f:
        f.write(f"\n## [{today()}] {op} | {title}\n\n" + "".join(f"- {line}\n" for line in lines))


def redact_file(path: Path) -> bool:
    """Redact token-shaped text in one file in place (bytes it cannot decode survive). True if changed."""
    try:
        text = path.read_bytes().decode("utf-8", "surrogateescape")
    except OSError:
        return False
    new = SECRET.sub("[REDACTED-SECRET]", text)
    if new == text:
        return False
    path.write_bytes(new.encode("utf-8", "surrogateescape"))
    return True


def redact_changed() -> list[str]:
    """Token-shaped text never reaches git: redact it in changed files before staging."""
    flagged = []
    st = git("status", "--porcelain", "-z", "--untracked-files=all").stdout
    for entry in filter(None, st.split("\0")):
        path = WIKI / entry[3:]
        if path.is_file() and path.suffix == ".md" and redact_file(path):
            flagged.append(entry[3:])
    return flagged


@store_write
def commit(message: str) -> Optional[str]:
    owned = git("ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "pages").stdout.split("\0")
    write_index(committed_index_pages(owned))
    flagged = redact_changed()
    if flagged:
        append_log("redact", message, [f"token-shaped text redacted in {f}" for f in flagged])
    git("add", "-A")
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        return None
    git("commit", "-q", "-m", message)
    return git("rev-parse", "HEAD").stdout.strip()


def tree_pages(ref: str = "HEAD") -> set[str]:
    return {row.split("\t", 1)[1] for row in git("ls-tree", "-z", ref, "pages/").stdout.split("\0")
            if row.startswith(("100644 blob ", "100755 blob ")) and row.endswith(".md")}


def committed_markdown(directory: str, ref: str = "HEAD"):
    entries = [row.split("\t", 1) for row in git("ls-tree", "-z", ref, f"{directory}/").stdout.split("\0")
               if row.startswith(("100644 blob ", "100755 blob ")) and row.endswith(".md")]
    data = subprocess.run(["git", "-C", str(WIKI), "cat-file", "--batch"],
                          input="".join(f"{meta.split()[2]}\n" for meta, _ in entries).encode(),
                          capture_output=True, check=True).stdout
    offset = 0
    for _, path in entries:
        end = data.index(b"\n", offset)
        fields = data[offset:end].split()
        if len(fields) != 3 or fields[1] != b"blob":
            raise PromotionRejected(f"cannot load committed document {path}")
        offset = end + 1 + int(fields[2])
        text = data[end + 1:offset].decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        yield WIKI / path, text
        offset += 1


def committed_pages(ref: str = "HEAD") -> dict[str, Page]:
    return {f.stem: Page(f, text) for f, text in committed_markdown("pages", ref)}


def closure_inbox_notes():
    tracked = set()
    for f, text in committed_markdown("inbox"):
        tracked.add(f.name)
        if f.name.startswith(NOTE_PREFIX):
            yield read_note(f, text)
    for n in pending_notes():
        if n["file"] not in tracked:
            yield n


def committed_index_pages(paths: list[str]) -> dict[str, Page]:
    """Project HEAD onto the explicitly owned page changes. Never read unrelated untracked files."""
    owned = {p for p in paths if p.endswith(".md") and Path(p).parent == Path("pages")}
    if git("rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode == 0:
        tracked = tree_pages()
        changed = set(git("diff", "--name-only", "--no-renames", "-z", "HEAD", "--", "pages").stdout.split("\0"))
    else:
        tracked, changed = set(), set()
    pages = {}
    for path in sorted(tracked | owned):
        f = WIKI / path
        if path in owned or path not in changed:
            if plain_file(f):
                pages[f.stem] = Page(f)
                continue
            if path in owned:
                continue  # an owned deletion
        text = git_bytes("show", f"HEAD:{path}")
        if text is not None:
            pages[f.stem] = Page(f, text.decode(errors="replace"))
    return pages


@store_write
def commit_paths(message: str, paths: list[str], *, metadata: bool = False, operation: Optional[str] = None,
                 units=(), proofs: Optional[dict] = None) -> Optional[str]:
    """Commit explicitly owned worktree paths, leaving unrelated edits and staging alone."""
    if metadata:
        write_index(committed_index_pages(paths))
        paths = [*paths, "index.md", "log.md"]
    paths = list(dict.fromkeys(paths))
    if not paths:
        return None
    flagged = [p for p in paths if p.endswith(".md") and redact_file(WIKI / p)]
    if flagged and metadata:
        append_log("redact", message, [f"token-shaped text redacted in {p}" for p in flagged])
    git("--literal-pathspecs", "add", "-A", "--", *paths)
    if git("--literal-pathspecs", "diff", "--cached", "--quiet", "--", *paths, check=False).returncode == 0:
        return None
    trailers = [f"Wiki-Operation: {operation}"] if operation else []
    trailers += ["Wiki-Unit: " + json.dumps(sorted(unit), separators=(",", ":")) for unit in units if len(unit) > 1]
    trailers += ["Wiki-Proof: " + json.dumps([name, pages], sort_keys=True, separators=(",", ":"))
                 for name, pages in sorted((proofs or {}).items())]
    trailer = ["-m", "\n".join(trailers)] if trailers else []
    git("--literal-pathspecs", "commit", "-q", "-m", message, *trailer, "--", *paths)
    return git("rev-parse", "HEAD").stdout.strip()


def checkpoint_notes(names: list[str], message: str) -> Optional[str]:
    """Give undo the exact selected inputs without versioning or replacing other pending work."""
    if not names:
        return None
    paths = [f"inbox/{name}" for name in names]
    status = git("--literal-pathspecs", "status", "--porcelain", "-z", "--untracked-files=all", "--ignored=matching",
                 "--", *paths).stdout
    fresh = []
    for row in filter(None, status.split("\0")):
        if row.startswith("!! "):
            raise RuntimeError(f"cannot checkpoint ignored fold input: {row[3:]}")
        if not row.startswith("?? "):
            raise RuntimeError(f"fold input has uncommitted edits or staging: {row[3:]}")
        fresh.append(row[3:])
    return commit_paths(message, fresh)


def committed_subjects() -> set[str]:
    r = git("log", "--format=%s", check=False)
    return set(r.stdout.splitlines()) if r.returncode == 0 else set()


def last_commit(grep: str) -> Optional[dict]:
    r = git("log", "-1", "--format=%H%x09%cI%x09%s", f"--grep={grep}", check=False)
    if r.returncode or not r.stdout.strip():
        return None
    h, when, subj = r.stdout.strip().split("\t", 2)
    return {"commit": h[:7], "date": when, "subject": subj}


# ---- lint --------------------------------------------------------------------------------------

def lint(pages: dict[str, Page]) -> dict:
    inbound: dict[str, set] = {s: set() for s in pages}
    dangling = []
    for p in pages.values():
        if p.gated:
            continue  # verbatim copies of memory files: their links point at old memory slugs
        for t in p.links():
            if t in pages:
                if t != p.slug:
                    inbound[t].add(p.slug)
            else:
                dangling.append({"page": p.slug, "link": t})
    orphans = [s for s, src in inbound.items() if not src and pages[s].kind != "project" and not pages[s].gated]
    frontmatter = [{"page": p.slug, "error": e} for p in pages.values() for e in page_errors(p)]
    oversize = [{"page": p.slug, "chars": len(p.text)} for p in pages.values()
                if len(p.text) > OVERSIZE and not p.gated]
    titles: dict[str, list[str]] = {}
    for p in pages.values():
        if not p.gated:
            titles.setdefault(p.title.strip().lower(), []).append(p.slug)
    duplicates = [{"title": t, "pages": s} for t, s in titles.items() if len(s) > 1]
    by_scope = project_page_scopes(pages)
    canonical = hub_slugs(list(by_scope), persisted_hubs(by_scope))
    hub_conflicts = [{"scope": s, "canonical": canonical[s], "pages": sorted(p.slug for p in ps)}
                     for s, ps in sorted(by_scope.items()) if len(ps) > 1]
    idx = WIKI / "index.md"
    drift = not idx.exists() or idx.read_text() != render_index(pages)
    inbox = sorted(f.name for f in INBOX.glob("*.md")) if INBOX.exists() else []
    res = {"pages": len(pages), "dangling": dangling, "orphans": sorted(orphans), "frontmatter": frontmatter,
           "oversize": oversize, "duplicateTitles": duplicates, "projectHubs": hub_conflicts,
           "indexDrift": drift, "inbox": inbox}
    res["issues"] = sum(len(res[k]) for k in ("dangling", "orphans", "frontmatter", "oversize",
                                               "duplicateTitles", "projectHubs", "inbox")) + int(drift)
    return res


def lint_summary(res: dict) -> str:
    return (f"{res['pages']} pages: {len(res['dangling'])} dangling links, {len(res['orphans'])} orphans, "
            f"{len(res['frontmatter'])} frontmatter errors, {len(res['oversize'])} oversize, "
            f"{len(res['duplicateTitles'])} duplicate titles, {len(res['projectHubs'])} competing hub scopes, "
            f"index drift {'yes' if res['indexDrift'] else 'no'}, "
            f"{len(res['inbox'])} inbox notes")


def lint_text(res: dict, limit: int = 0) -> str:
    def cap(xs):
        return xs if not limit else xs[:limit]
    lines = [lint_summary(res)]
    lines += [f"  dangling  [[{d['link']}]] in {d['page']}" for d in cap(res["dangling"])]
    lines += [f"  orphan    {s}" for s in cap(res["orphans"])]
    lines += [f"  frontmatter {e['page']}: {e['error']}" for e in cap(res["frontmatter"])]
    lines += [f"  oversize  {o['page']} ({o['chars']} chars)" for o in cap(res["oversize"])]
    lines += [f"  duplicate title {d['title']!r}: {', '.join(d['pages'])}" for d in cap(res["duplicateTitles"])]
    lines += [f"  competing hubs for {d['scope']} (canonical slug {d['canonical']}): {', '.join(d['pages'])}"
              for d in cap(res["projectHubs"])]
    lines += [f"  inbox     {n}" for n in cap(res["inbox"])]
    return "\n".join(lines)


def fix_pages() -> list[str]:
    changed = []
    for p in load_pages().values():
        if p.errors == ["no frontmatter block"]:
            continue
        new = normalized_text(p)
        if new != p.text:
            p.path.write_text(new)
            changed.append(p.slug)
    return changed


# ---- memory sources ----------------------------------------------------------------------------

def excluded_dirs() -> tuple[str, ...]:
    """exclude.txt (shared with dream): one directory per line, `~` allowed, `#` starts a comment."""
    if not EXCLUDE_FILE.exists():
        return ()
    lines = (line.split("#", 1)[0].strip() for line in EXCLUDE_FILE.read_text().splitlines())
    return tuple(_scope_path(os.path.expanduser(line)) for line in lines if line)


def is_excluded(cwd: str, dirs: tuple[str, ...]) -> bool:
    """cwd is one of dirs or below one, compared at path boundaries (also after resolving symlinks)."""
    cands = {cwd.rstrip("/") or "/", fspath(os.path.realpath(cwd))}
    roots = {x.rstrip("/") or "/" for d in dirs for x in (d, fspath(os.path.realpath(d)))}
    return any(c == d or c.startswith(d.rstrip("/") + "/") for c in cands for d in roots)


def memory_dir_excluded(slug: str, cwd: str, how: str, dirs: tuple[str, ...]) -> bool:
    """Whether a memory dir belongs to an excluded project. `how` says where its cwd came from (see
    slug_to_cwd). A session header or an existing directory the slug decodes to is a real path, compared
    at path boundaries, so `~/Development/projects/cyberkit` or `cyber-tools` is not caught by an excluded
    `cyber`. Slugs are ambiguous (`/`, `.` and `-` all become `-`); when `cyber/tools` and `cyber-tools`
    both exist, the decode prefers the exact sibling name, which is then kept. Only when the cwd is a
    guess (no session, no such directory) does the slug decide, failing closed: equal to an excluded
    dir's slug or starting with it followed by `-`."""
    if is_excluded(cwd, dirs):
        return True
    if how != "guess":
        return False
    return any(slug == s or slug.startswith(s + "-") for s in map(path_slug, dirs))


def path_slug(p: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def session_header(path: Path) -> tuple[str, str]:
    """(cwd, title) from a session's first lines."""
    cwd, title, prompt = "", "", ""
    try:
        fh = path.open("rb")
    except OSError:
        return "", ""
    with fh:
        for i, line in enumerate(fh):
            if i >= 40:
                break
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get("type")
            if kind == "title":
                title = obj.get("title", "")
            elif kind == "custom-title":
                title = obj.get("customTitle", "") or title
            elif kind == "summary" and not title:
                title = obj.get("summary", "")
            elif kind == "session":
                cwd = obj.get("cwd", "")
                break
            elif kind == "session_start":  # Droid
                cwd, title = obj.get("cwd", ""), obj.get("title", "")
                break
            elif kind == "session_meta":  # Codex
                cwd = (obj.get("payload") or {}).get("cwd", "")
                break
            elif obj.get("cwd") and not cwd:
                cwd = obj["cwd"]
            if kind == "user" and not prompt:
                content = (obj.get("message") or {}).get("content")
                if isinstance(content, list):
                    content = next((c.get("text", "") for c in content
                                    if isinstance(c, dict) and c.get("type") == "text"), "")
                prompt = " ".join(str(content or "").split())[:60]
            if cwd and title:
                break
    return fspath(cwd) if isinstance(cwd, str) else "", title or prompt


def slug_to_cwd(slug: str, d: Path) -> tuple[str, str]:
    """Claude's project slug drops `/` and `.`; recover the cwd from a session file or the filesystem.
    Returns (cwd, how): `session` (a session header names it), `fs` (an existing directory whose slug
    is exactly this one; longer directory names are tried first) or `guess` (the directory is gone)."""
    for j in sorted(d.glob("*.jsonl"))[:10]:
        cwd, _ = session_header(j)
        if cwd and path_slug(cwd) == slug:
            return _scope_path(cwd), "session"

    def subdirs(base: str) -> list[str]:
        top = base + "/" if not base or base.endswith(":") else base  # "" is /, "C:" is C:/
        return [e for e in os.listdir(top) if os.path.isdir(os.path.join(top, e))]

    def walk(base: str, rest: str) -> Optional[str]:
        if not rest:
            return base or "/"
        try:
            entries = subdirs(base)
        except OSError:
            return None
        for e in sorted(entries, key=len, reverse=True):
            s = "-" + path_slug(e)
            if rest == s or rest.startswith(s + "-"):
                hit = walk(f"{base}/{e}", rest[len(s):])
                if hit:
                    return hit
        return None

    # Windows: C:\Users\x encodes as C--Users-x; the drive is the root the walk starts from
    drive = re.match(r"([A-Za-z])-(?=-)", slug) if IS_WIN else None
    root, rest0 = (drive.group(1).upper() + ":", slug[2:]) if drive else ("", slug)
    hit = walk(root, rest0)
    if hit:
        return hit, "fs"
    # The directory is gone: follow existing parents greedily, keep the rest as one dashed name.
    base, rest = root, rest0
    while rest:
        try:
            entries = subdirs(base)
        except OSError:
            break
        nxt = next((e for e in sorted(entries, key=len, reverse=True)
                    if rest.startswith("-" + path_slug(e) + "-")), None)
        if not nxt:
            break
        base, rest = f"{base}/{nxt}", rest[len(path_slug(nxt)) + 1:]
    if slug.startswith("-home-") and slug.count("-") >= 3 and not base.startswith("/home/"):
        user, _, tail = slug[len("-home-"):].partition("-")  # a remote host's /home/<user>/...
        return f"/home/{user}/{tail}", "guess"
    return (f"{base}/{rest.lstrip('-')}" if rest else (base or "/")), "guess"


def frontmatter_scalars(block: str) -> tuple[dict[str, str], bool]:
    """Top-level values of a memory file's frontmatter, each folded to one line: YAML block scalars
    (`key: >` / `key: |`), indented continuation lines and nested items join the key's value. The flag
    is False when some line fits none of those shapes."""
    parts: dict[str, list[str]] = {}
    ok, key = True, None
    for line in block.splitlines():
        kv = re.match(r"^([A-Za-z_][\w-]*):(?:[ \t]+(.*))?$", line)
        if kv:
            key, v = kv.group(1), (kv.group(2) or "").strip()
            parts[key] = [] if v == "" or re.fullmatch(r"[>|][+-]?\d*[+-]?", v) else [v]
        elif not line.strip() or line.startswith("#"):
            continue
        elif key is not None and (line[:1] in " \t" or line.startswith("- ")):
            parts[key].append(line.strip())
        else:
            ok = False
    return {k: str(_scalar(" ".join(v))) for k, v in parts.items()}, ok


def gate_trigger(f: Path) -> Optional[str]:
    """Trigger text when the file name or a frontmatter value says DO NOT READ UNLESS (spaces, `-` or
    `_` between the words). Fails closed: when the frontmatter is missing or does not parse, the phrase
    anywhere in the first 20 lines gates the file."""
    def trigger(m: re.Match, text: str) -> str:
        return m.group(1).strip().rstrip(".").strip('"').strip() or text

    stem = f.stem if " " in f.stem else re.sub(r"[-_]+", " ", f.stem)
    text = f.read_text(errors="replace")
    fm = FM.match(text)
    meta, ok = frontmatter_scalars(fm.group(1)) if fm else ({}, False)
    for value in (stem, meta.get("name", ""), meta.get("description", ""), *meta.values()):
        m = GATE.search(value)
        if m:
            return trigger(m, value)
    if not ok:  # one block, newlines kept, so a phrase wrapped across lines still matches
        head = "\n".join(text.splitlines()[:20])
        m = GATE.search(head)
        if m:
            return trigger(m, " ".join(m.group(0).split()))
    return None


def hub_slugs(cwds: list[str], known: Optional[dict[str, str]] = None) -> dict[str, str]:
    def base(c: str, depth: int) -> str:
        if c == fspath(HOME):
            return "home"
        parts = [p for p in c.split("/") if p][-depth:]
        return re.sub(r"[^a-z0-9]+", "-", "-".join(parts).lower()).strip("-") or "root"

    out = dict(known or {})
    pending = sorted(set(cwds) - out.keys())
    depth = 1
    while pending and depth < 8:
        names: dict[str, list[str]] = {}
        for c in pending:
            names.setdefault(base(c, depth), []).append(c)
        pending = []
        for name, cs in names.items():
            if len(cs) == 1 and name not in out.values():
                out[cs[0]] = name
            else:
                pending += cs
        depth += 1
    for c in pending:
        out[c] = path_slug(c).lower().strip("-")
    return out


def source_projects() -> list[dict]:
    """Non-excluded memory dirs: slug, cwd, hub slug, files (rel paths), gated files, sizes."""
    dirs = excluded_dirs()
    found = []
    for d in sorted(PROJECTS.glob("*/memory")):
        slug = d.parent.name
        cwd, how = slug_to_cwd(slug, d.parent)
        if memory_dir_excluded(slug, cwd, how, dirs):
            continue
        files, gated, chars = [], [], 0
        for f in sorted(d.glob("*.md")):
            if f.name == "MEMORY.md":
                continue
            rel = f"{slug}/memory/{f.name}"
            trig = gate_trigger(f)
            if trig:
                gated.append({"rel": rel, "trigger": trig})
                continue
            size = f.stat().st_size
            files.append({"rel": rel, "chars": size})
            chars += size
        if files or gated:
            found.append({"slug": slug, "cwd": cwd, "files": files, "gated": gated, "chars": chars})
    hubs = hub_slugs([p["cwd"] for p in found], persisted_hubs(project_page_scopes(load_pages())))
    for p in found:
        p["hub"] = hubs[p["cwd"]]
    return found


def copy_gated(projects: list[dict]) -> list[str]:
    """Gated memory files go into gated pages verbatim, without any model seeing them."""
    written = []
    used = {p.slug: p for p in load_pages().values()}
    for proj in projects:
        for g in proj["gated"]:
            src = PROJECTS / g["rel"]
            words = re.sub(r"[^a-z0-9]+", "-", g["trigger"].lower()).strip("-").split("-")
            base = "-".join(["gated", *words[:8]]).strip("-")
            owner = next((s for s, p in used.items() if g["rel"] in p.sources and p.gated), None)
            # Two gated files with the same trigger must not share a page: the base slug when free,
            # else one suffixed with a hash of the source path (stable across runs).
            digest = sha(g["rel"])
            slug = owner or next(s for s in (base, *(f"{base}-{digest[:n]}" for n in (6, 10, 40)))
                                 if s not in used and not (PAGES / f"{s}.md").exists())
            meta = {"title": f"Gated: {g['trigger'][:80]}", "summary": f"DO NOT READ UNLESS {g['trigger']}"[:SUMMARY_MAX],
                    "kind": "topic", "scope": [proj["cwd"]], "tags": ["gated"], "sources": [g["rel"]],
                    "updated": date.fromtimestamp(src.stat().st_mtime).isoformat(), "gated": g["trigger"]}
            text = (dump_frontmatter(meta) + "\nVerbatim copy of the gated memory file `" + g["rel"] +
                    "`, made by the wiki CLI without any model reading it.\n\n" + src.read_text(errors="replace"))
            f = PAGES / f"{slug}.md"
            if not f.exists() or f.read_text() != text:
                f.write_text(text)
                written.append(slug)
            used[slug] = Page(f, text)
    return written


def coverage(projects: Optional[list[dict]] = None) -> dict:
    projects = source_projects() if projects is None else projects
    pages = load_pages()
    referenced = {s for p in pages.values() for s in p.sources}
    allf = [f["rel"] for p in projects for f in p["files"]]
    gated = [g["rel"] for p in projects for g in p["gated"]]
    missing = [r for r in allf if r not in referenced]
    covered = len(allf) - len(missing)
    return {"files": len(allf), "covered": covered, "missing": missing,
            "pct": round(100 * covered / len(allf), 1) if allf else 100.0,
            "gated": len(gated), "gatedCovered": sum(1 for g in gated if g in referenced)}


# ---- import planning ---------------------------------------------------------------------------

def chunk(files: list[dict], cap: int) -> list[list[dict]]:
    total = sum(f["chars"] for f in files)
    n = max(1, -(-total // cap))
    target = total / n
    chunks, cur, size = [], [], 0
    for f in files:
        if cur and size + f["chars"] > target * 1.08 and len(chunks) < n - 1:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(f)
        size += f["chars"]
    return chunks + ([cur] if cur else [])


def make_batch(name: str, tier: str, parts: list[tuple[dict, list[dict]]], chain: str) -> dict:
    return {"name": name, "tier": tier, "chain": chain,
            "projects": [{"slug": p["slug"], "cwd": p["cwd"], "hub": p["hub"]} for p, _ in parts],
            "files": [f["rel"] for _, fs in parts for f in fs],
            "chars": sum(f["chars"] for _, fs in parts for f in fs)}


def make_plan(projects: list[dict], cap: int = BATCH_CHARS) -> list[dict]:
    """Global tier first (serial), then project chains (one per big project, chunks in order) and packs
    of small projects. Packs are filled in slug order so related projects share a run."""
    with_files = [p for p in projects if p["files"]]
    by_cwd = {p["cwd"]: p for p in with_files}
    plan: list[dict] = []
    g = 0
    small_global = []
    for cwd in GLOBAL_TIER:
        p = by_cwd.get(cwd)
        if not p:
            continue
        if p["chars"] < cap * 0.4:
            small_global.append(p)
            continue
        for i, fs in enumerate(chunk(p["files"], cap), 1):
            g += 1
            plan.append(make_batch(f"g{g:02d}-{p['hub']}-{i}", "global", [(p, fs)], "global"))
    if small_global:
        g += 1
        plan.append(make_batch(f"g{g:02d}-global-pack", "global", [(p, p["files"]) for p in small_global], "global"))
    rest = [p for p in with_files if p["cwd"] not in GLOBAL_TIER]
    big = sorted((p for p in rest if p["chars"] >= cap * 0.5), key=lambda p: -p["chars"])
    for p in big:
        for i, fs in enumerate(chunk(p["files"], cap), 1):
            plan.append(make_batch(f"p-{p['hub']}-{i}", "project", [(p, fs)], p["hub"]))
    packs, cur, size = [], [], 0
    for p in sorted((p for p in rest if p["chars"] < cap * 0.5), key=lambda p: p["slug"]):
        if cur and size + p["chars"] > cap:
            packs.append(cur)
            cur, size = [], 0
        cur.append(p)
        size += p["chars"]
    if cur:
        packs.append(cur)
    for i, members in enumerate(packs, 1):
        name = f"pack-{i:02d}"
        plan.append(make_batch(name, "project", [(p, p["files"]) for p in members], name))
    return plan


def find_project(projects: list[dict], cwd: str) -> dict:
    p = next((p for p in projects if p["slug"] == path_slug(cwd) or p["cwd"] == cwd), None)
    if p is None:
        raise Usage(f"no importable memory for {cwd} (slug {path_slug(cwd)}): none, or excluded")
    return p


def project_plan(projects: list[dict], cwd: str) -> list[dict]:
    """`--project`: that project's files only, under their own batch names (`proj-<hub>-N`), never the
    stored plan's packs, which mix in other projects."""
    p = find_project(projects, cwd)
    return [make_batch(f"proj-{p['hub']}-{i}", "global", [(p, fs)], f"proj-{p['hub']}")
            for i, fs in enumerate(chunk(p["files"], BATCH_CHARS), 1) if fs]


def source_rel(path: str) -> str:
    """A memory file argument as `<slug>/memory/<file>.md`: relative to the projects root, or absolute."""
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        return norm_source(path)
    root, real = fspath(os.path.realpath(PROJECTS)), fspath(os.path.realpath(p))
    if not real.startswith(root + "/"):
        raise Usage(f"{path} is not under {PROJECTS}")
    return real[len(root) + 1:]


def ingested() -> dict[str, dict]:
    """The ingestion ledger, `state/ingested.json`: source rel path -> {sha256 of its content as staged,
    staged_at}."""
    f = STATE / "ingested.json"
    return json.loads(f.read_text()) if f.exists() else {}


def note_ingested(hashes: dict[str, str], when: float) -> None:
    """Record that the wiki took in these contents (rel -> sha256). Atomic (temp file + rename); callers
    hold the import lock, and INTEGRATE inside an import."""
    STATE.mkdir(parents=True, exist_ok=True)
    data = {**ingested(), **{r: {"sha256": h, "staged_at": when} for r, h in hashes.items()}}
    tmp = STATE / f"ingested.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, STATE / "ingested.json")


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stale_sources(p: dict, record: bool = False) -> list[str]:
    """--refresh-project: the project's files the wiki does not hold as they are now. A file is stale when
    no page lists it, or when its content differs from what the ledger says was ingested. A file the
    ledger lacks (imported before the ledger existed) falls back to mtime against the last non-refresh
    commit that changed how often its path appears in pages (a refresh that failed may have committed
    partway, so its commits never count); with `record` (a real run, under the import lock) the
    ones that check finds current go into the ledger, so the fallback decides each file once."""
    ledger, referenced = ingested(), referenced_sources()
    out, fresh = [], {}
    for f in p["files"]:
        rel = f["rel"]
        if rel not in referenced:
            out.append(rel)
            continue
        digest = file_sha256(PROJECTS / rel)  # before the mtime check: an edit after it reads as stale
        if rel in ledger:
            if digest != ledger[rel]["sha256"]:
                out.append(rel)
            continue
        r = git("log", "-1", "--format=%ct", "--invert-grep", "--grep=^import refresh-", f"-S{rel}",
                "--", "pages/", check=False) if (WIKI / ".git").exists() else None
        seen = int(r.stdout.strip() or 0) if r and r.returncode == 0 else 0
        if (PROJECTS / rel).stat().st_mtime > seen:
            out.append(rel)
        else:
            fresh[rel] = digest
    if record and fresh:
        note_ingested(fresh, time.time())
    return out


def refresh_plan(projects: list[dict], rels: list[str]) -> list[dict]:
    """`--refresh`/`--refresh-project`: the given non-gated files, per project, as batches
    `refresh-<YYYYMMDD-HHMMSS>-<rand>-N` (unique per run, so a later run never finds them done) whose
    prompt says the files supersede the pages."""
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    want = set(rels)
    parts = [(p, [f for f in p["files"] if f["rel"] in want]) for p in projects]
    batches, n = [], 0
    for p, fs in parts:
        for piece in chunk(fs, BATCH_CHARS) if fs else []:
            n += 1
            name = f"refresh-{stamp}-{n}"
            batches.append({**make_batch(name, "refresh", [(p, piece)], name), "refresh": True})
    return batches


def refresh_targets(args, projects: list[dict], save: bool = False) -> tuple[list[str], list[str]]:
    """(files to refresh with a model, gated files among them). Paths that are not importable memory
    files (missing, MEMORY.md, excluded) are a usage error. `--refresh-all` takes every project's
    stale files: `projects` already leaves out excluded projects and gated files."""
    if args.refresh_all:
        return [r for p in projects for r in stale_sources(p, record=save)], []
    if args.refresh_project:
        return stale_sources(find_project(projects, resolve_cwd(args.refresh_project)), record=save), []
    files = {f["rel"] for p in projects for f in p["files"]}
    gated = {g["rel"] for p in projects for g in p["gated"]}
    rels = list(dict.fromkeys(source_rel(x) for x in args.refresh))
    bad = [r for r in rels if r not in files and r not in gated]
    if bad:
        raise Usage("not importable memory files (missing, MEMORY.md, or excluded): " + ", ".join(bad))
    return [r for r in rels if r in files], [r for r in rels if r in gated]


def revalidate(batch: dict, projects: list[dict]) -> tuple[dict, list[str]]:
    """A stored plan can predate exclude.txt or gating changes. Keep only files that are still non-gated
    memory of a non-excluded project (gated ones go to copy_gated instead) and recount the batch."""
    live = {f["rel"]: f["chars"] for p in projects for f in p["files"]}
    by_slug = {p["slug"]: p for p in projects}
    files = [r for r in batch["files"] if r in live]
    dropped = [r for r in batch["files"] if r not in live]
    return ({**batch, "files": files, "chars": sum(live[r] for r in files),
             "projects": [{**p, "hub": by_slug[p["slug"]]["hub"]} for p in batch["projects"] if p["slug"] in by_slug]}, dropped)


def referenced_sources() -> set[str]:
    return {s for p in load_pages().values() for s in p.sources}


def batch_committed(name: str, subjects: set[str]) -> bool:
    """A commit `import <name>` or `import <name>-retry` exists, clean or `(partial, …)`."""
    names = (f"import {name}", f"import {name}-retry")
    return any(s in names or s.startswith(tuple(n + " (" for n in names)) for s in subjects)


def batch_state(batch: dict, subjects: set[str], referenced: set[str]) -> tuple[str, list[str]]:
    """(state, files to run). `done` needs both a commit for the batch and every one of its (non-gated)
    files listed in some page's `sources` now; the commit subject alone is only a hint. A batch that
    never committed runs whole (`todo`). A committed batch with files no page lists any more (undone,
    a run that exited 0 without writing pages, a failed run) runs again for those files only (`redo`)."""
    if not batch["files"]:
        return "done", []
    if batch.get("refresh"):  # named for this run (refresh_plan), so never run before
        return "todo", list(batch["files"])
    if not batch_committed(batch["name"], subjects):
        return "todo", list(batch["files"])
    left = [r for r in batch["files"] if r not in referenced]
    return ("redo", left) if left else ("done", [])


def plan_text(plan: list[dict], states: dict[str, tuple[str, list[str]]]) -> str:
    lines = [f"{len(plan)} batches, {sum(b['chars'] for b in plan) // 1024} KB, "
             f"{sum(len(b['files']) for b in plan)} files"]
    for b in plan:
        state, files = states[b["name"]]
        mark = f"redo {len(files)}/{len(b['files'])}" if state == "redo" else state
        lines.append(f"  {mark:<11} {b['tier']:<7} {b['name']:<28} {len(b['files']):>4} files "
                     f"{b['chars'] // 1024:>4} KB  " + ", ".join(p["hub"] for p in b["projects"]))
    todo = sum(b["chars"] if states[b["name"]][0] != "redo" else 0 for b in plan if states[b["name"]][0] != "done")
    if todo:
        lines.append(estimate_text(todo))
    return "\n".join(lines)


# Measured on one import of 1,583 memory files (4.2 MB) with an Opus-class model: 115 M tokens went
# through the model, 93% of them cached re-reads of the same context, for $63 at list prices.
TOKENS_PER_MB, USD_PER_MB = 27_000_000, 15.0


def estimate_text(chars: int) -> str:
    mb = chars / 1_000_000
    tokens = mb * TOKENS_PER_MB
    amount = f"{tokens / 1e6:.1f} M" if tokens >= 1e6 else f"{max(1, round(tokens / 1e3))} K"
    return (f"estimate for the {max(1, chars // 1024)} KB still to do: about {amount} tokens through "
            f"the model (mostly cached re-reads), about ${mb * USD_PER_MB:.2f} at Opus-class list prices; a smaller "
            "model costs a fraction, and a subscription runner draws on its quota instead")


# ---- model runs --------------------------------------------------------------------------------

INTEGRATE = threading.Lock()
# A provider quota or rate limit ends a failed run with an error line from omp such as
# `429 {"type":"error","error":{"type":"rate_limit_error",...}} retry-after-ms=2068000`. Only the log's
# last lines count, and only in these shapes, so a quoted 429 in model output does not stop imports.
LIMIT_LINE = re.compile(r'(?i)^(?:(?:api )?error:?\s*)?(?:(?:unexpected status )?(?:402|429)\b|usage limit\b'
                        r"|you(?:'ve| have) hit your (?:usage )?limit\b)"
                        r'|"status(?:Code)?"\s*:\s*(?:402|429)\b|"type"\s*:\s*"rate_limit_error"')
RETRY_AFTER = re.compile(r"(?i)retry-after(-ms)?\W{0,3}(\d+)")
LIMIT = threading.Event()
START = threading.Lock()  # held from the stop check through a model spawn, and while a limit is published
_LIMIT_AT: list[float] = []
_STOPPED: list[str] = []  # set by SIGTERM: start no more runs; running ones finish and get redacted


def stop_on_sigterm(signum, frame) -> None:
    """A caller's timeout (the nightly dream) sends SIGTERM to the process group: the model runs
    end, `run_model` still redacts their logs and sessions, and no new run starts."""
    _STOPPED.append("stopped by SIGTERM")
    LIMIT.set()


def check_limit(rc: int, log_file: Path) -> bool:
    """True (and LIMIT set) when a failed run ended on a provider 402/429; notes its retry-after.
    Callers hold START, so no run is spawned between the error and the stop."""
    if rc == 0 or not log_file.exists():
        return False
    tail = [line.strip() for line in log_file.read_text(errors="replace")[-20_000:].splitlines() if line.strip()]
    hits = [line for line in tail[-20:] if LIMIT_LINE.search(line)]
    if not hits:
        return False
    waits = [int(m.group(2)) / (1000 if m.group(1) else 1) for line in hits for m in RETRY_AFTER.finditer(line)]
    if waits:
        _LIMIT_AT.append(time.time() + waits[-1])
    LIMIT.set()
    return True


def limit_text() -> str:
    if _STOPPED:
        return "stopped on request (SIGTERM)"
    if not _LIMIT_AT:
        return "provider limit: retry later"
    return f"provider limit: retry after {datetime.fromtimestamp(max(_LIMIT_AT)):%H:%M}"


def render(template: str, **values: str) -> str:
    text = (CODE / "prompts" / template).read_text()
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def schema_text() -> str:
    f = WIKI / "SCHEMA.md"
    return (f if f.exists() else CODE / "schema.md").read_text().strip()


def prepare_work(name: str, inbox_files: list[str] = ()) -> tuple[Path, dict[str, str]]:
    """Scratch working copy: every non-gated page, the schema, the index, and the chosen inbox notes.
    Returns the work dir and the base hashes used for the three-way integration."""
    work = STATE / "work" / name
    if work.exists():
        shutil.rmtree(work)
    (work / "wiki/pages").mkdir(parents=True)
    (work / "wiki/inbox").mkdir()
    base = {}
    visible = {}
    for s, p in load_pages().items():
        if p.gated:
            continue
        (work / "wiki/pages" / p.path.name).write_text(p.text)
        base[s] = sha(p.text)
        visible[s] = p
    for n in inbox_files:
        shutil.copy(INBOX / n, work / "wiki/inbox" / n)
    shutil.copy(WIKI / "SCHEMA.md", work / "wiki/SCHEMA.md")
    shutil.copy(WIKI / "index.md", work / "wiki/index.md")
    write_fact_baseline(work, visible, {n: (work / "wiki/inbox" / n).read_text(errors="replace") for n in inbox_files})
    return work, base


def _spellings(p: Path) -> list[str]:
    """A path as written, with its parent resolved (a symlink itself), and fully resolved (its target)."""
    a = os.path.abspath(os.path.expanduser(str(p)))
    return list(dict.fromkeys([a, os.path.join(os.path.realpath(os.path.dirname(a)), os.path.basename(a)),
                               os.path.realpath(a)]))


def _ancestors(path: str) -> list[str]:
    out, d = [], os.path.dirname(path)
    while d not in ("", "/"):
        out.append(d)
        d = os.path.dirname(d)
    return out


def protected_paths() -> tuple[list[Path], list[Path]]:
    """(directories, files) a model run must not write: the live wiki (the CLI integrates and commits;
    the model edits only its scratch copy under the state dir), this CLI's code and config, and the
    instructions, skills and settings agent sessions load. Memory dirs are handled apart: see below."""
    claude, omp, codex = HOME / ".claude", HOME / ".omp/agent", HOME / ".codex"
    dirs = [WIKI, CODE, CONFIG, claude / "skills", claude / "agents", claude / "commands", claude / "hooks",
            omp / "skills", omp / "rules", omp / "agents", omp / "commands", omp / "extensions", codex / "skills"]
    files = [claude / "CLAUDE.md", claude / "settings.json", claude / "settings.local.json",
             omp / "AGENTS.md", codex / "AGENTS.md", codex / "config.toml", EXCLUDE_FILE]
    return dirs, files


def memory_dirs() -> list[Path]:
    return [d for root in dict.fromkeys((PROJECTS, HOME / ".claude/projects")) if root.is_dir()
            for d in root.glob("*/memory")]


def sandbox_profile() -> str:
    """macOS Seatbelt profile for model runs, which have every tool approved: everything is allowed
    except writes to `protected_paths()` and to any `<project>/memory` dir under the memory root (the
    runner may still write its own transcripts beside them).
    Every protected path is denied under each spelling (as written, symlink itself, symlink target),
    and each of their ancestor dirs is denied as a literal, so `~/.claude` cannot be renamed away,
    edited and moved back; files inside those ancestors stay writable."""
    subpaths, literals = protected_paths()
    roots = list(dict.fromkeys(s for p in (PROJECTS, HOME / ".claude/projects") for s in _spellings(p)))
    subs = list(dict.fromkeys(s for p in subpaths for s in _spellings(p)))
    lits = list(dict.fromkeys(s for p in [*literals, *map(Path, roots)] for s in _spellings(p)))
    state = os.path.realpath(STATE)
    ancestors = [a for a in dict.fromkeys(sp for s in subs + lits for a in _ancestors(s) for sp in _spellings(Path(a)))
                 if a not in lits and a != state and not a.startswith(state + "/")]
    rules = [f"(subpath {json.dumps(s)})" for s in subs] + [f"(literal {json.dumps(s)})" for s in lits + ancestors]
    # <root>/<project>/memory and everything in it; a runner's transcripts beside it stay writable
    rules += [f'(regex #"^{re.escape(r)}/[^/]+/memory(/.*)?$")' for r in roots]
    for d in memory_dirs():  # an existing project cannot be moved away and back, nor reached through a symlink
        rules += [f"(literal {json.dumps(sp)})" for sp in _spellings(d.parent)]
        if os.path.realpath(d) != str(d):
            rules.append(f"(subpath {json.dumps(os.path.realpath(d))})")
    return "(version 1)\n(allow default)\n(deny file-write*\n  " + "\n  ".join(rules) + ")\n"


def bwrap_args() -> list[str]:
    """Linux: bubblewrap with the whole filesystem writable except the protected paths, bound read-only."""
    dirs, files = protected_paths()
    memory = memory_dirs()
    args = ["--dev-bind", "/", "/"]
    for p in dict.fromkeys(os.path.realpath(x) for x in [*dirs, *files, *memory] if x.exists()):
        args += ["--ro-bind", p, p]
    state = os.path.realpath(STATE)  # the scratch copies live here and stay writable even under a protected dir
    return [*args, "--bind", state, state]


def sandbox_prefix() -> list[str]:
    """The sandbox a model run starts under: `sandbox-exec` on macOS, `bwrap` on Linux. Without one the
    run refuses to start; WIKI_SANDBOX=0 runs it unprotected."""
    if os.environ.get("WIKI_SANDBOX", "1") == "0":
        return []
    state = fspath(os.path.realpath(STATE))
    for p in (*protected_paths()[0], *memory_dirs()):
        real = fspath(os.path.realpath(p))
        if state == real or state.startswith(real + "/") or real.startswith(state + "/"):
            raise RuntimeError(f"WIKI_STATE ({state}) overlaps the protected path {real}: the scratch copies "
                               "would make it writable. Keep the state dir apart from the wiki, the memory "
                               "folders and this CLI's code")
    if sys.platform == "darwin":
        exe = shutil.which("sandbox-exec")
        if exe:
            return [exe, "-p", sandbox_profile()]
    else:
        exe = shutil.which("bwrap")
        if exe:
            return [exe, *bwrap_args()]
    if IS_WIN:
        raise RuntimeError("Windows has no sandbox this CLI can start a model run in. Set WIKI_SANDBOX=0 "
                           "(`wiki config set WIKI_SANDBOX 0`) to run model passes without one: the run still works "
                           "on a scratch copy and only the CLI writes the live wiki, but the runner itself can "
                           "reach every file your user account can")
    raise RuntimeError("no sandbox found (sandbox-exec on macOS, bubblewrap on Linux): model runs are sandboxed; "
                       "install it, or set WIKI_SANDBOX=0 to run them without")


def redact_run(cwd: Path, t0: float, extra: list[Path] = ()) -> list[str]:
    """Logs, reports and the run's omp sessions stay on disk: redact them like wiki pages. A session
    belongs to the run when it changed since t0 and its header names the run's cwd."""
    paths = list(extra)
    where = os.path.realpath(cwd)
    for j in (STATE / "sessions").glob("*.jsonl"):
        try:
            if j.stat().st_mtime < t0:
                continue
        except OSError:
            continue
        hdr = session_header(j)[0]
        if not hdr or os.path.realpath(hdr) != where:
            continue
        paths.append(j)
        side = j.with_suffix("")  # subagent transcripts and tool logs
        if side.is_dir():
            paths += [f for f in side.rglob("*") if f.is_file()]
    return [str(p) for p in paths if plain_file(p) and redact_file(p)]


def cmd_redact_since(args) -> int:
    """`wiki _redact-since <epoch>`: the fallback after a forced kill skipped `redact_run`. Redacts
    every log and session file under the state dir changed since then."""
    since = float(args.since)
    hits = [str(f) for d in (STATE / "logs", STATE / "sessions") if d.is_dir() for f in d.rglob("*")
            if f.is_file() and f.stat().st_mtime >= since and redact_file(f)]
    out(args, {"redacted": hits}, f"redacted {len(hits)} file(s)")
    return 0


def seconds(spec: str) -> int:
    """`50m`, `2h`, `900s` or a bare number of seconds."""
    m = re.fullmatch(r"\s*(\d+)\s*([smh]?)\s*", spec)
    if not m:
        raise Usage(f"bad duration {spec!r}: use 900s, 50m or 2h")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


WIN_PROMPT_MAX = 20_000  # Windows caps a whole command line at 32,767 characters


CMD_META = re.compile(r'[%^&|<>"!\r\n]')  # what cmd.exe re-reads in a .cmd script's arguments


def is_cmd_script(name: str) -> bool:
    """Windows: is this program an npm-style .cmd/.bat script, which only cmd.exe can start?"""
    return IS_WIN and (shutil.which(name) or name).lower().endswith((".cmd", ".bat"))


def native_argv(cmd: list[str]) -> list[str]:
    """The runner as a program Windows can start with this argv: its resolved path. A .cmd script (npm's
    shims for claude and codex) runs through cmd.exe, which re-reads quotes, %, & and newlines, so it only
    gets shell-safe paths and arguments; run_model sends the prompt in a file."""
    if not IS_WIN:
        return cmd
    exe = shutil.which(cmd[0]) or cmd[0]
    if exe.lower().endswith((".cmd", ".bat")) and (CMD_META.search(exe) or any(CMD_META.search(a) for a in cmd[1:])):
        raise Usage(f"{exe} is a .cmd script, and cmd.exe would re-read these arguments (quotes, %, &, newlines); "
                    "install the runner's native .exe, or set WIKI_RUNNER_CMD to an .exe command line")
    return [exe, *cmd[1:]]


def runner_bin() -> str:
    """The program the configured runner starts."""
    if RUNNER == "omp":
        return split_command(os.environ.get("WIKI_OMP", "omp"))[0]
    if RUNNER == "custom" and RUNNER_CMD:
        return RUNNER_CMD[0]
    return RUNNER


def runner_command(prompt: str, cwd: Path, max_time: str, model_name: str = "") -> list[str]:
    """The headless agent command for one model run; it must be free to edit files under cwd."""
    model = ["--model", model_name] if model_name else []
    if RUNNER == "claude":
        return native_argv(["claude", "-p", prompt, "--dangerously-skip-permissions", *model])
    if RUNNER == "codex":
        return native_argv(["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check",
                            "-C", str(cwd), *model, prompt])
    if RUNNER == "omp":
        return native_argv([*split_command(os.environ.get("WIKI_OMP", "omp")), "-p", *model, "--thinking", THINKING,
                            "--approval-mode", "yolo", "--session-dir", str(STATE / "sessions"), "--cwd", str(cwd),
                            "--max-time", max_time, prompt])
    if RUNNER == "custom" and RUNNER_CMD:
        return native_argv([a.replace("{prompt}", prompt).replace("{cwd}", str(cwd)).replace("{model}", model_name)
                            for a in RUNNER_CMD])
    raise Usage("no model runner: install Claude Code, Codex or omp, or set WIKI_RUNNER=claude|codex|omp, or "
                "WIKI_RUNNER_CMD to a command with {prompt}, {cwd} and {model}")


def label(model_name: str) -> str:
    return RUNNER + (f"/{model_name}" if model_name else "")


def run_label(kind: str) -> str:
    return label(PASS_MODELS[kind][0])


EVAL_MODEL = os.environ.get("WIKI_EVAL_MODEL", "")  # notes-audit --judge, recall-eval questions; empty: the runner's default


def ask_model(prompt: str, model: str = "", timeout: int = 300) -> Optional[str]:
    """One short text answer from the runner, with no tools and no saved session (notes-audit --judge and
    recall-eval's questions). None when the run fails."""
    if not writer_host():
        raise Usage("WIKI_NOTES_ONLY=1: omit --judge or use recall-eval --no-generate on this host")
    flag = ["--model", model] if model else []
    with tempfile.TemporaryDirectory(prefix="wiki-ask-") as tmp:
        last = os.path.join(tmp, "answer.txt")
        if RUNNER == "claude":
            cmd = ["claude", "-p", prompt, *flag, "--tools", "", "--strict-mcp-config", "--no-session-persistence"]
        elif RUNNER == "codex":
            cmd = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only", "-C", tmp,
                   "--disable", "hooks", "--disable", "shell_tool", "--disable", "unified_exec",
                   "-c", 'web_search="disabled"',
                   *flag, "--output-last-message", last, prompt]
        elif RUNNER == "omp":
            cmd = [*split_command(os.environ.get("WIKI_OMP", "omp")), "-p", "--no-session", "--no-tools",
                   "--no-extensions", "--no-skills", *flag, "--thinking", "low", prompt]
        elif RUNNER == "custom" and RUNNER_CMD:
            cmd = [a.replace("{prompt}", prompt).replace("{cwd}", tmp).replace("{model}", model) for a in RUNNER_CMD]
        else:
            return None
        try:
            r = subprocess.run(native_argv(cmd), capture_output=True, text=True, timeout=timeout, cwd=tmp,
                               stdin=subprocess.DEVNULL)
        except (OSError, UnicodeError, subprocess.TimeoutExpired, Usage):
            return None
        if r.returncode != 0:
            return None
        if RUNNER == "codex":
            try:
                return Path(last).read_text().strip() or None
            except OSError:
                return None
        return r.stdout.strip() or None


# A run that ended on the provider rather than on the work: auth, plan or rate limit, overload. The next
# model in the chain takes over. Same rule as LIMIT_LINE: the log's last lines, in these shapes only.
PROVIDER_FAIL = re.compile(r'(?i)^(?:(?:api )?error:?\s*)?(?:unexpected status )?(?:401|403|529)\b'
                           r'|"status(?:Code)?"\s*:\s*(?:401|403|529)\b'
                           r'|"type"\s*:\s*"(?:overloaded|authentication)_error"')


def provider_failed(log_file: Path) -> bool:
    try:
        text = log_file.read_text(errors="replace")[-20_000:]
    except OSError:
        return False
    return any(LIMIT_LINE.search(line) or PROVIDER_FAIL.search(line)
               for line in [x.strip() for x in text.splitlines() if x.strip()][-20:])


MODEL_USED: dict[str, str] = {}  # log file -> runner/model whose run it holds, for the log.md entry


def model_used(log_file: Path) -> str:
    return MODEL_USED.get(str(log_file), RUNNER)


# A model run starts in its own process group, so a timeout stops the runner and every child it started.
OWN_GROUP = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}


def stop_group(proc: subprocess.Popen, hard: bool) -> None:
    """Stop a run's process tree: SIGTERM then SIGKILL to its group on POSIX, taskkill /T on Windows."""
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", *(["/F"] if hard else [])], capture_output=True)
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL if hard else signal.SIGTERM)


def run_model(prompt: str, cwd: Path, log_file: Path, max_time: str, extra: list[Path] = (),
              stoppable: bool = False, kind: str = "import") -> tuple[Optional[int], float]:
    """Run the model runner to completion; (exit code, seconds). With a fallback chain in the pass's model
    setting, a run that fails on the provider goes to the next model; each failed
    attempt's log is kept beside `log_file` as `<name>.<model>.log`, `log_file` holds the last attempt, and
    `model_used(log_file)` names its runner and model. A stoppable run checks LIMIT under START right before
    each spawn and returns (None, 0) without starting when a provider limit came in. A run past max_time is
    stopped and counts as failed (exit 124)."""
    limit = seconds(max_time)  # a bad value fails here, before anything starts
    models = PASS_MODELS[kind]
    prefix = (["caffeinate", "-i"] if shutil.which("caffeinate") else []) + sandbox_prefix()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    (STATE / "sessions").mkdir(parents=True, exist_ok=True)
    kept: list[Path] = []
    t0 = time.time()
    rc: Optional[int] = None
    prompt_file = None
    try:
        # CreateProcess counts UTF-16 code units after quoting. A .cmd shim also re-parses its arguments.
        if IS_WIN and (is_cmd_script(runner_bin()) or len(prompt) > WIN_PROMPT_MAX or
                       (len(prompt) > WIN_PROMPT_MAX // 2 and
                        len(subprocess.list2cmdline([prompt]).encode("utf-16-le")) > 2 * WIN_PROMPT_MAX)):
            with tempfile.NamedTemporaryFile("w", dir=cwd, suffix=".md", encoding="utf-8", newline="\n", delete=False) as fh:
                prompt_file = Path(fh.name)
                fh.write(prompt)
            prompt = f"Read the whole file {prompt_file.name} in the working directory first, then do exactly what it says."
        for i, model in enumerate(models):
            cmd = prefix + runner_command(prompt, cwd, max_time, model)
            with START if stoppable else contextlib.nullcontext():  # released once spawned, not when done
                if stoppable and LIMIT.is_set():
                    return None, 0.0
                fh = log_file.open("w")
                try:
                    proc = subprocess.Popen(cmd, cwd=cwd, stdout=fh, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, **OWN_GROUP)
                except FileNotFoundError as exc:  # the runner's CLI is not installed
                    fh.write(f"cannot run {cmd[0]}: {exc}\n")
                    proc = None
                except BaseException:
                    fh.close()
                    raise
            with fh:
                if proc is None:
                    rc = 127
                else:
                    try:
                        rc = proc.wait(timeout=limit + 120)  # omp enforces max_time itself; this is the backstop
                    except subprocess.TimeoutExpired:
                        stop_group(proc, hard=False)
                        try:
                            proc.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            pass
                        stop_group(proc, hard=True)  # children that ignored the first stop go too
                        proc.wait()
                        fh.write(f"\nwiki: stopped after {max_time}\n")
                        rc = 124
            MODEL_USED[str(log_file)] = label(model)
            if rc == 0 or i == len(models) - 1 or not provider_failed(log_file):
                return rc, time.time() - t0
            moved = log_file.with_name(f"{log_file.stem}.{re.sub(r'[^A-Za-z0-9.-]+', '-', model)}{log_file.suffix}")
            log_file.replace(moved)
            kept.append(moved)
            print(f"[{datetime.now():%H:%M}] {label(model)} failed on the provider (exit {rc}, log {moved}); "
                  f"trying {models[i + 1]}", file=sys.stderr, flush=True)
        return rc, time.time() - t0
    finally:
        try:
            if prompt_file is not None:
                prompt_file.unlink(missing_ok=True)
        finally:
            redact_run(cwd, t0 - 1, [log_file, *kept, *extra])


def plain_file(path: Path) -> bool:
    return not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1


def scratch_links(root: Path):
    """Links left by a model are not safe to read or promote."""
    for d, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            p = Path(d) / name
            try:
                st = p.lstat()
            except OSError:
                continue
            if p.is_symlink() or (not p.is_dir() and st.st_nlink > 1):
                yield p


def drop_links(root: Path) -> None:
    for p in scratch_links(root):
        p.unlink()


def dependency_units(paths, links) -> list[set[str]]:
    """Connect mutations that carry the same fact; leave disjoint changes independent."""
    known = set(paths)
    units = []
    for link in links:
        members = known.intersection(link)
        if not members:
            continue
        rest = []
        for unit in units:
            if members & unit:
                members.update(unit)
            else:
                rest.append(unit)
        rest.append(members)
        units = rest
    covered = {p for unit in units for p in unit}
    return [*units, *({p} for p in sorted(known - covered))]


def done_dependencies(note: dict) -> set[str]:
    if note["kind"] is not NoteKind.DONE:
        return set()
    first = note["body"].split("\n", 1)[0]
    if match := re.match(r"The open item `[a-f0-9]{8}` from wiki://([a-z0-9-]+)\b", first):
        return {f"pages/{match[1]}.md"}
    if match := re.match(r"The open item `[a-f0-9]{8}` from the note note/([^/\s]+\.md)\b", first):
        return {f"inbox/{match[1]}"}
    return set()


def validate_acknowledgements(requested: list[dict], accepted: dict[str, Page], writes: dict[str, Page],
                              deleted: set[str], inbox_changes: Optional[dict[str, Optional[dict]]] = None,
                              eligible: Optional[dict[str, set[str]]] = None) -> dict[str, set[str]]:
    """Require provenance on the effective target, or prove a done receipt closed its item."""
    cited = {}
    for p in accepted.values():
        for source in p.sources:
            if source.startswith("note/"):
                cited.setdefault(source, set()).add(p.slug)
    done = {}
    inbox_changes = inbox_changes or {}
    closures = []
    for n in requested:
        if n["kind"] is NoteKind.DONE:
            closures.append(n)
            continue
        pages = cited.get(f"note/{n['file']}", set())
        if eligible is not None:
            pages = pages & eligible[n["file"]]
        if n["kind"] is NoteKind.PAGE:
            pages = pages.intersection((n["page"],)) if isinstance(n["page"], str) else set()
        safe = {slug for slug in pages if accepted[slug].gated == (n["gated"] or "")}
        if safe:
            done[n["file"]] = {f"pages/{slug}.md" for slug in safe}
    if closures:
        projected = committed_pages()
        projected.update(writes)
        page_items = [item for slug, p in projected.items() if slug not in deleted and not p.gated
                      for item in pend_page_items(p)]
        open_ids = {item["id"] for item in page_items}
        pending = {n["file"]: n for n in closure_inbox_notes()}
        pending.update(inbox_changes)
        for n in pending.values():
            if n and n["kind"] is not NoteKind.DONE and not n["gated"] and n["file"] not in done:
                open_ids.update(item["id"] for item in pend_note_items(n))
        for n in closures:
            if note_done_id(n["body"]) in open_ids:
                continue
            # Folding an inbox task can change its ID (IDs also encode the source).
            item = re.search(r"^Item: (.+)$", n["body"], re.M)
            if item and any(p["text"] == item[1] for p in page_items):
                continue
            done[n["file"]] = done_dependencies(n)
            if not done[n["file"]]:  # Older receipts may not name their source in the canonical form.
                done[n["file"]] = {*(f"pages/{slug}.md" for slug in writes.keys() | deleted),
                                   *(f"inbox/{name}" for name in done if name != n["file"])}
    return done


def proof_digest(page: Page) -> str:
    return sha(json.dumps([page.title, page.summary, page.body], ensure_ascii=False))


def quotes_fact(page: Page, fact: str) -> bool:
    def lines(text):
        return [" ".join(line.split()).removeprefix("- ") for line in text.splitlines() if line.strip()]

    needle, body = lines(fact), lines(page.body)
    return bool(needle) and any(body[i:i + len(needle)] == needle for i in range(len(body) - len(needle) + 1))


def ack_proofs(consumed: dict[str, set[str]], pages: dict[str, Page]) -> dict[str, dict[str, str]]:
    return {name: {path: proof_digest(pages[Path(path).stem]) for path in related
                   if path.startswith("pages/") and Path(path).stem in pages}
            for name, related in consumed.items()}


def empty_integration() -> dict:
    return {key: [] for key in ("added", "updated", "deleted", "conflicts", "conflictNotes", "notes", "inboxDone")}


class PromotionRejected(RuntimeError):
    pass


def merge_destinations(data: object) -> dict[str, str]:
    if not isinstance(data, dict) or any(not isinstance(s, str) or not SLUG_OK.fullmatch(s)
                                         for pair in data.items() for s in pair):
        raise PromotionRejected("invalid page merge destinations")
    return data


def parse_page_redirects(raw: Optional[bytes]) -> dict[str, str]:
    if raw is None:
        return {}
    try:
        return merge_destinations(json.loads(raw))
    except (ValueError, PromotionRejected) as exc:
        raise PromotionRejected(f"invalid committed {PAGE_REDIRECTS}") from exc


def committed_page_redirects(ref: str = "HEAD") -> dict[str, str]:
    return parse_page_redirects(git_bytes("show", f"{ref}:{PAGE_REDIRECTS}"))


def prepare_page_redirects(destinations: dict[str, str]) -> str:
    path = WIKI / PAGE_REDIRECTS
    status = git("status", "--porcelain", "--ignored=matching", "--", PAGE_REDIRECTS).stdout
    if (status or path.is_symlink() or (path.exists() and not plain_file(path))
            or git("check-ignore", "-q", "--", PAGE_REDIRECTS, check=False).returncode != 1):
        raise PromotionRejected(f"cannot update {PAGE_REDIRECTS}: uncommitted, ignored, or not a regular file")
    return json.dumps({**committed_page_redirects(), **destinations}, indent=2, sort_keys=True) + "\n"


def retarget_fold_notes(work: Path, notes: list[dict], visible: dict[str, str]) -> list[dict]:
    if not any(n["kind"] is NoteKind.PAGE and n["page"] not in visible for n in notes if isinstance(n["page"], str)):
        return notes
    redirects = committed_page_redirects()
    resolved = []
    for n in notes:
        slug = old = n["page"]
        if n["kind"] is NoteKind.PAGE and isinstance(slug, str):
            seen = set()
            while slug in redirects and slug not in visible and slug not in seen:
                existing = PAGES / f"{slug}.md"
                if existing.exists() or existing.is_symlink():
                    break  # a live page wins, even when it is gated or held back from this run
                seen.add(slug)
                slug = redirects[slug]
            if slug != old and slug in visible:
                path = work / "wiki/inbox" / n["file"]
                meta, body, _ = parse_frontmatter(path.read_text(errors="replace"))
                path.write_text(dump_frontmatter({**meta, "page": slug}) + body)
                n = {**n, "page": slug}
        resolved.append(n)
    return resolved


def fold_destinations(work: Path) -> dict[str, str]:
    receipt = work / "page-merges.json"
    if not receipt.exists():
        return {}
    try:
        if plain_file(receipt):
            return merge_destinations(json.loads(receipt.read_text()))
    except (OSError, ValueError):
        pass
    raise PromotionRejected("invalid page-merges.json")


def promotion_page_state() -> tuple[set[str], set[str]]:
    status = git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=no", "--", "pages").stdout
    return tree_pages(), {row[3:] for row in status.split("\0") if row}


def preflight_promoted_pages(slugs: set[str], writes: set[str], destinations: dict[str, str],
                             tracked: set[str], dirty: set[str]) -> None:
    """Check page writes and unchanged acknowledgement evidence against Git, not just scratch."""
    if not slugs:
        return
    if PAGES.is_symlink() or not PAGES.is_dir():
        raise PromotionRejected("pages is not a regular directory")
    survivors = set(destinations.values())
    for slug in sorted(slugs):
        label = "merge destination" if slug in survivors else "page"
        path = f"pages/{slug}.md"
        f = WIKI / path
        if path in dirty:
            raise PromotionRejected(f"{label} {slug} has uncommitted changes")
        if path in tracked:
            if not plain_file(f):
                raise PromotionRejected(f"{label} {slug} is not a regular page file")
        elif (slug not in writes or f.exists() or f.is_symlink()
              or git("check-ignore", "-q", "--", path, check=False).returncode != 1):
            raise PromotionRejected(f"{label} {slug} would not be versioned")


def validate_page_merges(base: dict[str, str], missing: set[str], destinations: dict[str, str],
                         live: dict[str, Page], accepted: dict[str, Page],
                         tracked: set[str], dirty: set[str]) -> None:
    for slug in sorted(missing):
        p = live.get(slug)
        path = f"pages/{slug}.md"
        if p and (p.gated or p.kind in ("user", "feedback")):
            raise PromotionRejected(f"cannot delete protected page {slug}")
        if p and p.hub_for:
            raise PromotionRejected(f"cannot delete canonical hub {slug}")
        if path not in tracked:
            raise PromotionRejected(f"cannot delete unversioned page {slug}")
        if p is None or path in dirty or not plain_file(p.path) or sha(p.text) != base[slug]:
            raise PromotionRejected(f"cannot delete locally changed page {slug}")
        target = accepted.get(destinations.get(slug))
        if target is None:
            raise PromotionRejected(f"deletion of {slug} needs an accepted merge destination")
        if not set(p.sources).issubset(target.sources):
            raise PromotionRejected(f"merge destination {target.slug} is missing sources from {slug}")
    if extra := destinations.keys() - missing:
        raise PromotionRejected(f"reported page merges without deletions: {', '.join(sorted(extra))}")


@store_write
def integrate(work: Path, base: dict[str, str], tag: str, notes: list[dict] = (),
              *, fold: bool = False, acknowledge: list[dict] = (),
              destinations: Optional[dict[str, str]] = None, fact_baseline: Optional[dict] = None) -> dict:
    """Three-way merge of the scratch copy into the live wiki. A page is taken when the live page
    still matches the base the run started from (or both are new); otherwise the run's version goes
    to inbox/ for a serial merge pass, so parallel runs never overwrite each other."""
    live = load_pages()
    gated = {s for s, p in live.items() if p.gated}
    folded = {s.lower() for s in live}  # macOS folds case: `Foo.md` would overwrite `foo.md`
    res = empty_integration()
    inbox = work / "wiki/inbox"
    inbox_given = {n["file"] for n in notes}
    accepted = {}
    scratch = {f.stem: f.read_text(errors="replace") for f in sorted((work / "wiki/pages").glob("*.md"))}
    writes, rejected = {}, []

    def reject(slug: str, text: str, why: str) -> None:
        rejected.append((slug, text, why))

    def to_inbox(slug: str, text: str, why: str) -> None:
        f = unique_note(slug, tag)
        f.write_text(f"{CONFLICT_HEAD}{tag} {why}; fold its new facts and sources into "
                     f"pages/{slug}.md -->\n{text}")
        res["conflictNotes"].append(f.name)
        res["conflicts"].append(slug)

    for slug, text in scratch.items():
        b = base.get(slug)
        if b is not None and sha(text) == b:
            cur = live.get(slug)
            if (notes or destinations) and cur is not None and sha(cur.text) == b and not cur.gated and not page_errors(cur):
                accepted[slug] = cur
            continue
        cur = live.get(slug)
        page = Page(PAGES / f"{slug}.md", text)
        # Canonical designation is owned by the importer; model output cannot add or drop it.
        page.meta.pop("hub-for", None)
        if cur and cur.hub_for:
            if page.kind != "project" or page.gated or not set(cur.hub_for).issubset(as_list(page.scope)):
                reject(slug, text, "proposed removing a canonical hub's scope or project kind")
                continue
            page.meta["hub-for"] = cur.hub_for
        if not SLUG_OK.match(slug) or (cur is None and slug.lower() in folded):
            reject(slug, text, "wrote a page under a non-canonical slug or another casing of a live page")
        elif slug in gated:
            reject(slug, text, "wrote a page under a gated slug")
        elif fold and page_errors(page):
            reject(slug, text, "wrote invalid page frontmatter")
        elif (b is None and cur is None) or (b is not None and cur is not None and sha(cur.text) == b):
            text = normalized_text(page) if page.meta else text
            writes[slug] = Page(page.path, text)
            if (notes or destinations) and not page.gated and not page_errors(writes[slug]):
                accepted[slug] = writes[slug]
            folded.add(slug.lower())
            res["added" if cur is None else "updated"].append(slug)
        elif cur is None:
            reject(slug, text, "edited a page another run deleted")
        else:
            reject(slug, text, "edited this page from an older copy" if b else "created a page another run created first")
    deleted = set(destinations or {})
    consumed = {}
    if destinations is not None:
        tracked, dirty = promotion_page_state()
        validate_page_merges(base, base.keys() - scratch.keys(), destinations, live, accepted, tracked, dirty)
        if acknowledge:
            consumed = validate_acknowledgements([n for n in acknowledge if not (inbox / n["file"]).exists()],
                                                 accepted, writes, deleted)
    INBOX.mkdir(exist_ok=True)
    if destinations is not None:
        written = {f"pages/{slug}.md": page.text.encode() for slug, page in writes.items()}
        removed = {*(f"pages/{slug}.md" for slug in deleted), *(f"inbox/{name}" for name in consumed)}
        dependencies = [{f"inbox/{name}", *related} for name, related in consumed.items()]
        if fact_baseline is not None:
            # A local draft cannot prove that a fact will survive the commit.
            stable = {s: p for s, p in live.items() if s in base and s not in writes and s not in deleted
                      and f"pages/{s}.md" in tracked and f"pages/{s}.md" not in dirty}
            dependencies.extend(fact_dependencies(work, fact_baseline, stable, writes, deleted, consumed))

        def guard(paths):
            slugs = {Path(path).stem for path in paths if path.startswith("pages/") and Path(path).stem not in deleted}
            names = {Path(path).name for path in paths if path.startswith("inbox/")}
            for name in names:
                slugs.update(Path(p).stem for p in consumed[name] if p.startswith("pages/") and Path(p).stem not in deleted)
            slugs.update(to for s, to in destinations.items() if f"pages/{s}.md" in paths)
            preflight_promoted_pages(slugs, set(writes), destinations, tracked, dirty)

        applied, units, failures = promote_dependency_units(written, removed, dependencies, destinations, guard)
        for kind in ("added", "updated"):
            res[kind] = [s for s in res[kind] if f"pages/{s}.md" in applied]
        res["deleted"] = [s for s in sorted(deleted) if f"pages/{s}.md" in applied]
        res["inboxDone"] = [n for n in consumed if f"inbox/{n}" in applied]
        res["units"], res["errors"] = units, failures
        res["proofs"] = ack_proofs({n: consumed[n] for n in res["inboxDone"]}, accepted)
    else:
        for page in writes.values():
            page.path.write_text(page.text)
    for row in rejected:
        to_inbox(*row)
    for note in sorted(inbox.glob("*.md")):
        if note.name in inbox_given:
            continue
        f = unique_note(note.stem.split("--")[0], tag)
        shutil.copy(note, f)
        res["notes"].append(f.name)
    return res


def integration_paths(res: dict) -> list[str]:
    return [*(f"pages/{slug}.md" for kind in ("added", "updated", "deleted") for slug in res[kind]),
            *([PAGE_REDIRECTS] if res["deleted"] else []),
            *(f"inbox/{name}" for kind in ("notes", "conflictNotes", "inboxDone") for name in res[kind])]


def unique_note(target: str, tag: str) -> Path:
    """inbox/<target>--<tag>.md, or -2, -3 … when a note of that name is already waiting."""
    f, n = INBOX / f"{target}--{tag}.md", 2
    while f.exists():
        f, n = INBOX / f"{target}--{tag}-{n}.md", n + 1
    return f


def result_lines(res: dict) -> list[str]:
    lines = []
    for k in ("added", "updated", "deleted", "conflicts"):
        if res[k]:
            lines.append(f"{k} {len(res[k])}: " + ", ".join(res[k][:40]) + (" …" if len(res[k]) > 40 else ""))
    if res["notes"]:
        lines.append(f"inbox notes {len(res['notes'])}: " + ", ".join(res["notes"][:20]))
    if res["inboxDone"]:
        lines.append(f"inbox folded {len(res['inboxDone'])}")
    return lines or ["no page changes"]


def record_run(entry: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "runs.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")


def mode_text(tier: str) -> str:
    if tier == "refresh":
        return ("This is a refresh. Every source file above changed after the wiki took it in (or no page lists "
                "it yet): it supersedes what the pages say about it. Find the pages whose `sources` list each "
                "file (search `wiki/pages/` for its path) and update their facts in place: replace statements the "
                "file now contradicts, add its new facts next to related ones, keep each fact's existing date "
                "unless the file gives a newer one, and never add a second copy of a fact or a near-duplicate "
                "page. Keep the file in those pages' `sources`. Facts the file no longer states stay unless it "
                "says they are wrong or obsolete. You may edit any page in `wiki/pages/`, including global ones; "
                "other refresh batches may run on their own copies, and the CLI reconciles overlapping edits. Do "
                "not write to `wiki/inbox/`.")
    if tier == "global":
        return ("This batch runs alone. You may create and edit any page in `wiki/pages/`, including the "
                "global `user`, `feedback`, `machine` and `tool` pages. Prefer extending an existing page to "
                "creating a near-duplicate. Do not write to `wiki/inbox/`.")
    return ("Other batches run at the same time on their own copies. A later serial merge pass reconciles them, "
            "so stay in your lane:\n"
            "- Create and edit this batch's hub pages and pages scoped to this batch's projects.\n"
            "- Create new `tool` or `topic` pages (scope `global` if they apply across projects) when no page in "
            "`wiki/index.md` covers the subject.\n"
            "- Do not edit pages that already exist and belong to other projects or are global (`user`, "
            "`feedback`, `machine`, existing `tool`/`topic` pages). For facts that belong on one of those, write "
            "a note file `wiki/inbox/<target-slug>.md`: a bullet list of the facts with absolute dates, then a "
            "`sources:` list with the `<slug>/memory/<file>.md` paths they came from. A note can target a page "
            "that does not exist yet. Notes count as homes for their source files in the check.\n"
            "- Feedback rules that only apply to this batch's projects go in project-scoped `feedback` pages "
            "(`feedback-<project>-<topic>`), which you may create.")


def persist_import_hubs(projects: list[dict], res: dict) -> None:
    for proj in projects:
        slug, scope = proj["hub"], proj["cwd"]
        path = PAGES / f"{slug}.md"
        if not plain_file(path):
            continue
        p = Page(path)
        if p.kind != "project" or p.gated or scope not in as_list(p.scope) or scope in p.hub_for:
            continue
        p.meta["hub-for"] = sorted([*p.hub_for, scope])
        path.write_text(dump_frontmatter(p.meta) + p.body)
        if slug not in res["added"] and slug not in res["updated"]:
            res["updated"].append(slug)


def run_import_batch(batch: dict, n: int, total: int, retry: bool = True) -> Optional[dict]:
    """One model run for a batch, integrated and committed. None when a provider limit stopped imports."""
    if LIMIT.is_set():
        return None
    with INTEGRATE:
        # Re-read the memory dirs right before staging: files excluded or gated since the plan was made
        # never reach the model, and newly gated ones get their verbatim page now.
        projects = refresh_projects()
        mine_slugs = {p["slug"] for p in batch["projects"]}
        copy_gated([p for p in projects if p["slug"] in mine_slugs])
        batch, dropped = revalidate(batch, projects)
        if not batch["files"]:
            return {"batch": batch["name"], "rc": 0, "seconds": 0, "commit": None, "dropped": dropped, "left": [],
                    "added": [], "updated": [], "deleted": [], "conflicts": [], "notes": [], "inboxDone": []}
        work, base = prepare_work(batch["name"])
    staged_at = time.time()
    staged = {}  # rel -> sha256 of the bytes the run got (before redaction, so it compares with the file)
    for rel in batch["files"]:
        dst = work / "src" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = (PROJECTS / rel).read_bytes()
        dst.write_bytes(data)
        staged[rel] = hashlib.sha256(data).hexdigest()
    for p in batch["projects"]:
        idx = PROJECTS / p["slug"] / "memory/MEMORY.md"
        if idx.exists():
            shutil.copy(idx, work / "src" / p["slug"] / "memory/MEMORY.md")
    for f in (work / "src").rglob("*"):  # the model and a retained scratch dir see only redacted copies
        if f.is_file():
            redact_file(f)
    gated = [g for proj in projects if proj["slug"] in mine_slugs for g in proj["gated"]]
    gated_text = ("Gated files in these projects were copied into gated pages by the CLI. They are not in "
                  "`src/`; never open them and never write about their subjects: " +
                  ", ".join(f"`{g['rel']}`" for g in gated)) if gated else ""
    prompt = render(
        "import.md", BATCH=batch["name"], N=str(n), TOTAL=str(total), DATE=today(), WORK=str(work),
        SCHEMA=schema_text(), MODE=mode_text(batch["tier"]), GATED=gated_text,
        PROJECTS="\n".join(f"- `{p['cwd']}` → `{p['hub']}` (memory `{p['slug']}`)" for p in batch["projects"]),
        COUNT=str(len(batch["files"])), KB=str(batch["chars"] // 1024),
        FILES="\n".join(f"- `src/{r}`" for r in batch["files"]), CHECK=self_command("_check", work))
    log_file = STATE / "logs" / f"import-{batch['name']}.log"
    rc, secs = run_model(prompt, work, log_file, MAX_TIME, stoppable=True)
    if rc is None:  # a provider limit came in while this batch was being staged
        shutil.rmtree(work, ignore_errors=True)
        return None
    with START:
        limited = check_limit(rc, log_file)
    with INTEGRATE:
        res = integrate(work, base, batch["name"])
        if rc == 0:
            persist_import_hubs(batch["projects"], res)
        referenced = referenced_sources()
        uncovered = [r for r in batch["files"] if r not in referenced]
        noted = covered_by_notes(work, uncovered)
        unchecked = set(check_work(work)["uncovered"])  # what `_check` says about the run's own copy
        covered = [r for r in batch["files"] if r not in unchecked and (r in referenced or r in noted)]
        status = "" if rc == 0 else f" (partial, exit {rc})"
        sha_ = None
        if not (limited and not any(res.values())):  # a refused run that changed nothing leaves no commit
            append_log("import", batch["name"] + status, [
                f"{len(batch['files'])} memory files, {batch['chars'] // 1024} KB, "
                f"projects: {', '.join(p['hub'] for p in batch['projects'])}",
                *([f"dropped from the stored plan (now excluded, gated or gone): {len(dropped)}"] if dropped else []),
                f"runner {model_used(log_file)}, {secs / 60:.1f} min, exit {rc}, log {log_file}",
                *result_lines(res),
                f"uncovered after batch: {len(uncovered) - len(noted)} (+{len(noted)} waiting in inbox notes)",
                *([f"check: {len(unchecked & set(batch['files']))} of the batch's files uncovered in its copy"]
                  if unchecked & set(batch["files"]) else [])])
            sha_ = commit(f"import {batch['name']}{status}")
        # A refresh is clean only with exit 0, a commit and every file covered: its files were listed
        # before it started, so coverage alone says nothing. Other batches are done per covered file.
        clean = rc == 0 and sha_ is not None and len(covered) == len(batch["files"])
        done = (batch["files"] if clean else []) if batch.get("refresh") else covered if sha_ else []
        if done:
            note_ingested({r: staged[r] for r in done}, staged_at)
    record_run({"kind": "import", "batch": batch["name"], "rc": rc, "seconds": round(secs), "commit": sha_,
                "files": len(batch["files"]), "date": datetime.now().isoformat(timespec="seconds")})
    print(f"[{datetime.now():%H:%M}] import {batch['name']}: exit {rc}, {secs / 60:.1f} min, "
          f"+{len(res['added'])} ~{len(res['updated'])} conflicts {len(res['conflicts'])} notes {len(res['notes'])}"
          + (f"; {limit_text()}, no new runs" if limited else ""), file=sys.stderr, flush=True)
    if rc == 0 or (limited and sha_ is None):
        shutil.rmtree(work, ignore_errors=True)
    if batch.get("refresh"):
        left = [] if clean else list(batch["files"])
    else:
        left = [r for r in batch["files"] if r not in covered]
    if retry and left and not LIMIT.is_set():
        # One more run for the files the run left without a home, or for a refresh that failed or did
        # not pass the check: provider stream errors happen, and a run can exit 0 without writing pages.
        sizes = {f["rel"]: f["chars"] for p in projects for f in p["files"]}
        again = {**batch, "name": f"{batch['name']}-retry", "files": left,
                 "chars": sum(sizes.get(r, 0) for r in left)}
        return run_import_batch(again, n, total, retry=False)
    return {"batch": batch["name"], "rc": rc, "seconds": round(secs), "commit": sha_, "dropped": dropped,
            "left": left, "limited": limited, **res}


def covered_by_notes(work: Path, rels: list[str]) -> list[str]:
    text = "\n".join(f.read_text(errors="replace") for f in (work / "wiki/inbox").glob("*.md"))
    return [r for r in rels if r in text]


_PROJECTS_CACHE: Optional[list[dict]] = None


def source_projects_cache() -> list[dict]:
    global _PROJECTS_CACHE
    if _PROJECTS_CACHE is None:
        _PROJECTS_CACHE = source_projects()
    return _PROJECTS_CACHE


def refresh_projects() -> list[dict]:
    global _PROJECTS_CACHE
    _PROJECTS_CACHE = source_projects()
    return _PROJECTS_CACHE


def run_merge_pass(name: str, notes: list[dict], lint_findings: str) -> Optional[dict]:
    """One model pass folding `notes` (from read_note) into pages; the prompt gives each note's parsed kind."""
    if LIMIT.is_set():
        return None
    # staging never takes a gated note: each gate is read again here, so a note gated since the listing stays out
    notes = [n for n in notes if note_gate(INBOX / n["file"]) is None]
    inbox_files = [n["file"] for n in notes]
    with INTEGRATE:
        checkpoint_notes(inbox_files, f"checkpoint notes before {name}")
        work, base = prepare_work(name, inbox_files)
        fact_baseline = load_fact_baseline(work)
        note_blobs = {n: (work / "wiki/inbox" / n).read_bytes() for n in inbox_files}
        try:
            notes = retarget_fold_notes(work, notes, base)
        except PromotionRejected:
            shutil.rmtree(work, ignore_errors=True)
            raise
    listed = [f"- `wiki/inbox/{n['file']}` (kind: {n['kind'].value})" for n in notes]
    prompt = render("merge.md", BATCH=name, DATE=today(), WORK=str(work), SCHEMA=schema_text(),
                    INBOX="\n".join(listed) or "- none", LINT=lint_findings or "- none", CHECK=self_command("_check", work))
    log_file = STATE / "logs" / f"import-{name}.log"
    rc, secs = run_model(prompt, work, log_file, MAX_TIME, stoppable=True, kind="fold")
    if rc is None:
        shutil.rmtree(work, ignore_errors=True)
        return None
    with START:
        limited = check_limit(rc, log_file)
    with INTEGRATE:
        res = empty_integration()
        error = None
        if rc == 0:
            drop_links(work)  # never follow a link the model left in scratch
            # a note the pass condensed away goes on its page verbatim, so no fold loses a saved fact
            kept = keep_lost_notes(work, notes, note_blobs)
            unchanged = [n for n in notes if (INBOX / n["file"]).is_file()
                         and (INBOX / n["file"]).read_bytes() == note_blobs[n["file"]]]
            try:
                res = integrate(work, base, name, notes, fold=True, acknowledge=unchanged,
                                destinations=fold_destinations(work), fact_baseline=fact_baseline)
            except PromotionRejected as exc:
                error = str(exc)
                rc = 1
        sha_ = None
        if rc == 0:
            failures = res.pop("errors", [])
            paths = integration_paths(res)
            units = res.pop("units", [])
            proofs = res.pop("proofs", {})
            if paths or not failures:
                append_log("import", name, [f"{len(inbox_files)} inbox notes given; runner {model_used(log_file)}, "
                                            f"{secs / 60:.1f} min, exit {rc}, log {log_file}", *result_lines(res),
                                            *([f"kept verbatim (facts lost in the fold) {len(kept)}: "
                                               + ", ".join(kept[:20])] if kept else [])])
                sha_ = commit_paths(f"import {name}", paths, metadata=True, units=units, proofs=proofs)
            if failures:
                error = "; ".join(f"{f['path']}: {f['reason']}" for f in failures)
                rc = 1
    record_run({"kind": "merge", "batch": name, "rc": rc, "seconds": round(secs), "commit": sha_,
                "date": datetime.now().isoformat(timespec="seconds")})
    print(f"[{datetime.now():%H:%M}] {name}: exit {rc}, {secs / 60:.1f} min, folded {len(res['inboxDone'])}"
          f"/{len(inbox_files)}" + (f"; {error}" if error else ""), file=sys.stderr, flush=True)
    if rc == 0:
        shutil.rmtree(work, ignore_errors=True)
    return {"batch": name, "rc": rc, "seconds": round(secs), "commit": sha_, "limited": limited,
            **({"error": error} if error else {}), **res}


def next_name(prefix: str) -> str:
    n = sum(1 for s in committed_subjects() if s.startswith(f"import {prefix}-")) + 1
    return f"{prefix}-{n:02d}"


def merge_rounds(max_rounds: int = 6, *, selected: Optional[set[str]] = None) -> tuple[list[dict], list[str]]:
    """Fold inbox notes serially, grouped by target page, in chunks that fit one run."""
    results, gated = [], []
    for _ in range(max_rounds):
        # Refuse dirty tracked inputs before any gated note or earlier model chunk commits.
        dirty = git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=no", "--", "inbox").stdout
        if path := next((r[3:] for r in dirty.split("\0") if r.endswith(".md") and Path(r[3:]).parent == Path("inbox")), None):
            raise RuntimeError(f"fold input has uncommitted edits or staging: {path}")
        gated.extend(fold_gated_notes(selected))
        # A gated note never reaches the model, even when it arrived during an import.
        notes = [n for f in sorted(INBOX.glob("*.md")) if (selected is None or f.name in selected)
                 and (n := read_note(f)) and not n["gated"]]
        if not notes:
            break
        chunks, cur, size, last_target = [], [], 0, None
        for n in notes:
            # an agent note stands alone; other notes stay with the notes for the same page
            target = n["file"].split("--")[0] if n["kind"] in (NoteKind.CONFLICT, NoteKind.TARGET) else n["file"]
            sz = (INBOX / n["file"]).stat().st_size
            if cur and size + sz > BATCH_CHARS * 0.7 and target != last_target:
                chunks.append(cur)
                cur, size = [], 0
            cur.append(n)
            size += sz
            last_target = target
        if cur:
            chunks.append(cur)
        progressed = False
        for i, chunk_ in enumerate(chunks):
            findings = lint_text(lint(load_pages()), limit=150) if i == len(chunks) - 1 else ""
            r = run_merge_pass(next_name("merge"), chunk_, findings)
            if r is None:
                break
            results.append(r)
            progressed |= bool(r["inboxDone"])
        if not progressed or LIMIT.is_set():
            break
    return results, gated


def gap_plan(projects: list[dict], missing: list[str]) -> list[dict]:
    miss = set(missing)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    parts = [(p, [f for f in p["files"] if f["rel"] in miss]) for p in projects]
    parts = [(p, fs) for p, fs in parts if fs]
    plan, cur, size = [], [], 0
    for p, fs in parts:
        for piece in chunk(fs, BATCH_CHARS):
            sz = sum(f["chars"] for f in piece)
            if cur and size + sz > BATCH_CHARS:
                plan.append(cur)
                cur, size = [], 0
            cur.append((p, piece))
            size += sz
    if cur:
        plan.append(cur)
    return [make_batch(f"gaps-{stamp}-{i:02d}", "global", members, "gaps") for i, members in enumerate(plan, 1)]


# ---- verbs -------------------------------------------------------------------------------------

def cmd_init(args) -> int:
    with Lock():
        created = init_repo()
    out(args, {"home": str(WIKI), "created": created}, f"{'created' if created else 'exists'}: {WIKI}")
    return 0


def cmd_status(args) -> int:
    ensure_repo()
    pages = load_pages()
    counts: dict[str, int] = {}
    for p in pages.values():
        k = "gated" if p.gated else (p.kind or "?")
        counts[k] = counts.get(k, 0) + 1
    dirty = [line for line in git("status", "--porcelain").stdout.splitlines()]
    res = lint(pages)
    data = {"home": str(WIKI), "state": str(STATE), "pages": len(pages), "byKind": counts,
            "lastImport": last_commit("^import "), "lastDream": last_commit("^dream "),
            "head": last_commit("."), "dirty": dirty, "lint": {k: (len(v) if isinstance(v, list) else v)
                                                              for k, v in res.items()},
            "spend": spend()}
    li, ld = data["lastImport"], data["lastDream"]
    text = [f"wiki {WIKI}: {len(pages)} pages (" + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + ")",
            f"last import: {li['subject']} {li['date'][:16]} {li['commit']}" if li else "last import: never",
            f"last dream:  {ld['subject']} {ld['date'][:16]} {ld['commit']}" if ld else "last dream:  never",
            f"git: {'clean' if not dirty else f'{len(dirty)} uncommitted changes'}",
            "lint: " + lint_summary(res),
            "model runs: {runs} ({failed} failed), {hours} h of run time".format(**data["spend"])
            + (", {tokens:,} tokens, ${usd} at list prices".format(**data["spend"]) if data["spend"]["tokens"] else "")]
    out(args, data, "\n".join(text))
    return 0


def spend() -> dict:
    """Model runs from runs.jsonl. Tokens and list-price cost are known only for the omp runner, which
    records them in its session files (subagents included)."""
    runs = [json.loads(line) for line in (STATE / "runs.jsonl").read_text().splitlines()] \
        if (STATE / "runs.jsonl").exists() else []
    usd, tokens = 0.0, 0
    for f in (STATE / "sessions").rglob("*.jsonl") if (STATE / "sessions").exists() else []:
        for line in f.open(errors="replace"):
            if '"usage"' not in line:
                continue
            try:
                usage = (json.loads(line).get("message") or {}).get("usage") or {}
            except ValueError:
                continue
            usd += float((usage.get("cost") or {}).get("total") or 0)
            tokens += int(usage.get("totalTokens") or 0)
    return {"runs": len(runs), "failed": sum(1 for r in runs if r.get("rc")),
            "hours": round(sum(r.get("seconds", 0) for r in runs) / 3600, 2), "tokens": tokens,
            "usd": round(usd, 2)}


def cmd_index(args) -> int:
    ensure_repo()
    pages = load_pages()
    cwd = resolve_cwd(args.cwd)
    if cwd is None:
        text = render_index(pages)
        out(args, {"pages": [{"slug": p.slug, "address": address(p.slug), "kind": p.kind, "summary": p.summary,
                              "gated": p.gated or None} for p in pages.values()]}, text.rstrip())
        return 0
    sections = scoped_index(pages, cwd)
    hubs = [h.slug for h in hubs_for(pages, cwd)]
    text = f"# Wiki index for {cwd}\n" + "".join(f"\n## {h}\n\n" + "\n".join(lines) + "\n" for h, lines in sections)
    out(args, {"cwd": cwd, "hubs": hubs, "sections": [{"heading": h, "lines": lines} for h, lines in sections]},
        text.rstrip())
    return 0


DEJAVU_RECALL = ("- With dejavu installed, `wiki search` also ranks pages by meaning (`--no-semantic` for literal words "
                 "only; `--gated` never sends the query to it), and `dejavu <terms>` searches past session transcripts "
                 "for what was said.")


def agent_prompt() -> str:
    """prompts/agent.md, the recall and save instructions a session gets. When dejavu is on PATH, `wiki
    search` fuses its meaning search and it can search session transcripts, so the recall list says so."""
    text = (CODE / "prompts/agent.md").read_text().rstrip()
    if shutil.which("dejavu"):
        anchor = "Follow `[[slug]]` links."
        text = text.replace(anchor, f"{anchor}\n{DEJAVU_RECALL}", 1)
    return text


def cmd_context(args) -> int:
    ensure_repo()
    if args.budget_chars < 1:
        raise Usage("--budget-chars must be at least 1")
    data = context_with_notes(resolve_cwd(args.cwd or here()), args.budget_chars)
    if args.instructions:  # how to recall and save, for a session-start hook; on top of the budget
        data["text"] = (agent_prompt() + "\n\n" + data["text"]).rstrip()
        data["chars"] = len(data["text"])
    out(args, data, data["text"].rstrip())
    return 0


HOOK_CAP = {"claude": 10000}  # Claude Code swaps a longer additionalContext for a 2 KB preview and a file path
MEMORY_MARK = "Your persistent memory is a wiki of topic pages"  # opens prompts/agent.md; the agy hook looks for it


def cmd_hook(args) -> int:
    """What an agent's session-start hook runs: the same block as `context --instructions` for the
    project named in the hook input on stdin (`cwd`; agy: its first `workspacePaths` entry), in the
    shape that agent reads. It never fails: on any problem it prints nothing (agy: {}) and exits 0, so a
    broken wiki cannot block a session."""
    try:
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        data = data if isinstance(data, dict) else {}
        cwd = data.get("cwd")
        paths = data.get("workspacePaths")
        if args.format == "agy" and not cwd and isinstance(paths, list) and paths:
            cwd = paths[0]
        if not (isinstance(cwd, str) and os.path.isdir(cwd)):
            cwd = here()
        # Antigravity runs its hook before every model call, and the injected message stays in the
        # conversation: add it only when the transcript does not hold one yet.
        seen = False
        transcript = data.get("transcriptPath")
        if args.format == "agy" and isinstance(transcript, str) and os.path.isfile(transcript):
            with open(transcript, errors="replace") as fh:
                seen = any('"type":"USER_INPUT"' in line and MEMORY_MARK in line for line in fh)
        text = ""
        if not seen:
            ensure_repo()
            head = agent_prompt().rstrip() + "\n\n"
            budget = min(16000, HOOK_CAP.get(args.format, 16000) - len(head) - 100)
            text = (head + context_with_notes(resolve_cwd(cwd), budget)["text"]).rstrip()
    except Exception:  # noqa: BLE001 - a hook must never break the session it runs in
        text = ""
    if args.format == "agy":
        print(json.dumps({"injectSteps": [{"userMessage": text}]} if text else {}))
    elif text and args.format == "text":
        print(text)
    elif text:
        reply = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
        if args.format == "droid":
            reply["suppressOutput"] = True
        print(json.dumps(reply))
    return 0


def page_json(p) -> dict:
    return {"slug": p.slug, "address": address(p.slug), "meta": p.meta, "body": p.body, "gated": p.gated or None}


def page_text(sel) -> str:
    return "\n\n".join((f"<!-- GATED: DO NOT READ UNLESS {p.gated} -->\n" if p.gated else "")
                       + f"<!-- pages/{p.slug}.md -->\n" + p.text.rstrip() for p in sel)


def cmd_read(args) -> int:
    ensure_repo()
    pages = load_pages()
    if args.ungated_only:
        pages = {s: p for s, p in pages.items() if not p.gated}
    missing = [s for s in args.slugs if link_target(s) not in pages]
    if missing:
        raise Usage(f"no such page: {', '.join(missing)}")
    sel = [pages[link_target(s)] for s in args.slugs]
    out(args, [page_json(p) for p in sel], page_text(sel))
    return 0


def search_strength(text: str, term: str) -> int:
    """2 for a literal occurrence at identifier boundaries, 1 for a substring, 0 for neither."""
    path_or_flag = "/" in term or term.startswith("-") or " --" in term
    def word(c: str) -> bool:
        return c.isalnum() or c == "_" or path_or_flag and c in "-./"

    pos = text.find(term)
    found = pos >= 0
    while pos >= 0:
        end = pos + len(term)
        if (pos == 0 or not word(text[pos - 1])) and (end == len(text) or not word(text[end])):
            return 2
        pos = text.find(term, pos + 1)
    return int(found)


def search_snippet(page: Page, terms: list[str], phrase: str) -> str:
    best, snippet = (0, 0, 0), page.summary
    for line in page.body.splitlines():
        lower = line.lower()
        strengths = [search_strength(lower, t) for t in terms]
        rank = (search_strength(lower, phrase) == 2, strengths.count(2), sum(s > 0 for s in strengths))
        if rank > best:
            best, snippet = rank, line
    return " ".join(snippet.split())[:180] if best != (0, 0, 0) else snippet


def dejavu_search(query: str, k: int) -> tuple[list[str], Optional[str]]:
    """Wiki page slugs `dejavu memory search` ranks for `query` (keyword plus embeddings), best first, and an
    error text when it could not run. WIKI_DEJAVU names the binary (tests point it at a fake); WIKI_DEJAVU_HOME
    lets serve-api run dejavu under the server's home while HOME stays the client's."""
    dj_home = os.environ.get("WIKI_DEJAVU_HOME") or str(HOME)
    exe = os.environ.get("WIKI_DEJAVU") or shutil.which("dejavu") or str(Path(dj_home) / ".local/bin/dejavu")
    env = {**os.environ, "HOME": dj_home}
    try:
        timeout = float(os.environ.get("WIKI_SEMANTIC_TIMEOUT") or 10)
    except ValueError:
        timeout = 10
    if not 0 < timeout <= 3600:
        timeout = 10
    try:
        r = subprocess.run([exe, "memory", "search", "--json", "-n", str(k), "-q", "--", query],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], "dejavu: timed out"
    except (OSError, ValueError):
        return [], "dejavu: could not run"
    if r.returncode:
        if r.returncode < 0:
            return [], "dejavu exited 1"
        return [], f"dejavu exited {r.returncode}"
    try:
        hits = json.loads(r.stdout.decode("utf-8"))
    except ValueError:
        hits = None
    if not isinstance(hits, list):
        return [], "dejavu: invalid JSON"
    slugs = [Path(h["name"]).stem for h in hits
             if isinstance(h, dict) and h.get("source") == "wiki" and isinstance(h.get("name"), str)]
    return list(dict.fromkeys(s for s in slugs if s)), None


RRF_K = 60
# Words a plain-language query carries that say nothing about which page it wants. Dropping them took
# keyword search from 35% to 60% hit@1 on model-written questions (`wiki recall-eval`, 2026-12-13).
SEARCH_STOP = frozenset("""a an and are as at be been but by can could did do does for from has have how i if in
into is it its of on or our should so than that the their them then there these they this to was we were what when
where which who why will with would you your about after any all also between both each few more most other over
same some such through under until up very via""".split())


def search_terms(terms: list[str]) -> list[str]:
    """Query words as search ranks them: lowercased, unique, quotes and trailing ?!,; trimmed, and stop words
    and one-letter words dropped unless nothing else is left."""
    clean = list(dict.fromkeys(t for t in (t.strip().lower().strip("\"'").rstrip("?!,;").strip("\"'")
                                           for t in terms) if t))
    kept = [t for t in clean if len(w := re.sub(r"\W", "", t)) >= 2 and w not in SEARCH_STOP]
    return kept or clean


def semantic_default() -> bool:
    return os.environ.get("WIKI_SEMANTIC", "1") != "0"


def search(terms: list[str], cwd: Optional[str], gated: bool, limit: int, semantic: Optional[bool] = None,
           notes: Optional[list[str]] = None, *, semantic_hits: Optional[list[str]] = None,
           pages: Optional[dict[str, Page]] = None) -> list[dict]:
    """Ranked hits; `semantic` (default on, WIKI_SEMANTIC=0 turns it off) fuses in dejavu's ranking.
    `gated` never calls dejavu so gated triggers are never sent to an external embedding API."""
    raw_query = " ".join(" ".join(terms).lower().split())
    terms = search_terms(terms)
    if not terms:
        return []
    phrase = " ".join(terms)
    slug_phrase = "-".join(phrase.split())
    if pages is None:
        pages = load_pages()
    hits = []
    for p in pages.values():
        if (p.gated and not gated) or not in_scope(p, cwd):
            continue
        title, summary, body = p.title.lower(), p.summary.lower(), p.body.lower()
        tags = " ".join(p.tags)
        fields = (title, summary, tags, p.slug, body)
        matched, exact, score = 0, 0, 0
        for t in terms:
            c = (10 * title.count(t) + 6 * summary.count(t) + 5 * (t in tags) + 4 * (t in p.slug)
                 + min(body.count(t), 12))
            matched += c > 0
            exact += bool(c and any(search_strength(field, t) == 2 for field in fields))
            score += c
        if not matched:
            continue
        phrase_hit = len(terms) > 1 and any(search_strength(field, phrase) == 2 for field in (title, summary, body))
        if phrase_hit:
            score += 15
        if p.gated:
            summary = f"DO NOT READ UNLESS {p.gated}"
        else:
            summary = p.summary
        identity = title == phrase or p.slug == slug_phrase
        hit = {"slug": p.slug, "address": address(p.slug), "kind": p.kind, "matched": matched, "exactMatched": exact,
               "score": score, "summary": summary, "snippet": summary, "gated": p.gated or None}
        hits.append(((-identity, -exact, -phrase_hit, -score, -matched, p.slug), hit, p))
    hits.sort(key=lambda row: row[0])
    want_semantic = semantic_default() if semantic is None else semantic
    if want_semantic and gated:
        if semantic is True and notes is not None:
            notes.append("semantic search skipped with --gated; keyword ranking only")
    elif want_semantic:
        hits = fuse_semantic(hits, raw_query, pages, cwd, max(limit, 10), notes if semantic is True else None,
                             semantic_hits)
    result = []
    for _, hit, p in hits[:limit]:
        if not hit["gated"]:
            hit["snippet"] = search_snippet(p, terms, phrase)
        result.append(hit)
    return result


def fuse_semantic(hits: list, phrase: str, pages: dict[str, Page], cwd: Optional[str], k: int,
                  notes: Optional[list[str]], semantic_hits: Optional[list[str]]) -> list:
    """Keyword hits and dejavu's ranking fused by reciprocal rank (1/(60+rank) from each list). dejavu never
    returns gated pages; its hits outside cwd's scope are dropped. Without dejavu the keyword order stands
    and `notes` gets the reason."""
    sem, err = dejavu_search(phrase, k * 2) if semantic_hits is None else (semantic_hits, None)
    if err:
        if notes is not None:
            notes.append(f"semantic search unavailable ({err}); keyword ranking only")
        return hits
    sem = [s for s in sem if s in pages and not pages[s].gated and in_scope(pages[s], cwd)]
    rows = {row[1]["slug"]: row for row in hits}
    for s in sem:
        if s not in rows:
            p = pages[s]
            rows[s] = (None, {"slug": s, "address": address(s), "kind": p.kind, "matched": 0, "exactMatched": 0,
                              "score": 0, "summary": p.summary, "snippet": p.summary, "gated": None}, p)
    kw_rank = {row[1]["slug"]: i for i, row in enumerate(hits, 1)}
    sem_rank = {s: i for i, s in enumerate(sem, 1)}
    for s, (_, hit, _) in rows.items():
        hit["semanticRank"] = sem_rank.get(s)

    def fused(s: str) -> float:
        return sum(1 / (RRF_K + r[s]) for r in (kw_rank, sem_rank) if s in r)

    return sorted(rows.values(), key=lambda row: (-fused(row[1]["slug"]), kw_rank.get(row[1]["slug"], 10 ** 9),
                                                  row[1]["slug"]))


def cmd_search(args) -> int:
    ensure_repo()
    warnings: list[str] = []
    # Keep the same pages through --read: a sync may replace or gate a hit while dejavu runs.
    pages = load_pages()
    hits = search(args.terms, resolve_cwd(args.cwd), args.gated, args.n, semantic=args.semantic, notes=warnings, pages=pages)
    listing = "\n".join(f"{h['score']:>4} [{h['exactMatched']}/{h['matched']} exact] [[{h['slug']}]] ({h['kind']})"
                        + (f" ~{h['semanticRank']}" if h.get("semanticRank") else "")
                        + f" — {h['summary']}\n       {h['snippet']}" for h in hits) or "no hits"
    listing += "".join(f"\n({w})" for w in warnings)
    extra = {"warnings": warnings} if warnings else {}
    if not args.read:
        out(args, {"terms": args.terms, "hits": hits, **extra}, listing)
        return 0 if hits else 1
    # --read N: the top N pages too, as `wiki read` prints them, so search-then-read is one call.
    # Gated hits are never read here: their trigger decides, through an explicit `wiki read`.
    sel = [pages[h["slug"]] for h in hits if not h["gated"]][:args.read]
    skipped = [h["slug"] for h in hits[:args.read] if h["gated"]]
    note = "".join(f"\n\n(gated [[{s}]] not read: `wiki read {s}` only when the task matches its trigger)" for s in skipped)
    out(args, {"terms": args.terms, "hits": hits, "pages": [page_json(p) for p in sel], **extra},
        listing + ("\n\n" + page_text(sel) if sel else "") + note)
    return 0 if hits else 1


def cmd_backlinks(args) -> int:
    ensure_repo()
    slug = link_target(args.slug)
    pages = load_pages()
    if args.ungated_only:
        pages = {s: p for s, p in pages.items() if not p.gated}
    if slug not in pages:
        raise Usage(f"no such page: {slug}")
    back = sorted(p.slug for p in pages.values() if slug in p.links() and p.slug != slug)
    out(args, {"slug": slug, "backlinks": back}, "\n".join(f"[[{s}]] — {pages[s].summary}" for s in back) or "none")
    return 0


def cmd_graph(args) -> int:
    """One self-contained HTML page: every page a dot, every [[link]] a line. Gated pages are left out."""
    ensure_repo()
    cwd = resolve_cwd(args.cwd)
    pages = [p for p in load_pages().values() if not p.gated and in_scope(p, cwd)]
    at = {p.slug: i for i, p in enumerate(pages)}
    links = sorted({(at[p.slug], at[t]) for p in pages for t in p.links() if t in at and t != p.slug})
    if args.anon:  # safe to post: kinds and shape only, no titles, slugs, summaries or dates
        nodes = [{"s": f"p{i}", "t": "", "k": p.kind, "d": "", "u": ""} for i, p in enumerate(pages)]
    else:
        nodes = [{"s": p.slug, "t": p.title, "k": p.kind, "d": p.summary, "u": str(p.meta.get("updated") or "")}
                 for p in pages]
    data = {"name": args.title, "anon": args.anon, "nodes": nodes, "links": links}
    path = Path(os.path.expanduser(args.output)).resolve() if args.output else STATE / "graph.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    path.write_text((CODE / "graph.html").read_text().replace("/*DATA*/", blob, 1))
    if args.open:
        import webbrowser
        webbrowser.open(path.as_uri())
    out(args, {"path": str(path), "pages": len(nodes), "links": len(links), "anon": args.anon},
        f"{len(nodes)} pages, {len(links)} links: {path}")
    return 0


class _StopServing(BaseException):
    pass


def cmd_serve(args) -> int:
    """Run the local Wikipedia-style WebUI for browsing pages, links, backlinks, search and inbox."""
    ensure_repo()
    if str(CODE) not in sys.path:
        sys.path.insert(0, str(CODE))
    import serve as wiki_serve

    def _shutdown_sig(_sig, _frame):
        raise _StopServing

    is_main = threading.current_thread() is threading.main_thread()
    previous = signal.getsignal(signal.SIGTERM) if is_main else None
    try:
        if is_main:
            signal.signal(signal.SIGTERM, _shutdown_sig)
        try:
            server = wiki_serve.create_server(sys.modules[__name__], host=args.host, port=args.port, include_gated=args.gated)
        except (OSError, OverflowError) as e:
            raise Usage(f"cannot bind wiki serve: {e}") from e
        with server:
            actual_port = server.server_address[1]
            url_host = "127.0.0.1" if args.host in ("", "0.0.0.0") else args.host
            url = f"http://{url_host}:{actual_port}"
            print(f"wiki serve: {url} (gated: {'shown' if args.gated else 'hidden'}, Ctrl-C to stop)", flush=True)
            if args.open:
                import webbrowser
                webbrowser.open(url)
            server.serve_forever()
    except (KeyboardInterrupt, _StopServing):
        pass
    finally:
        if is_main:
            signal.signal(signal.SIGTERM, previous)
    return 0


def cmd_tui(args) -> int:
    """Launch the native Rust Ratatui wiki browser (`wiki-tui`)."""
    ensure_repo()
    candidates = [
        shutil.which("wiki-tui"),
        str(CODE / "tui/target/release/wiki-tui"),
    ]
    exe = next((c for c in candidates if c and Path(c).is_file() and os.access(c, os.X_OK)), None)
    if not exe:
        raise Usage(f"wiki-tui binary not found; build it with `make tui` in {CODE} (needs cargo)")
    argv = [exe, "--wiki-home", str(WIKI)]
    if args.page:
        argv += ["--page", link_target(args.page)]
    if args.gated:
        argv.append("--gated")
    if args.theme:
        argv += ["--theme", args.theme]
    try:
        os.execv(exe, argv)
    except OSError as e:
        raise RuntimeError(f"cannot launch {exe}: {e}") from e


def cmd_log(args) -> int:
    ensure_repo()
    entries, cur = [], None
    for line in (WIKI / "log.md").read_text().splitlines():
        m = LOG_HEAD.match(line)
        if m:
            cur = {"date": m.group(1), "op": m.group(2), "title": m.group(3), "lines": []}
            entries.append(cur)
        elif cur is not None and line.startswith("- "):
            cur["lines"].append(line[2:])
    sel = entries[-args.n:][::-1]
    out(args, sel, "\n".join(f"[{e['date']}] {e['op']} | {e['title']}" + "".join(f"\n    {x}" for x in e["lines"])
                             for e in sel))
    return 0


def cmd_lint(args) -> int:
    ensure_repo()
    if args.fix:
        require_writer("wiki lint --fix")
        with Lock():
            changed = fix_pages()
            reindexed = write_index()
            if changed or reindexed:
                append_log("lint", "fix", [f"normalized frontmatter: {len(changed)} pages"
                                           + (f" ({', '.join(changed[:30])})" if changed else ""),
                                           f"index regenerated: {'yes' if reindexed else 'no change'}"])
            sha_ = commit("lint --fix")
    res = lint(load_pages())
    if args.fix:
        res["fixed"] = {"pages": changed, "index": reindexed, "commit": sha_}
    out(args, res, lint_text(res) + (f"\nfixed: {len(changed)} pages normalized, index "
                                     f"{'regenerated' if reindexed else 'unchanged'}" if args.fix else ""))
    return 3 if res["issues"] else 0


def resolve_ref(ref: str) -> str:
    if re.fullmatch(r"dream-\d{4}-\d{2}-\d{2}-[0-9a-f]{16}", ref):
        commits = git("log", "--fixed-strings", f"--grep=Wiki-Operation: {ref}",
                      "--format=%H%x00%(trailers:key=Wiki-Operation,valueonly,separator=%x00)", "HEAD").stdout
        matches = [fields[0] for row in commits.splitlines() if ref in (fields := row.split("\0"))[1:]]
        if len(matches) > 1:
            raise Usage(f"ambiguous wiki operation {ref!r}")
        if not matches:
            raise Usage(f"unknown wiki operation {ref!r}")
        return matches[0]
    if ref == "last":
        ref = "HEAD"
    r = git("rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}", check=False)
    if r.returncode:
        raise Usage(f"unknown ref {ref!r}")
    return r.stdout.strip()


def cmd_history(args) -> int:
    ensure_repo()
    slug = link_target(args.slug)
    r = git("log", f"-{args.n}", "--format=%H%x09%cI%x09%s", "--", f"pages/{slug}.md")
    rows = [dict(zip(("commit", "date", "subject"), line.split("\t", 2))) for line in r.stdout.splitlines()]
    if not rows:
        raise Usage(f"no history for pages/{slug}.md")
    out(args, {"slug": slug, "commits": rows},
        "\n".join([f"pages/{slug}.md"] + [f"  {c['commit'][:7]} {c['date'][:16]} {c['subject']}" for c in rows]))
    return 0


def cmd_diff(args) -> int:
    ensure_repo()
    if args.ref is None and git("status", "--porcelain").stdout.strip():
        stat = git("status", "--short").stdout
        patch = git("diff", "HEAD").stdout
        out(args, {"ref": None, "status": stat, "patch": patch}, (stat + "\n" + patch).rstrip())
        return 0
    sha_ = resolve_ref(args.ref or "HEAD")
    info = git("show", "-s", "--format=%h %cI %s", sha_).stdout.strip()
    stat = git("show", "--stat", "--format=", sha_).stdout
    patch = git("show", "--format=", sha_).stdout
    out(args, {"ref": sha_, "commit": info, "stat": stat, "patch": patch}, f"{info}\n{stat}\n{patch}".rstrip())
    return 0


def _win_plain(p: str, want_dir: bool) -> None:
    """Windows: refuse a symlink or junction (any reparse point) or the wrong kind of entry."""
    st = os.lstat(p)
    if getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or stat.S_ISLNK(st.st_mode):
        raise OSError(f"{p} is a link")
    if (stat.S_ISDIR if want_dir else stat.S_ISREG)(st.st_mode) is False:
        raise OSError(f"{p} is not a {'directory' if want_dir else 'regular file'}")


@contextlib.contextmanager
def undo_parent(path: str, create: bool = False):
    """Open each directory without following symlinks; pin the parent for the subsequent write. On Windows,
    which has no directory descriptors, the parent is a path whose every component was checked."""
    parts = path.split("/")
    if IS_WIN:
        # Git tree names from other platforms can contain literal Windows separators or drive prefixes.
        if "\\" in path or ":" in path or any(not part or part.endswith((".", " ")) for part in parts):
            raise OSError(f"unsafe Windows path: {path}")
        d = str(WIKI)
        _win_plain(d, want_dir=True)
        for part in parts[:-1]:
            d = os.path.join(d, part)
            if create and not os.path.lexists(d):
                os.mkdir(d)
            _win_plain(d, want_dir=True)
        yield d, parts[-1]
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(WIKI, flags)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _open_at(parent, name: str, flags: int, mode: int = 0o777) -> int:
    if IS_WIN:
        return os.open(os.path.join(parent, name), flags | os.O_BINARY, mode)
    return os.open(name, flags, mode, dir_fd=parent)


def _unlink_at(parent, name: str) -> None:
    if IS_WIN:
        os.unlink(os.path.join(parent, name))
    else:
        os.unlink(name, dir_fd=parent)


def undo_file_at(parent, name: str) -> tuple[str, str]:
    try:
        if IS_WIN:
            _win_plain(os.path.join(parent, name), want_dir=False)
            fd = _open_at(parent, name, os.O_RDONLY)
        else:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return "000000", ""
    with os.fdopen(fd, "rb") as f:
        mode = os.fstat(f.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise OSError("not a regular file")
        result = subprocess.run(["git", "-C", str(WIKI), "hash-object", "--stdin"], stdin=f,
                                capture_output=True, check=True, text=True)
        return ("100755" if mode & stat.S_IXUSR and not IS_WIN else "100644"), result.stdout.strip()


def restore_undo_file(entry: dict) -> Optional[str]:
    path = entry["path"]
    recreate = entry["blob"] is not None or "content" in entry
    try:
        with undo_parent(path, create=recreate) as (parent, name):
            if undo_file_at(parent, name) != entry["expected"]:
                return "changed after undo was planned"
            if not recreate:
                _unlink_at(parent, name)
                return None
            blob = entry["content"] if "content" in entry else git_bytes("cat-file", "blob", entry["blob"])
            if blob is None:
                raise RuntimeError(f"could not read undo blob for {path}")
            tmp = f".wiki-undo-{secrets.token_hex(8)}"
            fd = _open_at(parent, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(blob)
                    if entry["mode"] == "100755" and not IS_WIN:
                        os.fchmod(f.fileno(), os.fstat(f.fileno()).st_mode | stat.S_IXUSR)
                if IS_WIN:
                    os.replace(os.path.join(parent, tmp), os.path.join(parent, name))
                else:
                    os.replace(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                try:
                    _unlink_at(parent, tmp)
                except FileNotFoundError:
                    pass
    except OSError:
        return "unsafe or inaccessible path (symlink or type change)"
    return None


def redirect_undo_entry(delta: dict, keys: set[str]) -> Optional[dict]:
    if not keys:
        return None
    before = delta["before"]
    effective = dict(delta["current"])
    for slug in keys:
        if slug in before:
            effective[slug] = before[slug]
        else:
            del effective[slug]
    expected = delta["expected"]
    action = ("recreate" if expected[0] == "000000" else "revert") if effective else "delete"
    entry = {"path": PAGE_REDIRECTS, "action": action, "blob": None, "mode": "100644", "expected": expected,
             "redirects": sorted(keys)}
    if effective:
        if effective == before and delta["before_blob"]:
            entry["blob"] = delta["before_blob"]
        else:
            entry["content"] = (json.dumps(effective, indent=2, sort_keys=True) + "\n").encode()
    return entry


def plan_undo(sha_: str) -> dict:
    if git("rev-parse", "--verify", "--quiet", sha_ + "^", check=False).returncode:
        raise Usage("refusing to undo the root commit")
    rows = git("diff-tree", "--no-commit-id", "--raw", "--no-abbrev", "-z", "-r", "--no-renames", sha_).stdout.split("\0")
    staged = set(git("diff", "--cached", "--name-only", "--no-renames", "-z").stdout.split("\0"))
    files, conflicts = [], []
    redirects = None
    changes = {}
    for row, path in zip(rows[::2], rows[1::2]):
        old_mode, at_mode, old_blob, at_blob, status = row[1:].split()
        changes[path] = status
        if path in ("index.md", "log.md"):
            continue  # generated / append-only: regenerated and appended instead
        if path in staged:
            conflicts.append({"path": path, "reason": "has staged changes"})
            continue
        if any(mode not in ("000000", "100644", "100755") for mode in (old_mode, at_mode)):
            conflicts.append({"path": path, "reason": "undo only restores regular files"})
            continue
        at = (at_mode, at_blob if at_mode != "000000" else "")
        try:
            with undo_parent(path) as (parent, name):
                cur = undo_file_at(parent, name)
        except FileNotFoundError:
            cur = ("000000", "")
        except OSError:
            conflicts.append({"path": path, "reason": "unsafe or inaccessible path (symlink or type change)"})
            continue
        if path == PAGE_REDIRECTS:
            head = git("ls-tree", "HEAD", "--", path).stdout.split()
            expected = (head[0], head[2]) if head else ("000000", "")
            if cur != expected:
                conflicts.append({"path": path, "reason": "has uncommitted changes"})
                continue
            if not head and git("check-ignore", "-q", "--", path, check=False).returncode != 1:
                conflicts.append({"path": path, "reason": "registry path is ignored or cannot be versioned"})
                continue
            prior = old_blob if old_mode != "000000" else None
            redirects = {"before": parse_page_redirects(git_bytes("cat-file", "blob", prior)) if prior else {},
                         "after": parse_page_redirects(git_bytes("cat-file", "blob", at_blob)) if at[1] else {},
                         "current": committed_page_redirects(), "before_blob": prior, "expected": expected}
            continue
        if cur != at:
            conflicts.append({"path": path, "reason": "changed after this commit; see `wiki history`"})
            continue
        files.append({"path": path, "action": {"A": "delete", "D": "recreate"}.get(status, "revert"),
                      "blob": old_blob if old_mode != "000000" else None, "mode": old_mode, "expected": at})
    return {"commit": sha_, "files": files, "conflicts": conflicts, "redirect_plan": redirects, "changes": changes}

def historical_ack_proofs(sha_: str, changes: dict[str, str]) -> dict[str, dict[str, str]]:
    proofs = {}
    for line in git("show", "-s", "--format=%b", sha_).stdout.splitlines():
        if not line.startswith("Wiki-Proof: "):
            continue
        try:
            name, pages = json.loads(line[len("Wiki-Proof: "):])
        except (ValueError, TypeError):
            continue
        if isinstance(name, str) and f"inbox/{name}" in changes and isinstance(pages, dict):
            proofs[name] = {p: h for p, h in pages.items() if re.fullmatch(r"pages/[a-z0-9-]+\.md", p) and isinstance(h, str)}
    snapshots = {}
    for path, status in changes.items():
        if Path(path).parent != Path("inbox") or status not in ("A", "D"):
            continue
        name = Path(path).name
        if name not in proofs:
            ref = sha_ + "^" if status == "A" else sha_
            if ref not in snapshots:
                snapshots[ref] = committed_pages(ref)
            proofs[name] = {f"pages/{p.slug}.md": proof_digest(p) for p in snapshots[ref].values()
                            if f"pages/{p.slug}.md" in changes and f"note/{name}" in p.sources}
    return proofs


def validate_redo_notes(files: list[dict], routes: dict[str, str], proofs: dict[str, dict[str, str]],
                        changing_pages: set[str]) -> dict[str, set[str]]:
    """A previous receipt is a search hint, not permission to unlink a restored note."""
    consuming = [f for f in files if f["action"] == "delete" and Path(f["path"]).parent == Path("inbox")]
    if not consuming:
        return {}
    pages, writes, deleted, inbox, requested, eligible = committed_pages(), {}, set(), {}, [], {}
    for f in files:
        path = WIKI / f["path"]
        if path.parent == PAGES:
            if f["blob"] is None:
                pages.pop(path.stem, None)
                deleted.add(path.stem)
            else:
                text = git_bytes("cat-file", "blob", f["blob"]).decode(errors="replace")
                pages[path.stem] = writes[path.stem] = Page(path, text)
        elif path.parent == INBOX and f["blob"] is not None:
            inbox[path.name] = read_note(path, git_bytes("cat-file", "blob", f["blob"]).decode(errors="replace"))
    for f in consuming:
        path = WIKI / f["path"]
        note = read_note(path, git_bytes("cat-file", "blob", f["expected"][1]).decode(errors="replace"))
        slug = note["page"]
        if note["kind"] is NoteKind.PAGE and isinstance(slug, str):
            seen = set()
            while slug not in pages and slug in routes and slug not in seen:
                seen.add(slug)
                slug = routes[slug]
            note["page"] = slug
        requested.append(note)
        candidates = proofs.get(path.name, {})
        eligible[path.name] = {p.slug for p in pages.values() if not page_errors(p) and f"note/{path.name}" in p.sources
                               and (p.path.relative_to(WIKI).as_posix() not in changing_pages or p.slug in writes)
                               and (proof_digest(p) == candidates.get(f"pages/{p.slug}.md")
                                    or quotes_fact(p, note["body"]))}
    return validate_acknowledgements(requested, pages, writes, deleted, inbox, eligible)


def history_note_dependencies(sha_: str, changes: dict[str, str]) -> list[set[str]]:
    links = []
    for line in git("show", "-s", "--format=%b", sha_).stdout.splitlines():
        if line.startswith("Wiki-Unit: "):
            try:
                members = json.loads(line[len("Wiki-Unit: "):])
                if isinstance(members, list) and all(isinstance(p, str) for p in members):
                    links.append(set(members) & changes.keys())
            except ValueError:
                continue
    recorded = {p for link in links for p in link}
    pages = [p for p in changes if Path(p).parent == Path("pages")]
    cited = {}
    for path, status in changes.items():
        if path in recorded or status not in ("A", "D") or Path(path).parent != Path("inbox"):
            continue
        where, receipt = (sha_ + "^", sha_) if status == "D" else (sha_, sha_ + "^")
        raw = git_bytes("show", f"{where}:{path}")
        if raw is None:
            continue
        if receipt not in cited:
            cited[receipt] = {}
            for p in pages:
                text = git_bytes("show", f"{receipt}:{p}")
                if text is not None:
                    for source in Page(WIKI / p, text.decode(errors="replace")).sources:
                        cited[receipt].setdefault(source, set()).add(p)
        note = read_note(WIKI / path, raw.decode(errors="replace"))
        evidence = cited[receipt].get(f"note/{Path(path).name}", set()) | done_dependencies(note)
        if evidence:
            links.append({path, *evidence})
    return links



def undo_dependency_units(sha_: str, files: list[dict], changes: dict[str, str], registry: Optional[dict],
                          conflicts: list[dict], proofs: dict[str, dict[str, str]]) -> list[tuple[list[dict], set[str]]]:
    """Undo and redo share the same units. Changes to a shared survivor join sources in one unit."""
    pages = {p: s for p, s in changes.items() if Path(p).parent == Path("pages") and p.endswith(".md")}
    links = history_note_dependencies(sha_, changes) if any(p.startswith("inbox/") for p in changes) else []
    links.extend({f"inbox/{name}", *pages} for name, pages in proofs.items())
    if not pages and registry is None and not links:
        return [([f], set()) for f in files]
    before = registry["before"] if registry else committed_page_redirects(sha_ + "^")
    after = registry["after"] if registry else committed_page_redirects(sha_)
    current = registry["current"] if registry else committed_page_redirects()
    merges = {}
    for path, status in pages.items():
        slug = Path(path).stem
        target = (before if status == "A" else after if status == "D" else {}).get(slug)
        if not target:
            continue
        survivor = f"pages/{target}.md"
        merges[path] = (slug, survivor)
        links.append({path, survivor})
    paths_to_undo = {p for p in changes if p not in ("index.md", "log.md", PAGE_REDIRECTS)}
    units = dependency_units(paths_to_undo, links)
    planned = {f["path"]: f for f in files}
    sources = {slug for slug, _ in merges.values()}
    tracked = tree_pages() if current else set()
    ready = []
    for paths in units:
        if len(paths) == 1 and not (paths & merges.keys()) and not paths <= planned.keys():
            continue  # the ordinary per-file conflict was already reported
        keys, blocked = set(), paths - planned.keys()
        linked_merges = [merges[p] for p in sorted(paths & merges.keys())]
        for slug, survivor in linked_merges:
            wanted, found = before.get(slug), current.get(slug)
            if wanted != found:
                if registry and found == after.get(slug):
                    keys.add(slug)
                else:
                    blocked.add(PAGE_REDIRECTS)
            if survivor not in pages and (git("status", "--porcelain", "--", survivor).stdout
                                          or git("diff", "--quiet", sha_, "HEAD", "--", survivor, check=False).returncode):
                blocked.add(survivor)
        for path in paths & planned.keys():
            if planned[path]["action"] == "delete" and Path(path).stem not in before:
                slug = Path(path).stem
                if any(to == slug and f"pages/{src}.md" not in tracked | paths for src, to in current.items()):
                    blocked.add(path)
        if blocked:
            name = "merge " + ", ".join(slug for slug, _ in linked_merges) if linked_merges else "dependency unit"
            reason = f"{name} skipped; conflicts: {', '.join(sorted(blocked))}"
            conflicts.extend({"path": p, "reason": reason} for p in sorted(paths))
        else:
            members = [f for f in files if f["path"] in paths]
            routes = {**current, **{key: before[key] for key in keys if key in before}}
            for key in keys - before.keys():
                routes.pop(key, None)
            valid = validate_redo_notes(members, routes, proofs, pages.keys())
            missing = [f["path"] for f in members if f["action"] == "delete" and f["path"].startswith("inbox/")
                       and Path(f["path"]).name not in valid]
            if missing:
                reason = "dependency unit skipped; no valid fold proof for " + ", ".join(missing)
                conflicts.extend({"path": p, "reason": reason} for p in sorted(paths))
            else:
                ready.append((members, keys))
    for slug in sorted((before.keys() | after.keys()) - sources):
        if before.get(slug) != after.get(slug) and current.get(slug) != before.get(slug):
            conflicts.append({"path": PAGE_REDIRECTS, "reason": f"redirect for {slug} has no paired source page change"})
    return ready


def rollback_undo_unit(files: list[dict]) -> None:
    for f in reversed(files):
        mode, blob = f["expected"]
        at = (f["mode"], f["blob"] or "")
        if "content" in f:
            digest = subprocess.run(["git", "-C", str(WIKI), "hash-object", "--stdin"], input=f["content"],
                                    capture_output=True, check=True).stdout.decode().strip()
            at = (f["mode"], digest)
        if error := restore_undo_file({"path": f["path"], "mode": mode, "blob": blob or None, "expected": at}):
            raise RuntimeError(f"cannot roll back undo of {f['path']}: {error}")


def apply_undo_unit(files: list[dict], conflicts: list[dict]) -> bool:
    applied = []
    for f in files:
        if error := restore_undo_file(f):
            rollback_undo_unit(applied)
            conflicts.append({"path": f["path"], "reason": error})
            conflicts.extend({"path": other["path"], "reason": f"dependency unit blocked by {f['path']}"}
                             for other in files if other is not f)
            return False
        applied.append(f)
    return True



@store_write
def apply_dependency_units(units, build_registry, conflicts: list[dict], dry_run: bool = False):
    applied = [(files, keys) for files, keys in units if dry_run or apply_undo_unit(files, conflicts)]
    keys = {key for _, changed in applied for key in changed}
    registry = build_registry(keys) if keys else None
    if registry and not dry_run and (error := restore_undo_file(registry)):
        conflicts.append({"path": PAGE_REDIRECTS, "reason": error})
        for files, changed in reversed(applied):
            if changed:
                rollback_undo_unit(files)
                conflicts.extend({"path": f["path"], "reason": f"dependency unit blocked by {PAGE_REDIRECTS}"} for f in files)
        applied = [(files, changed) for files, changed in applied if not changed]
        registry = None
    return [{f["path"] for f in files} for files, _ in applied], registry


def promotion_change(path: str, content: Optional[bytes]) -> dict:
    row = git("--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", path).stdout
    if row and not row.startswith(("100644 blob ", "100755 blob ")):
        raise PromotionRejected(f"not a regular tracked file: {path}")
    expected = (row.split()[0], row.split()[2]) if row else ("000000", "")
    if content is None and not row:
        raise PromotionRejected(f"cannot consume unversioned file: {path}")
    entry = {"path": path, "blob": None, "mode": "000000", "expected": expected}
    if content is not None:
        entry.update(content=content, mode="100755" if expected[0] == "100755" else "100644")
    return entry


@store_write
def promote_dependency_units(writes: dict[str, bytes], removed: set[str], links: list[set[str]],
                             destinations: dict[str, str], guard=None):
    base = json.loads(prepare_page_redirects({})) if destinations else None
    registry = promotion_change(PAGE_REDIRECTS, b"") if destinations else None
    merge_links = [{f"pages/{s}.md", f"pages/{to}.md"} for s, to in destinations.items()]
    units, conflicts = [], []
    for paths in dependency_units(writes.keys() | removed, [*links, *merge_links]):
        keys = {s for s in destinations if f"pages/{s}.md" in paths}
        try:
            files = [promotion_change(p, writes.get(p)) for p in sorted(paths, key=lambda p: (p in removed, p))]
            if guard:
                guard(paths)
            inbox = sorted(p for p in paths & removed if p.startswith("inbox/"))
            if inbox and git("--literal-pathspecs", "status", "--porcelain", "--", *inbox).stdout:
                raise PromotionRejected(f"fold inputs changed: {', '.join(inbox)}")
        except (OSError, PromotionRejected) as exc:
            conflicts.append({"path": ", ".join(sorted(paths)), "reason": str(exc)})
        else:
            units.append((files, keys))

    def make_registry(keys):
        entries = {**base, **{k: destinations[k] for k in keys}}
        return {**registry, "content": (json.dumps(entries, indent=2, sort_keys=True) + "\n").encode()}

    applied, registry = apply_dependency_units(units, make_registry, conflicts)
    return {p for unit in applied for p in unit}, applied, conflicts


def cmd_undo(args) -> int:
    ensure_repo()
    if not args.dry_run:
        require_writer("wiki undo")
    new = None
    with contextlib.nullcontext() if args.dry_run else Lock():
        sha_ = resolve_ref(args.ref)
        subject = git("show", "-s", "--format=%s", sha_).stdout.strip()
        plan = plan_undo(sha_)
        redirects = plan.pop("redirect_plan")
        changes = plan.pop("changes")
        proofs = historical_ack_proofs(sha_, changes) if any(p.startswith("inbox/") for p in changes) else {}
        units = undo_dependency_units(sha_, plan["files"], changes, redirects, plan["conflicts"], proofs)
        if not args.dry_run and units and git("status", "--porcelain", "--", "index.md", "log.md").stdout:
            raise RuntimeError("undo cannot update index.md or log.md with uncommitted edits")
        applied, registry = apply_dependency_units(units, lambda keys: redirect_undo_entry(redirects, keys),
                                                   plan["conflicts"], args.dry_run)
        paths = {p for unit in applied for p in unit}
        plan["files"] = [f for f in plan["files"] if f["path"] in paths]
        if registry:
            plan["files"].append(registry)
        if plan["files"] and not args.dry_run:
            append_log("undo", f"{sha_[:7]} {subject}", [f"{f['action']} {f['path']}" for f in plan["files"]]
                       + [f"conflict (kept) {c['path']}" for c in plan["conflicts"]])
            new = commit_paths(f"undo {sha_[:7]}: {subject}", [f["path"] for f in plan["files"]], metadata=True,
                               units=applied, proofs={n: p for n, p in proofs.items() if f"inbox/{n}" in paths})
    for f in plan["files"]:
        del f["expected"], f["mode"]
        f.pop("content", None)
    head = f"undo {sha_[:7]} ({subject})"
    if args.dry_run:
        head += " [dry run]"
    elif not plan["files"]:
        head += ": nothing to do"
    lines = [f"  {f['action']:<8} {f['path']}" for f in plan["files"]]
    lines.extend(f"  CONFLICT {c['path']}: {c['reason']}" for c in plan["conflicts"])
    if new:
        lines.append(f"commit {new[:7]}")
    data = {"undo": sha_, "subject": subject, "dryRun": args.dry_run, **plan, "result": {"commit": new} if new else None}
    out(args, data, "\n".join([head, *lines]))
    return 3 if plan["conflicts"] else 0


# ---- fact preservation: a fold may move or reword a fact, never lose it ---------------------------

FACT_BASELINE = "fact-baseline.json"
SUPERSEDED = "superseded.json"


def fact_lib():
    if str(CODE) not in sys.path:
        sys.path.insert(0, str(CODE))
    import notes_audit
    return notes_audit


def note_facts(text: str) -> list[str]:
    """Distinctive tokens of an agent note (code spans, paths, numbers, dates, identifiers), its own date aside."""
    meta, body, _ = parse_frontmatter(text)
    created = str(meta.get("created") or "")[:10]
    return sorted(t for t in fact_lib().fact_tokens(f"{meta.get('title') or ''}\n{body}") if t != created)


def write_fact_baseline(work: Path, pages: dict[str, Page], notes: dict[str, str]) -> None:
    """The facts each page and each agent note holds as a run starts, for `_check` to compare against."""
    tokens = fact_lib().fact_tokens
    data = {"pages": {s: sorted(tokens(p.body)) for s, p in pages.items()},
            "notes": {n: note_facts(t) for n, t in notes.items() if n.startswith(NOTE_PREFIX)
                      and note_kind(n, t, *parse_frontmatter(t)[:2]) in (NoteKind.PLAIN, NoteKind.PAGE)}}
    (work / FACT_BASELINE).write_text(json.dumps(data))


def load_fact_baseline(work: Path) -> dict:
    path = work / FACT_BASELINE
    try:
        data = json.loads(path.read_text()) if plain_file(path) else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {group: {k: v for k, v in rows.items()
                    if isinstance(v, list) and all(isinstance(f, str) and f for f in v)}
            for group in ("pages", "notes") if isinstance(rows := data.get(group), dict)}


class FactIndex:
    """Every fact token and the flattened text of a set of pages: is a fact anywhere in them?"""

    def __init__(self, pages: dict[str, Page]):
        lib = fact_lib()
        bodies = [f"{p.title}\n{p.summary}\n{p.body}" for p in pages.values() if not p.gated]
        self.tokens = set().union(*(lib.fact_tokens(body) for body in bodies))
        self.flat = "\n".join(lib.flat(body) for body in bodies)

    def has(self, fact: str) -> bool:
        return fact in self.tokens or (fact in self.flat
                                       and re.search(rf"(?<!\w){re.escape(fact)}(?!\w)", self.flat) is not None)


def fact_dependencies(work: Path, baseline: dict, stable: dict[str, Page], writes: dict[str, Page],
                      deleted: set[str], consumed: dict) -> list[set[str]]:
    """Validate the pages eligible for promotion and make fact transfers atomic."""
    old = baseline.get("pages", {})
    origins = {f"pages/{s}": old.get(s, ()) for s in sorted(writes.keys() | deleted)}
    origins.update({n: baseline.get("notes", {}).get(n, ()) for n in sorted(consumed)})
    stable_index = FactIndex(stable)
    changed = {f"pages/{s}": FactIndex({s: p}) for s, p in sorted(writes.items()) if not p.gated}
    gone = superseded_facts(work)
    links = []
    providers = {}
    for origin, facts in origins.items():
        for fact in facts:
            if (origin in changed and changed[origin].has(fact)) or fact in gone.get(origin, ()):
                continue
            if fact not in providers:
                providers[fact] = "" if stable_index.has(fact) else next(
                    (path for path, index in changed.items() if index.has(fact)), None)
            target = providers[fact]
            if target is None:
                raise PromotionRejected(f"lost fact of {origin}: {fact} (restore it or list it in {SUPERSEDED})")
            if target:
                links.append({origin + ".md" if origin.startswith("pages/") else f"inbox/{origin}", target + ".md"})
    return links


def superseded_facts(work: Path) -> dict[str, set[str]]:
    """`superseded.json` in a scratch dir: {"<note file>" or "pages/<slug>": [facts dropped on purpose]}."""
    path = work / SUPERSEDED
    try:
        data = json.loads(path.read_text()) if plain_file(path) else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: {fact_lib().flat(t) for t in v if isinstance(t, str)} for k, v in data.items() if isinstance(v, list)}


def lost_facts(work: Path, notes: dict[str, list[str]], index: Optional[FactIndex] = None,
               page_facts: Optional[dict[str, list[str]]] = None) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """({note file: facts}, {page slug: facts}) that left the scratch wiki: a note the run removed from the
    inbox whose facts no page holds, and a page's old facts that are now nowhere, minus what superseded.json
    lists. A note still in the inbox has lost nothing."""
    index = index or FactIndex(load_pages(work / "wiki/pages"))
    gone = superseded_facts(work)
    inbox = work / "wiki/inbox"
    by_note = {}
    for name, facts in notes.items():
        if (inbox / name).exists():
            continue
        if missing := [f for f in facts if f not in gone.get(name, ()) and not index.has(f)]:
            by_note[name] = missing
    by_page = {}
    for slug, facts in (page_facts or {}).items():
        if missing := [f for f in facts if f not in gone.get(f"pages/{slug}", ()) and not index.has(f)]:
            by_page[slug] = missing
    return by_note, by_page


def keep_lost_notes(work: Path, notes: list[dict], blobs: dict[str, bytes]) -> list[str]:
    """After a fold: a note the model cited but whose facts no page holds is appended verbatim, as `wiki note
    --page` would, to the page that cites it, in the scratch copy. The note's facts survive even when a pass
    condenses it away. Uncited notes are skipped so the acknowledgement check keeps them in the inbox."""
    facts = {n["file"]: note_facts(blobs[n["file"]].decode(errors="replace")) for n in notes
             if n["file"].startswith(NOTE_PREFIX) and n["kind"] in (NoteKind.PLAIN, NoteKind.PAGE)
             and n["file"] in blobs}
    pages = load_pages(work / "wiki/pages")
    lost, _ = lost_facts(work, facts, FactIndex(pages))
    kept = []
    for name in sorted(lost):
        n = next(n for n in notes if n["file"] == name)
        cite = f"note/{name}"
        if n["kind"] is NoteKind.PAGE:
            named = n.get("page")
            slug = named if isinstance(named, str) and named in pages and cite in pages[named].sources else None
        else:
            slug = next((s for s, p in sorted(pages.items()) if cite in p.sources), None)
        if slug is None or pages[slug].gated:
            continue  # never cited on its target page: the acknowledgement check keeps the note in the inbox
        meta, body, _ = parse_frontmatter(blobs[name].decode(errors="replace"))
        p = pages[slug]
        pm = dict(p.meta)
        pm["sources"] = list(dict.fromkeys([*p.sources, cite]))
        entry = f"\n## {meta.get('title') or Path(name).stem} ({str(meta.get('created') or today())[:10]})\n\n{body.strip()}\n"
        text = dump_frontmatter(pm) + p.body.rstrip("\n") + "\n" + entry
        p.path.write_text(text)
        pages[slug] = Page(p.path, text)
        kept.append(name)
    return kept


def check_work(work: Path, fact_baseline: Optional[dict] = None) -> dict:
    """`_check` on a scratch dir: {problems, uncovered (staged sources no page or note in it lists)}.
    Import batches call it in-process after a run; the model runs it through `wiki _check`."""
    pages = load_pages(work / "wiki/pages")
    live_gated = {s for s, p in load_pages().items() if p.gated}
    is_gated = live_gated.__contains__
    problems, uncovered = [], []
    src = sorted(f.relative_to(work / "src").as_posix() for f in (work / "src").rglob("*.md")
                 if f.name != "MEMORY.md") if (work / "src").exists() else []
    referenced = {s for p in pages.values() for s in p.sources}
    notes = "\n".join(f.read_text(errors="replace") for f in (work / "wiki/inbox").glob("*.md"))
    for rel in src:
        if rel not in referenced and rel not in notes:
            uncovered.append(rel)
            problems.append(f"uncovered source: {rel} (add it to the `sources` of the page holding its facts)")
    for p in pages.values():
        for e in page_errors(p):
            problems.append(f"frontmatter {p.slug}: {e}")
        for t in p.links():
            if t not in pages and not is_gated(t):
                problems.append(f"dangling link [[{t}]] in {p.slug}")
        if len(p.text) > OVERSIZE:
            problems.append(f"oversize {p.slug}: {len(p.text)} chars (split it)")
    baseline = load_fact_baseline(work) if fact_baseline is None else fact_baseline
    if baseline:
        by_note, by_page = lost_facts(work, baseline.get("notes", {}), FactIndex(pages), baseline.get("pages", {}))
        for name, facts in sorted(by_note.items()):
            problems.append(f"lost facts of inbox/{name}: {', '.join(facts[:12])}{' …' if len(facts) > 12 else ''} "
                            f"(put them on a page, or list them under \"{name}\" in {SUPERSEDED} when outdated)")
        for slug, facts in sorted(by_page.items()):
            problems.append(f"lost facts of pages/{slug}: {', '.join(facts[:12])}{' …' if len(facts) > 12 else ''} "
                            f"(restore them, or list them under \"pages/{slug}\" in {SUPERSEDED} when outdated)")
    return {"problems": problems, "uncovered": uncovered}


def cmd_check(args) -> int:
    """Hidden verb the model runs inside its scratch dir: coverage, frontmatter, links, size."""
    problems = check_work(Path(args.work).resolve())["problems"]
    out(args, {"ok": not problems, "problems": problems}, "\n".join(problems) or "ok")
    return 1 if problems else 0


def select_plan(args, projects: list[dict], save: bool) -> list[dict]:
    if args.refresh or args.refresh_project or args.refresh_all:
        return refresh_plan(projects, refresh_targets(args, projects, save)[0])
    if args.project:
        return project_plan(projects, resolve_cwd(args.project))
    if args.gaps:
        return gap_plan(projects, coverage(projects)["missing"])
    plan_file = STATE / "import-plan.json"
    if plan_file.exists() and not args.replan:
        return json.loads(plan_file.read_text())
    plan = make_plan(projects)
    if save:
        STATE.mkdir(parents=True, exist_ok=True)
        plan_file.write_text(json.dumps(plan, indent=2))
    return plan


def plan_states(plan: list[dict], projects: list[dict]) -> tuple[list[dict], dict, list[str]]:
    """The plan revalidated against the memory dirs now, each batch's state, and the dropped files."""
    subjects = committed_subjects() if (WIKI / ".git").exists() else set()
    # Sources named in inbox notes have a home waiting for this invocation's merge pass.
    notes = "\n".join(f.read_text(errors="replace") for f in INBOX.glob("*.md")) if INBOX.exists() else ""
    referenced = referenced_sources() | {r for b in plan for r in b["files"] if r in notes}
    checked, states, dropped = [], {}, []
    for b in plan:
        b, gone = revalidate(b, projects)
        checked.append(b)
        dropped += gone
        states[b["name"]] = batch_state(b, subjects, referenced)
    return checked, states, dropped


def cmd_import(args) -> int:
    if not (args.report or args.dry_run or args.mark_ingested):
        require_writer("wiki import")
    if args.report:
        ensure_repo()
        cov = coverage()
        STATE.joinpath("reports").mkdir(parents=True, exist_ok=True)
        md = STATE / "reports/import-coverage.md"
        md.write_text(SECRET.sub("[REDACTED-SECRET]",
                                 f"# Import coverage ({today()})\n\n{cov['covered']}/{cov['files']} non-gated memory "
                                 f"files ({cov['pct']}%) are listed in some page's `sources`; gated "
                                 f"{cov['gatedCovered']}/{cov['gated']}.\n\n## Not referenced\n\n"
                                 + "".join(f"- `{m}`\n" for m in cov["missing"])))
        (STATE / "reports/import-coverage.json").write_text(SECRET.sub("[REDACTED-SECRET]", json.dumps(cov, indent=2)))
        out(args, {**cov, "report": str(md)},
            f"coverage {cov['covered']}/{cov['files']} ({cov['pct']}%), gated {cov['gatedCovered']}/{cov['gated']}; "
            f"{len(cov['missing'])} missing; report {md}" + "".join(f"\n  {m}" for m in cov["missing"][:50]))
        return 0
    if args.mark_ingested:  # no model: take the memory files pages list now as what the wiki holds
        ensure_repo()
        with contextlib.nullcontext() if args.dry_run else Lock():
            known = {f["rel"] for p in source_projects() for f in p["files"] + p["gated"]}
            listed = sorted(referenced_sources() & known)
            if not args.dry_run:
                note_ingested({r: file_sha256(PROJECTS / r) for r in listed}, time.time())
        verb = "would mark" if args.dry_run else "marked"
        out(args, {"marked": 0 if args.dry_run else len(listed), "listed": len(listed),
                   "dryRun": args.dry_run, "ledger": str(STATE / "ingested.json")},
            f"{verb} {len(listed)} listed memory files as ingested in {STATE / 'ingested.json'}")
        return 0
    if not (args.all or args.project or args.gaps or args.refresh or args.refresh_project or args.refresh_all):
        raise Usage("pass --all, --project CWD, --gaps, --refresh PATH..., --refresh-project CWD, --refresh-all, "
                    "--mark-ingested or --report")
    if not source_projects_cache() and not args.refresh:
        out(args, {"plan": [], "failed": [], "coverage": None, "memoryFiles": 0},
            f"no memory files under {PROJECTS}: nothing to import. Without memory files, start from your session "
            "history with `wiki bootstrap --dry-run`, or just use `wiki note`.")
        return 0
    if args.dry_run:  # reads only and saves nothing, so it takes no lock
        projects = source_projects_cache()
        plan, states, dropped = plan_states(select_plan(args, projects, save=False), projects)
        sample = next((states[b["name"]][1] for b in plan if states[b["name"]][0] != "done"), None)
        data = {"plan": plan, "states": {n: {"state": s, "files": fs} for n, (s, fs) in states.items()},
                "dropped": dropped}
        out(args, data, plan_text(plan, states)
            + (f"\ndropped from the stored plan (now excluded, gated or gone): {len(dropped)} files" if dropped else "")
            + (f"\nfirst prompt: {len(sample)} files; run without --dry-run to start" if sample else ""))
        return 0
    try:
        lock = Lock().__enter__()
    except Locked:
        out(args, {"error": "locked"}, "another import/dream/undo holds the lock")
        return 4
    t0 = time.time()
    try:
        init_repo()
        projects = refresh_projects()
        plan = select_plan(args, projects, save=True)
        if args.project or args.refresh_project:
            mine = {find_project(projects, resolve_cwd(args.project or args.refresh_project))["slug"]}
        elif args.refresh:
            mine = {source_rel(x).split("/", 1)[0] for x in args.refresh}
        else:
            mine = None
        gated = copy_gated([p for p in projects if mine is None or p["slug"] in mine])
        if gated:
            append_log("import", "gated", [f"copied verbatim without a model: {', '.join(gated)}"])
        commit("import gated")
        plan, states, _ = plan_states(plan, projects)
        sizes = {f["rel"]: f["chars"] for p in projects for f in p["files"]}
        todo = [{**b, "files": states[b["name"]][1], "chars": sum(sizes[r] for r in states[b["name"]][1])}
                for b in plan if states[b["name"]][0] != "done"]
        total = len(plan)
        pos = {b["name"]: i for i, b in enumerate(plan, 1)}
        results = []
        for b in [b for b in todo if b["tier"] == "global"]:
            results.append(run_import_batch(b, pos[b["name"]], total))
        chains: dict[str, list[dict]] = {}
        for b in todo:
            if b["tier"] != "global":
                chains.setdefault(b["chain"], []).append(b)

        def run_chain(bs: list[dict]) -> list[dict]:
            return [run_import_batch(b, pos[b["name"]], total) for b in bs]

        with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as ex:
            for rs in ex.map(run_chain, sorted(chains.values(), key=lambda bs: -sum(b["chars"] for b in bs))):
                results += rs
        results = [r for r in results if r is not None]  # None: not started after a provider limit
        if not LIMIT.is_set():
            results.extend(merge_rounds()[0])
        res = lint(load_pages())
        if not LIMIT.is_set() and (res["dangling"] or res["orphans"] or res["duplicateTitles"] or res["oversize"]):
            if len(res["dangling"]) + len(res["orphans"]) + len(res["duplicateTitles"]) + len(res["oversize"]) >= 5:
                results += [r for r in [run_merge_pass(next_name("repair"), [], lint_text(res, limit=200))] if r]
        changed = fix_pages()
        if changed:
            append_log("lint", "fix after import", [f"normalized frontmatter: {len(changed)} pages"])
        commit("lint --fix")
        cov = coverage(projects)
        mins = (time.time() - t0) / 60
        append_log("import", "summary", [f"{len(results)} model runs this invocation, {mins:.0f} min wall",
                                         f"coverage {cov['covered']}/{cov['files']} ({cov['pct']}%)",
                                         lint_summary(lint(load_pages())),
                                         *([f"{limit_text()}; stopped starting runs"] if LIMIT.is_set() else [])])
        commit("import summary")
    finally:
        lock.__exit__(None, None, None)
    data = {"runs": len(results), "minutes": round(mins, 1), "coverage": cov["pct"],
            "failed": [r["batch"] for r in results if r["rc"] != 0 or r.get("left")], "results": results,
            "providerLimit": limit_text() if LIMIT.is_set() else None}
    out(args, data, (f"{limit_text()}\n" if LIMIT.is_set() else "")
        + f"{len(results)} model runs, {mins:.0f} min; coverage {cov['pct']}%; failed: "
          f"{', '.join(data['failed']) or 'none'}")
    return 5 if LIMIT.is_set() else 1 if data["failed"] else 0


# ---- dream -------------------------------------------------------------------------------------

def recent_sessions(since: float, dirs: tuple[str, ...]) -> list[dict]:
    found = []
    # Top-level sessions only: omp and Claude Code keep subagent transcripts one directory deeper.
    sources = [("omp", p) for p in OMP_SESSIONS.glob("*/*.jsonl")] + \
              [("claude", p) for p in PROJECTS.glob("*/*.jsonl")] + \
              [("droid", p) for p in DROID_SESSIONS.glob("*/*.jsonl")] + \
              [("codex", p) for p in CODEX_SESSIONS.glob("*/*/*/rollout-*.jsonl")]
    for agent, p in sources:
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_mtime < since or st.st_size < 2048:
            continue
        cwd, title = session_header(p)
        if not cwd or cwd.startswith(SKIP_CWD) or is_excluded(cwd, dirs):
            continue
        if str(STATE) in str(p) or cwd.startswith(fspath(STATE)):
            continue  # the wiki's own import/dream runs
        found.append({"path": str(p), "agent": agent, "cwd": cwd, "title": title,
                      "kb": st.st_size // 1024, "mtime": st.st_mtime})
    return sorted(found, key=lambda s: (s["cwd"], s["mtime"]))


def dream_manifest(since: float, sessions: Optional[list[dict]] = None) -> tuple[str, list[dict]]:
    dirs = excluded_dirs()
    sessions = recent_sessions(since, dirs) if sessions is None else sessions
    pages = load_pages()
    parts = [f"omp, Claude Code, Droid and Codex sessions written since {datetime.fromtimestamp(since):%Y-%m-%d %H:%M} "
             f"({len(sessions)} top-level; /tmp smoke sessions excluded):"]
    cwd = None
    for s in sessions:
        if s["cwd"] != cwd:
            cwd = s["cwd"]
            hubs = hubs_for(pages, cwd)
            parts.append(f"\n### {cwd}\nhub: " + (f"`{hubs[0].slug}`" if hubs else "none yet (create one if the "
                                                   "project has durable facts)"))
        when = datetime.fromtimestamp(s["mtime"]).strftime("%m-%d %H:%M")
        parts.append(f"- {when} {s['agent']} {s['kb']} KB \"{s['title']}\" `{s['path']}`")
    if dirs:
        parts += ["", "Off limits: never read sessions or memory under these directories, and skip any search "
                  "hit from them:", *(f"- `{d}`" for d in dirs)]
    return "\n".join(parts), sessions


def new_note(title: str, type_: str, body: str, cwd: Optional[str], gated: Optional[str] = None) -> tuple[str, dict, str]:
    """Check and redact one note: its inbox/ file name, frontmatter and body."""
    if type_ not in NOTE_TYPES:
        raise Usage(f"--type must be one of {', '.join(NOTE_TYPES)}")
    # leading blank lines and trailing line breaks go; indentation and every other character stay
    body = re.sub(r"\A(?:[ \t]*\n)+", "", SECRET.sub("[REDACTED-SECRET]", body).rstrip("\r\n"))
    title = SECRET.sub("[REDACTED-SECRET]", " ".join(title.split()))
    if not title or not body.strip():
        raise Usage("a note needs --title and a body (--body TEXT or stdin)")
    cwd = resolve_cwd(cwd or here()) or ""
    if re.search(r"[\x00-\x1f\x7f]", cwd):
        raise Usage("--cwd holds a control character")
    host = (os.environ.get("WIKI_HOST") or socket.gethostname()).split(".")[0].lower() or "host"
    now = datetime.now().astimezone()
    meta = {"title": title, "type": type_, "cwd": cwd, "host": host,
            "created": now.isoformat(timespec="seconds")}
    if gated is not None:  # one line, so the frontmatter cannot lose the gate
        trig = re.sub(r"(?i)^do not read unless\s+", "", " ".join(gated.split()))
        trig = SECRET.sub("[REDACTED-SECRET]", trig)
        if not trig:
            raise Usage("--gated needs the trigger sentence")
        meta["gated"] = trig
    name = f"{NOTE_PREFIX}{now:%Y%m%d-%H%M%S}-{re.sub(r'[^a-z0-9-]', '-', host)}-{os.urandom(3).hex()}.md"
    return name, meta, body


def write_note(name: str, meta: dict, body: str) -> Path:
    INBOX.mkdir(exist_ok=True)
    text = "---\n" + "".join(f"{k}: {_quote(v)}\n" for k, v in meta.items()) + "---\n" + body + "\n"
    text = SECRET.sub("[REDACTED-SECRET]", text)
    # Written inside .git (same filesystem, never staged), then renamed: a `git add -A` running now
    # sees no note or the whole note.
    tmp = WIKI / ".git" / f"note-{os.getpid()}-{os.urandom(3).hex()}.tmp"
    tmp.write_text(text)
    with StoreWrite():
        tmp.replace(INBOX / name)
    return INBOX / name


def save_note(title: str, type_: str, body: str, cwd: Optional[str], gated: Optional[str] = None) -> tuple[Path, dict]:
    """Write one note to inbox/. No model, no git: an atomic file write that is safe in parallel."""
    name, meta, body = new_note(title, type_, body, cwd, gated)
    return write_note(name, meta, body), meta


def open_page(ref: str) -> Page:
    """The open (not gated) page a `wiki note --page` names."""
    slug = link_target(ref)
    f = PAGES / f"{slug}.md"
    if not SLUG_OK.match(slug) or not f.is_file() or Page(f).gated:
        raise Usage(f"--page {ref}: no such open page (see `wiki search` or `wiki index`)")
    return Page(f)


@store_write
def note_on_page(slug: str, name: str, meta: dict, body: str) -> Optional[str]:
    """`wiki note --page`: the fact goes on the page now, verbatim, with no model, and is committed.
    Raises Locked while a model pass or a sync holds the lock, or while the page or log.md has
    uncommitted changes (a commit of the note would take them along). The index shows only a page's
    summary, which a note does not change, so it is not regenerated."""
    with Lock():
        page = open_page(slug)  # again under the lock: a pass may have gated or removed it
        # only this page and the log go in this commit, so `wiki undo` of it takes back just the note
        paths = [page.path.relative_to(WIKI).as_posix(), "log.md"]
        if git("status", "--porcelain", "--", *paths).stdout.strip():
            raise Locked()
        pm = dict(page.meta)
        pm["sources"] = list(dict.fromkeys([*page.sources, f"note/{name}"]))
        pm["updated"] = today()
        entry = f"\n## {meta['title']} ({meta['created'][:10]})\n\n{body}\n"
        tmp = WIKI / ".git" / f"page-{os.getpid()}-{os.urandom(3).hex()}.tmp"
        tmp.write_text(dump_frontmatter(pm) + page.body.rstrip("\n") + "\n" + entry)
        tmp.replace(page.path)
        message = f"note on {slug}: {meta['title'][:60]}"
        flagged = [p for p in paths[:1] if redact_file(WIKI / p)]  # as commit() does for what it stages
        if flagged:
            append_log("redact", message, [f"token-shaped text redacted in {f}" for f in flagged])
        git("add", "--", *paths)
        if git("diff", "--cached", "--quiet", "--", *paths, check=False).returncode == 0:
            return None
        git("commit", "-q", "-m", message, "--", *paths)
        return git("rev-parse", "HEAD").stdout.strip()


def cmd_note(args) -> int:
    """Save one fact for later folding. No model, no git: an atomic file write that is safe in parallel.
    With --page the fact goes on that page now, verbatim, and is committed."""
    ensure_repo()
    if args.type not in NOTE_TYPES:
        raise Usage(f"--type must be one of {', '.join(NOTE_TYPES)}")
    if args.page is not None and args.gated is not None:
        raise Usage("--page and --gated do not combine: a gated note gets its own gated page")
    body = args.body if args.body is not None else sys.stdin.read()
    name, meta, body = new_note(args.title, args.type, body, args.cwd, args.gated)
    if args.page is not None:
        slug = open_page(args.page).slug
        # Only the writer host edits pages. Elsewhere, while a model pass or sync holds the lock, or while
        # the page has uncommitted edits, the note waits in inbox/ naming its page, and the fold puts it there.
        if writer_host():
            try:
                sha_ = note_on_page(slug, name, meta, body)
                out(args, {"page": slug, "commit": sha_, **meta}, f"added to [[{slug}]]")
                return 0
            except Locked:
                pass
        meta["page"] = slug
    path = write_note(name, meta, body)
    out(args, {"note": str(path), **meta}, f"saved {path}")
    return 0


def cmd_notes(args) -> int:
    ensure_repo()
    cwd = resolve_cwd(args.cwd) if args.cwd else None
    notes = [n if not n["gated"] else {**n, "body": None, "verbatim": None}  # a gated body is read from its page after a fold
             for n in pending_notes()
             if args.all or note_in_scope(n, cwd)]
    text = "\n".join(f"{n['created'][:16]}  {n['type']:<9} {n['host']:<10} {n['title']}" for n in notes) \
        or "no pending notes"
    out(args, notes, text)
    return 0


def cmd_notes_audit(args) -> int:
    """Every note ever added to inbox/ or committed onto a page, classified from git history; writes nothing."""
    ensure_repo()
    if str(CODE) not in sys.path:
        sys.path.insert(0, str(CODE))
    import notes_audit
    return notes_audit.run(args, sys.modules[__name__])


def cmd_recall_eval(args) -> int:
    """Recall of the session-start context and of every search arm, scored on notes folds placed (git only)."""
    ensure_repo()
    if str(CODE) not in sys.path:
        sys.path.insert(0, str(CODE))
    import recall_eval
    return recall_eval.run(args, sys.modules[__name__])


# ---- pending: open work listed in pages and notes ----------------------------------------------

PEND_GROUPS = ("needs", "agent", "blocked", "unsorted")
PEND_LABELS = {"needs": "Needs you", "agent": "Agent can do", "blocked": "Blocked on host",
               "unsorted": "Open, owner not marked (check before acting)"}
# A page whose slug names it a list of open work: every bullet outside a closed section is an item.
PEND_PAGE = re.compile(r"(?:^|-)(?:open-items|agent-todo|todo|handoff)(?:-|$)")
# On any other page, only the bullets of a section whose heading says it holds open work.
PEND_HEAD = re.compile(r"(?i)\bopen\b(?![/-])|\bpending\b|\bwaiting on\b|\bto-?do\b|\bagent can do\b|^approved\b"
                       r"|\bapproved by\b|\bblocked\b|\bnext steps?\b|\b(?:he|she|they|you) owes?\b|\bfollow-ups?\b")
PEND_CLOSED = re.compile(r"(?i)\b(?:closed|done|deferred|resolved|locked|shipped|fixed|landed|declined|retired"
                         r"|do not re-ask)\b")
# Who "the user" is in page text: WIKI_USER_NAMES (comma-separated, e.g. "Alex,Alex Kim") plus "the user".
_WHO = "|".join(["the user", *(re.escape(n.strip()) for n in os.environ.get("WIKI_USER_NAMES", "").split(",") if n.strip())])
_ME = _WHO + "|him|her|them"  # a name, or the pronoun the pages use for the user
_HIS = "his|her|their|the user'?s"
PEND_HEAD_NEEDS = re.compile(rf"(?i)waiting on (?:{_ME})\b|\b(?:he|she|they|you) owes?\b|\bfor (?:{_WHO})\b"
                             rf"|\bnot approved\b|\(user\)|\b(?:{_HIS}) calls?\b|\bopen decisions?\b"
                             rf"|\bdecisions? (?:open|pending)\b|\bneeds (?:you|{_WHO})\b")
PEND_HEAD_AGENT = re.compile(r"(?i)\bagent can do\b|^approved\b|\bapproved by\b|\bagent to-?do\b")
# Markers in an item's own text beat its section. The user's come first: "blocked on the user" is theirs to answer.
PEND_NEEDS = re.compile(
    rf"(?i)\b(?:needs?|waits?|waiting|blocked)\s+(?:on|for)\s+(?:you|{_ME})\b|\bneeds?\s+(?:{_WHO}|{_HIS})\b"
    rf"|\bdecision for (?:{_WHO})\b|\b(?:left|still|asks?) for (?:{_WHO})\b|\bfor (?:{_WHO})'?s (?:decision|call|go)\b"
    rf"|\b(?:{_WHO}|{_HIS})'?s?\s+(?:call|calls|decision|go|go-ahead)\b|\bneeds? (?:a )?(?:new )?decision\b"
    rf"|\bask (?:{_ME})\b|\bask first\b|\bwhen (?:he|she|they|you) says?\b|\bon (?:{_HIS}) go\b|\bnot approved\b"
    r"|\bwaits? for \"[^\"]+\"|\bneeds? a (?:new|fresh)\b[^.;]{0,30}\blogin\b")
# Machines an item can wait on: WIKI_HOSTS (comma-separated host names) plus the generic words.
PEND_HOSTS = "(?:" + "|".join([*(re.escape(h.strip()) for h in os.environ.get("WIKI_HOSTS", "").split(",") if h.strip()),
                               r"the (?:server|host|desktop|laptop|vps|box|phone)"]) + ")"
PEND_BLOCKED = re.compile(
    r"(?i)\b(?:next|waits? for (?:the )?(?:next )?)\s*(?:(?P<h1>" + PEND_HOSTS + r")'?s?\s*)?boot\b"
    r"|\b(?:once|when|until|after)\s+(?P<h2>" + PEND_HOSTS + r")\b[^.;:]{0,40}?\b(?:is |are )?(?:back|up|online"
    r"|boots?|reachable)\b"
    r"|\b(?:needs?|waits? for|waiting for)\s+(?P<h3>" + PEND_HOSTS + r")'?s?\b[^.;:]{0,20}?\b(?:boot|online|back)\b"
    r"|\b(?P<h4>" + PEND_HOSTS + r")\s+(?:is\s+)?(?:down|offline|unreachable)\b")
PEND_DATE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
PEND_MMDD = re.compile(r"\((\d\d)-(\d\d)\b")
PEND_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.*)")
PEND_DONE = re.compile(r"^pending-done:\s*([0-9a-f]{8})\s*$", re.M)
PEND_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z`*(\[])")
PEND_PAST = re.compile(r"(?i)^\W*(?:done|closed|fixed|changed|removed|shipped)\b")


def pend_class(text: str, section: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(group, host) of one item: a marker in its own text, else its section's group (None when unmarked).
    Markers inside `code spans` are quoted, not meant, so they do not count."""
    text = re.sub(r"`[^`\n]*`", "", text)
    if PEND_NEEDS.search(text):
        return "needs", None
    m = PEND_BLOCKED.search(text)
    if m:
        host = next((g for g in m.groups() if g), None)  # a bare "next boot" names no host
        return "blocked", host.lower() if host else None
    if re.match(r"(?i)\W*blocked\b", text):
        return "blocked", None
    return section, None


def pend_head_class(head: str) -> Optional[str]:
    if PEND_HEAD_NEEDS.search(head):
        return "needs"
    if PEND_HEAD_AGENT.search(head):
        return "agent"
    return "blocked" if re.search(r"(?i)\bblocked\b", head) else None


def pend_lead(text: str) -> str:
    """An item's label: its leading **bold** run, else the text up to the first colon."""
    m = re.match(r"\*\*(.+?)\*\*", text)
    return m.group(1) if m else text.split(":", 1)[0][:100]


def pend_id(source: str, text: str) -> str:
    return sha(source + "\n" + " ".join(text.lower().split()))[:8]


def pend_page_default(p: Page) -> Optional[str]:
    """The group of the unmarked items of a whole open-work page, from its slug, title and summary."""
    about = f"{p.slug} {p.title} {p.summary}"
    if re.search(r"(?i)agent-todo|agent to-?do|agent-doable|without (?:asking|a new decision)", about):
        return "agent"
    if re.search(rf"(?i)waiting on (?:{_ME})\b|decisions? (?:(?:he|she|they|you) owes?|for (?:{_WHO}))", about):
        return "needs"
    return None


def pend_page_items(p: Page) -> list[dict]:
    whole = bool(PEND_PAGE.search(p.slug)) or "open-items" in p.tags
    default = pend_page_default(p) if whole else None
    updated = str(p.meta.get("updated") or "")
    project = p.scope if isinstance(p.scope, list) else None
    items, head, open_, group, cur, fence = [], "", False, None, None, False

    def date_of(text: str) -> tuple[Optional[str], str]:
        m = PEND_DATE.search(text)
        if m:
            return m.group(1), "text"
        m = PEND_MMDD.search(text)
        if m and updated[:4].isdigit() and 1 <= int(m.group(1)) <= 12:
            year = int(updated[:4]) - (f"{m.group(1)}-{m.group(2)}" > updated[5:10])
            return f"{year}-{m.group(1)}-{m.group(2)}", "text"
        m = PEND_DATE.search(head)
        if m:
            return m.group(1), "section"
        return updated or None, "page"

    def flush():
        nonlocal cur
        if cur is not None:
            text = " ".join(cur.split())
            if text and not PEND_CLOSED.search(pend_lead(text)):
                g, host = pend_class(text, group)
                when, src = date_of(text)
                items.append({"id": pend_id(p.slug, text), "group": g or "unsorted", "host": host, "text": text,
                              "source": p.slug, "address": address(p.slug), "section": head or None,
                              "date": when, "date_from": src, "kind": "page", "project": project})
        cur = None

    for line in p.body.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        m = re.match(r"^#{1,6}\s+(.*)", line)
        if m:
            flush()
            head = m.group(1).strip()
            open_ = not PEND_CLOSED.search(head) and (whole or bool(PEND_HEAD.search(head)))
            group = (pend_head_class(head) or default) if open_ else None
        elif not open_ or not line.strip():
            continue
        elif PEND_ITEM.match(line):  # a top-level bullet starts an item
            flush()
            cur = PEND_ITEM.match(line).group(1)
        elif cur is not None and line[:1] in (" ", "\t"):  # its continuation lines and sub-bullets
            cur += " " + line.strip()
        else:  # prose between items is not an item
            flush()
    flush()
    return items


def pend_note_items(n: dict) -> list[dict]:
    """A note is prose: an item is a bullet or paragraph sentence that carries a marker itself."""
    items, src = [], f"note/{n['file']}"
    for line in n["body"].splitlines():
        m = PEND_ITEM.match(line.strip())
        body = m.group(1) if m else line.strip()
        if not body or PEND_DONE.match(body) or re.match(r"(?i)\**(?:why|how to apply)\b", body):
            continue
        # A short bullet is one item; a paragraph, or a bullet reporting work done, is read sentence by sentence.
        parts = [body] if m and len(body) <= 400 and not PEND_PAST.match(body) else PEND_SENTENCE.split(body)
        for s in parts:
            text = " ".join(s.split())
            g, host = pend_class(text, None)
            if not g or PEND_PAST.match(text):
                continue
            items.append({"id": pend_id(src, text), "group": g, "host": host, "text": text, "source": src,
                          "address": None, "section": n["title"], "date": n["created"][:10] or None,
                          "date_from": "note", "kind": "note", "project": [n["cwd"]] if n["cwd"] else None})
    return items


def pend_in_project(project: Optional[list], cwd: Optional[str]) -> bool:
    """--project keeps items of pages scoped to that project or its relatives; global pages drop out."""
    return cwd is None or any(s == cwd or path_related(s, cwd) for s in project or ())


def collect_pending(cwd: Optional[str]) -> dict:
    """Open items in pages and inbox notes, minus those a `pending-done` note closed. Gated pages and notes
    are parsed but never shown: one line each with their trigger and item count."""
    notes, done = pending_notes(), {}
    for n in notes:
        if n["kind"] is NoteKind.DONE and not n["gated"]:
            done.setdefault(note_done_id(n["body"]), n["file"])
    items, gated = [], []
    for p in load_pages().values():
        if not pend_in_project(p.scope if isinstance(p.scope, list) else None, cwd):
            continue
        found = pend_page_items(p)
        if p.gated:
            if found:
                gated.append({"source": p.slug, "address": address(p.slug), "trigger": p.gated, "items": len(found)})
        else:
            items += found
    for n in notes:
        # a done note quotes the item it closes, so it is never a source of items itself
        if not pend_in_project([n["cwd"]] if n["cwd"] else None, cwd) or n["kind"] is NoteKind.DONE:
            continue
        found = pend_note_items(n)
        if n["gated"]:
            if found:
                gated.append({"source": f"note/{n['file']}", "address": None, "trigger": n["gated"],
                              "items": len(found)})
        else:
            items += found
    hidden = [i for i in items if i["id"] in done]
    items = [i for i in items if i["id"] not in done]
    # dated items newest first, then those dated only by their page's last update
    items.sort(key=lambda i: (PEND_GROUPS.index(i["group"]), i["date_from"] == "page",
                              -int((i["date"] or "0").replace("-", "") or 0),
                              i["source"]))
    return {"project": cwd, "counts": {g: sum(i["group"] == g for i in items) for g in PEND_GROUPS},
            "items": items, "gated": gated,
            "done": [{"id": i["id"], "note": done[i["id"]], "source": i["source"]} for i in hidden]}


def pending_text(data: dict, width: int = 240) -> str:
    def short(s: str) -> str:
        s = s.replace("**", "")
        return s if len(s) <= width else s[:width - 1].rsplit(" ", 1)[0] + " …"

    c = data["counts"]
    where = f" for {data['project'].replace(str(HOME), '~', 1)}" if data["project"] else ""
    lines = [f"pending{where}: {c['needs']} need you, {c['agent']} agent can do, {c['blocked']} blocked on host, "
             f"{c['unsorted']} unmarked" + (f" ({len(data['done'])} marked done, waiting for the fold)"
                                            if data["done"] else "")]
    approx = False
    for g in PEND_GROUPS:
        group = [i for i in data["items"] if i["group"] == g]
        if not group:
            continue
        lines += ["", f"{PEND_LABELS[g]} ({len(group)})"]
        for i in group:
            mark = "~" if i["date_from"] == "page" else " "
            approx |= mark == "~"
            host = f"[{i['host']}] " if i["host"] else ""
            src = (f"wiki://{i['source']}" + (f" § {i['section']}" if i["section"] else "") if i["kind"] == "page"
                   else f"{i['source']} \"{i['section']}\"")
            lines += [f"  {i['id']}  {mark}{i['date'] or '?':<10}  {host}{short(i['text'])}",
                      f"  {'':8}  {'':11}  {short(src)}"]
    if data["gated"]:
        lines += ["", f"Gated ({len(data['gated'])}): read only when the trigger applies"]
        lines += [f"  {g['address'] or g['source']} — DO NOT READ UNLESS {g['trigger']} ({g['items']} items)"
                  for g in data["gated"]]
    if not data["items"] and not data["gated"]:
        lines += ["", "no open items found"]
    lines += [""]
    if approx:
        lines += ["~date: the page's last update; the item itself carries no date"]
    lines += ["close one: pending --mark-done <id> --why '<what shows it is done>' (writes a wiki note; the fold "
              "removes the item)"]
    return "\n".join(lines)


def mark_done(ident: str, why: str) -> dict:
    """Close an item by saving a note the fold acts on; pages are never edited here."""
    if not re.fullmatch(r"[0-9a-f]{4,8}", ident):
        raise Usage(f"--mark-done takes an item id from `pending` (4-8 hex characters), got {ident!r}")
    if not why.strip():
        raise Usage("--mark-done needs --why '<what shows it is done>' so the fold can trust it")
    data = collect_pending(None)
    for d in data["done"]:
        if d["id"].startswith(ident):
            return {"id": d["id"], "note": str(INBOX / d["note"]), "already": True}
    hits = [i for i in data["items"] if i["id"].startswith(ident)]
    if len(hits) != 1:
        raise Usage(f"no open item with id {ident}; run `pending --json` for ids" if not hits else
                    f"id {ident} matches {len(hits)} items ({', '.join(i['id'] for i in hits)}); give more characters")
    i = hits[0]
    where = f"wiki://{i['source']}" + (f" (section \"{i['section']}\")" if i["section"] else "") \
        if i["kind"] == "page" else f"the note {i['source']} (\"{i['section']}\")"
    fold = (f"remove this item from wiki://{i['source']}, or mark it done there; it needs no other page."
            if i["kind"] == "page" else "leave this item out when folding that note; it needs no other page.")
    body = (f"The open item `{i['id']}` from {where} is done: {' '.join(why.split())}\n\n"
            f"Item: {i['text']}\n\nWhen folding: {fold}\n\npending-done: {i['id']}\n")
    label = (pend_lead(i["text"]) if i["text"].startswith("**") else i["text"]).replace("**", "").strip(" :")
    label = label if len(label) <= 90 else label[:89].rsplit(" ", 1)[0] + " …"
    path, meta = save_note(f"Done: {label}", "project", body,
                           (i["project"] or [None])[0])
    return {"id": i["id"], "note": str(path), "already": False, "item": i}


def cmd_pending(args) -> int:
    ensure_repo()
    if args.mark_done:
        res = mark_done(args.mark_done, args.why or "")
        out(args, res, f"{res['id']} already marked done: {res['note']}" if res["already"]
            else f"{res['id']} marked done: {res['note']} (the next `wiki fold` removes it from its page)")
        return 0
    if args.why:
        raise Usage("--why goes with --mark-done <id>")
    data = collect_pending(resolve_cwd(args.project))
    out(args, data, pending_text(data))
    return 0


def rebase_active() -> bool:
    return any((WIKI / ".git" / d).exists() for d in ("rebase-merge", "rebase-apply"))


def cmd_sync(args) -> int:
    """Commit local notes, pull the shared wiki, push. Skips (exit 4) while a model pass holds the lock."""
    ensure_repo()
    if not git("remote", check=False).stdout.split():
        raise Usage("no git remote in the wiki repo; add one with `git -C <wiki> remote add origin <url>`")
    with Lock():
        host = socket.gethostname().split(".")[0].lower()
        if rebase_active():
            # Finish recovering an interrupted pull before inspecting or committing any paths.
            git("rebase", "--abort")
        dirty = git("status", "--porcelain", "--untracked-files=no").stdout.splitlines()
        if dirty:
            raise RuntimeError("cannot sync with tracked or staged edits: " + "; ".join(dirty))
        fresh = git("ls-files", "--others", "--exclude-standard", "-z", "--", "inbox").stdout.split("\0")
        sha_ = commit_paths(f"notes from {host}", [p for p in fresh if p.endswith(".md") and Path(p).parent == Path("inbox")])
        branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        pulled = git("pull", "--rebase", "-q", "origin", branch, check=False)
        if pulled.returncode != 0:
            if rebase_active():
                git("rebase", "--abort")
            raise RuntimeError(f"pull failed: {pulled.stderr.strip() or pulled.stdout.strip()}")
        if write_index(committed_index_pages([])):
            commit_paths("index refresh after sync", ["index.md"])
        pushed = git("push", "-q", "origin", f"HEAD:{branch}", check=False)
        if pushed.returncode != 0:
            raise RuntimeError(f"push failed: {pushed.stderr.strip()}")
        head = git("rev-parse", "--short", "HEAD").stdout.strip()
    out(args, {"committed": sha_, "head": head, "pendingNotes": len(pending_notes())},
        f"synced at {head}" + (f" (committed {sha_[:7]})" if sha_ else "") + f"; {len(pending_notes())} pending notes")
    return 0


def cmd_fold(args) -> int:
    """(model) Fold pending agent notes and other inbox notes into pages."""
    ensure_repo()
    if not args.dry_run:
        require_writer("wiki fold")
    if args.dry_run:
        notes = sorted(f.name for f in INBOX.glob("*.md"))
        out(args, {"inbox": notes}, f"{len(notes)} inbox notes" + ("; nothing to fold" if not notes else ""))
        return 0
    with Lock():
        selected = sorted(f.name for f in INBOX.glob("*.md"))
        results, gated = merge_rounds(selected=set(selected))
        remaining = sorted(f.name for f in INBOX.glob("*.md"))
    consumed = [*gated, *(name for r in results for name in r["inboxDone"])]
    out(args, {"runs": results, "selected": selected, "consumed": consumed, "remaining": remaining,
               "folded": len(consumed), "left": len(remaining)},
        f"folded {len(consumed)} notes in {len(results)} model runs; {len(remaining)} left")
    if LIMIT.is_set():
        return 5
    return 1 if any(r["rc"] != 0 for r in results) else 0


def session_events(path: Path) -> list[tuple[str, str]]:
    """(role, text) for Claude Code, omp, Droid and Codex. Omit tool output and reasoning."""
    events = []
    for line in path.open(errors="replace"):
        try:
            event = json.loads(line)
            msg = event.get("message")
            if event.get("type") == "response_item":  # Codex also emits event_msg copies; read the message only once.
                msg = event.get("payload")
                if not isinstance(msg, dict) or msg.get("type") != "message":
                    continue
        except (ValueError, AttributeError):
            continue
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            continue
        content = msg.get("content")
        parts = [content] if isinstance(content, str) else [
            c.get("text") if c.get("type") in ("text", "input_text", "output_text") else
            f"[tool: {c.get('name')}]" if c.get("type") in ("tool_use", "toolCall") else ""
            for c in content or [] if isinstance(c, dict)]
        text = "\n".join(x for x in parts if x).strip()
        if text:
            events.append((msg["role"], text))
    return events


def cmd_transcript(args) -> int:
    """A session's dialogue in bounded form, for the dream pass: numbered events, each cut at
    --max-chars, stopping at --budget-chars with the event number to continue from."""
    f = Path(os.path.expanduser(args.path))
    if not f.is_file():
        raise Usage(f"no session file at {f}")
    events, lines, used, nxt = session_events(f), [], 0, None
    for n, (role, text) in enumerate(events):
        if n < args.from_event:
            continue
        text = SECRET.sub("[REDACTED-SECRET]", text)
        if len(text) > args.max_chars:
            text = text[:args.max_chars] + f" … (+{len(text) - args.max_chars} chars)"
        line = f"[{n}] {role}: {text}"
        room = args.budget_chars - used
        if lines and len(line) > room:
            nxt = n
            break
        lines.append(line[:max(room, 0)])  # a first event larger than the whole budget is cut to it
        used += len(lines[-1]) + 2
    if nxt is not None:
        lines.append(f"(continue with --from-event {nxt}; {len(events)} events in all)")
    out(args, {"events": len(events), "next": nxt, "text": "\n\n".join(lines)}, "\n\n".join(lines) or "(no dialogue)")
    return 0


def cmd_verify(args) -> int:
    """How much of the memory files' exact detail the pages hold: every `code span` (a command, a path,
    a flag) and every date in a memory file is looked up verbatim in the open pages. No model."""
    ensure_repo()
    projects = source_projects()
    if args.project:
        projects = [find_project(projects, resolve_cwd(args.project))]
    squash = lambda t: re.sub(r"\s+", " ", t)
    pages = squash("\n".join(p.text for p in load_pages().values() if not p.gated))
    rows, total, found = [], 0, 0
    for proj in projects:
        for f in proj["files"]:
            try:
                _, body, _ = parse_frontmatter((PROJECTS / f["rel"]).read_text(errors="replace"))
            except OSError:
                continue
            spans = {squash(x) for x in re.findall(r"`([^`\n]{6,80})`", body)} | set(re.findall(r"\b20\d\d-\d\d-\d\d\b", body))
            if len(spans) < 4:
                continue
            hit = sum(1 for x in spans if x in pages)
            total, found = total + len(spans), found + hit
            rows.append({"file": f["rel"], "details": len(spans), "found": hit, "pct": round(100 * hit / len(spans))})
    rows.sort(key=lambda r: (r["pct"], r["file"]))
    pct = round(100 * found / total, 1) if total else None
    data = {"files": len(rows), "details": total, "found": found, "pct": pct, "lowest": rows[:args.n]}
    text = ["no memory file has enough exact detail to check" if pct is None else
            f"{found} of {total} exact details ({pct}%) from {len(rows)} memory files appear verbatim in pages"]
    text += [f"  {r['pct']:>3}%  {r['found']:>3}/{r['details']:<3}  {r['file']}" for r in rows[:args.n] if r["pct"] < 100]
    out(args, data, "\n".join(text))
    return 0


HOOK_MARK = "context --cwd"  # the Claude Code hook older installs wrote; is_wiki_hook still finds it
HOOK_FORMATS = ("claude", "droid", "codex", "agy", "text")
LAUNCHD_LABEL, SYSTEMD_UNIT = "dev.wiki-memory.nightly", "wiki-memory-nightly"


def self_command(verb: str, work: Optional[Path] = None) -> str:
    if IS_WIN:
        cmd = f'{win_word(sys.executable)} -X utf8 {win_word(CODE / "wiki.py")} {verb}'
        return f"{cmd} {win_word(work)}" if work else cmd
    cmd = f"python3 {CODE / 'wiki.py'} {verb}"
    return f"{cmd} {work}" if work else cmd


def win_word(p) -> str:
    """A Windows path as one word that Git Bash, PowerShell and cmd.exe all read the same way: forward
    slashes, and the 8.3 short form when it holds a space (PowerShell would take a quoted first word as a
    string, not a command). Quoted only when the volume has no short names."""
    s = fspath(p)
    if re.search(r"[^\w./:~+-]", s):
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetShortPathNameW(os.fspath(p), buf, len(buf)):
            s = fspath(buf.value)
    if re.search(r'[%$!`"\r\n]', s):
        raise Usage(f"cannot quote {s} safely for all Windows shells")
    return f'"{s}"' if re.search(r"[^\w./:~+-]", s) else s


def wiki_argv() -> list[str]:
    """How another program starts this CLI: the interpreter and the script (UTF-8 mode on Windows)."""
    return [sys.executable, *(["-X", "utf8"] if IS_WIN else []), str(CODE / "wiki.py")]


def hook_command(fmt: str) -> str:
    """The shell command a harness runs at session start: `wiki hook <format>`, which reads the hook input
    and answers in that harness's JSON (Claude Code's capped to fit its additionalContext limit)."""
    if IS_WIN:
        return self_command(f"hook {fmt}")
    return f'{shlex.quote(sys.executable)} {shlex.quote(str(CODE / "wiki.py"))} hook {fmt}'


def is_wiki_hook(h: dict) -> bool:
    c = str(h.get("command"))
    return "wiki.py" in c and (HOOK_MARK in c or " hook " in c)


def without_wiki_hooks(entries: list) -> list:
    """A hook event's entries minus this CLI's commands; a neighbour sharing an entry stays."""
    kept = []
    for e in entries:
        if isinstance(e, dict) and isinstance(e.get("hooks"), list):
            rest = [h for h in e["hooks"] if not (isinstance(h, dict) and is_wiki_hook(h))]
            if not rest:
                continue
            e = {**e, "hooks": rest} if len(rest) != len(e["hooks"]) else e
        kept.append(e)
    return kept


def load_config(f: Path) -> dict:
    try:
        data = json.loads(f.read_text()) if f.exists() else {}
    except ValueError as e:
        raise Usage(f"{f} is not valid JSON ({e}); fix it first, nothing was changed")
    if not isinstance(data, dict):
        raise Usage(f"{f} has an unexpected shape (not a JSON object); nothing was changed")
    return data


def write_config(f: Path, data: dict) -> None:
    """Replace a JSON config in one step, keeping its mode; the old file stays beside it as a dated backup."""
    f = Path(os.path.realpath(f))  # a config symlinked from a dotfiles repo stays a symlink
    mode = f.stat().st_mode & 0o777 if f.exists() else 0o600
    if f.exists():
        shutil.copy2(f, f.with_name(f"{f.name}.bak-wiki-memory-{datetime.now():%Y%m%d-%H%M%S}"))
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
    os.chmod(tmp, mode)
    tmp.replace(f)


def claude_hooks(settings: dict) -> list[dict]:
    """The SessionStart hook commands in Claude Code settings that run this CLI."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    entries = hooks.get("SessionStart") if isinstance(hooks, dict) else None
    return [h for e in entries or [] if isinstance(e, dict) for h in e.get("hooks") or []
            if isinstance(h, dict) and is_wiki_hook(h)]


def install_claude(remove: bool) -> str:
    f = HOME / ".claude/settings.json"
    settings = load_config(f)
    if not isinstance(settings.get("hooks", {}), dict) or not isinstance(settings.get("hooks", {}).get("SessionStart", []), list):
        raise Usage(f"{f} has an unexpected shape (hooks.SessionStart is not a list); nothing was changed")
    mine = claude_hooks(settings)
    if remove:
        if not mine:
            return "Claude Code: no wiki hook installed"
        settings["hooks"]["SessionStart"] = without_wiki_hooks(settings["hooks"]["SessionStart"])
    elif mine:
        old = [h for h in mine if h["command"].endswith(f' {HOOK_MARK} "$CLAUDE_PROJECT_DIR" --instructions')]
        if not old:
            return f"Claude Code: hook already in {f}"
        for hook in old:
            hook["command"] = hook_command("claude")
    else:
        settings.setdefault("hooks", {}).setdefault("SessionStart", []).append(
            {"hooks": [{"type": "command", "command": hook_command("claude")}]})
    write_config(f, settings)
    return f"Claude Code: SessionStart hook {'removed from' if remove else 'added to'} {f} (new sessions pick it up)"


def session_hook_file(target: str) -> tuple[Path, bool]:
    """Where Droid or Codex keeps SessionStart hooks, and whether the events sit under a "hooks" key.
    Droid reads hooks.json when that file exists, otherwise settings.json."""
    if target == "droid" and (HOME / ".factory/hooks.json").exists():
        return HOME / ".factory/hooks.json", False
    return (HOME / ".factory/settings.json" if target == "droid" else HOME / ".codex/hooks.json"), True


def session_hooks(target: str) -> tuple[Path, dict, dict]:
    """(file, parsed config, the dict inside it that maps event names to hook entries)."""
    f, nested = session_hook_file(target)
    data = load_config(f)
    events = data.get("hooks", {}) if nested else data
    if not isinstance(events, dict) or not isinstance(events.get("SessionStart", []), list):
        raise Usage(f"{f} has an unexpected shape (SessionStart is not a list); nothing was changed")
    if nested:
        data["hooks"] = events
    return f, data, events


def install_session_hook(target: str, remove: bool) -> str:
    """Droid and Codex: one SessionStart hook that runs `wiki hook <target>`. Other hooks stay."""
    name = HARNESSES[target][0]
    f, data, events = session_hooks(target)
    old = events.get("SessionStart", [])
    new = without_wiki_hooks(old)
    if not remove:
        new.append({"hooks": [{"type": "command", "command": hook_command(target), "timeout": 10}]})
    if new == old:
        return f"{name}: {'no wiki hook installed' if remove else f'hook already in {f}'}"
    if new:
        events["SessionStart"] = new
    else:
        del events["SessionStart"]
    write_config(f, data)
    notes = ""
    if target == "codex" and not remove:
        toml = HOME / ".codex/config.toml"
        if not (toml.exists() and re.search(r"(?m)^\s*hooks\s*=\s*true", toml.read_text(errors="replace"))):
            notes += f"\n  note: add `hooks = true` under [features] in {toml} if Codex does not run hooks"
        notes += "\n  note: Codex asks you to trust the new hook the next time it starts"
    return f"{name}: SessionStart hook {'removed from' if remove else 'added to'} {f} (new sessions pick it up){notes}"


AGY_KEY = "wiki-memory"


def install_agy(remove: bool) -> str:
    """Antigravity has no session-start event. Its hooks.json maps a name to events, so this owns the
    "wiki-memory" name: a PreInvocation hook that `wiki hook agy` answers once per conversation."""
    f = HOME / ".gemini/config/hooks.json"
    data = load_config(f)
    new = None if remove else {"PreInvocation": [{"type": "command", "command": hook_command("agy"), "timeout": 10}]}
    if data.get(AGY_KEY) == new:
        return f"Antigravity: {'no wiki hook installed' if remove else f'hook already in {f}'}"
    if new:
        data[AGY_KEY] = new
    else:
        del data[AGY_KEY]
    write_config(f, data)
    return f"Antigravity: PreInvocation hook {'removed from' if remove else 'added to'} {f}"


BLOCK = ("<!-- wiki-memory:begin (managed by `wiki install`; edits here are overwritten) -->",
         "<!-- wiki-memory:end -->")
BLOCK_RE = re.compile(re.escape(BLOCK[0]) + r".*?" + re.escape(BLOCK[1]) + r"(?:\r?\n)?", re.S)
GLOBAL_FILES = {"claude-code": HOME / ".claude/CLAUDE.md", "omp": HOME / ".omp/agent/AGENTS.md",
                "codex": HOME / ".codex/AGENTS.md"}


def _drop_block(text: str, m: "re.Match") -> str:
    """text without one managed block and without the blank line install put in front of it."""
    head = text[:m.start()]
    for sep in ("\r\n\r\n", "\n\n"):
        if head.endswith(sep):
            head = head[:-len(sep) // 2]
            break
    return head + text[m.end():]


def install_instructions(target: str, remove: bool) -> str:
    """A marked block in the agent's global instructions file: when to recall, when and how to save.
    The session hook loads the memory itself; this keeps the habit alive deep into a long session and
    in subagents the hook does not reach. Codex has no session hook, so its block also loads the memory.
    Only the managed spans change: the user's own text and its line endings stay byte for byte."""
    f = GLOBAL_FILES[target]
    text = ""
    if f.exists():
        with f.open(newline="") as fh:
            text = fh.read()
    blocks = list(BLOCK_RE.finditer(text))
    new = text
    if remove:
        if not blocks:
            return f"{f}: no wiki-memory block"
        for m in reversed(blocks):
            new = _drop_block(new, m)
    else:
        body = (CODE / "prompts/global.md").read_text().strip()
        if target == "codex":
            body += ("\n- **If a session did not open with the wiki memory block** (a `# Memory` section that names "
                     "the `wiki` command), run `wiki context --instructions` first and treat its output as your "
                     "memory for this project.")
        nl = "\r\n" if "\r\n" in text else "\n"
        block = f"{BLOCK[0]}\n{body}\n{BLOCK[1]}\n".replace("\n", nl)
        for m in reversed(blocks[1:]):  # a second copy would outlive --remove; keep exactly one
            new = _drop_block(new, m)
        if blocks:
            new = new[:blocks[0].start()] + block + new[blocks[0].end():]
        else:
            new += ("" if not text or text.endswith("\n") else nl) + (nl if text.strip() else "") + block
    if new == text:
        return f"{f}: instructions already current"
    if f.exists():
        shutil.copy2(f, f.with_name(f"{f.name}.bak-wiki-memory-{datetime.now():%Y%m%d-%H%M%S}"))
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    with tmp.open("w", newline="") as fh:
        fh.write(new)
    if f.exists():
        os.chmod(tmp, f.stat().st_mode & 0o777)
    tmp.replace(f)
    return f"{f}: wiki-memory instructions {'removed' if remove else 'written'}"


ADAPTERS = {"omp": ("adapters/omp/wiki-memory.ts", HOME / ".omp/agent/extensions/wiki-memory.ts", "extension"),
            "pi": ("adapters/pi/wiki-memory.ts", HOME / ".pi/agent/extensions/wiki-memory.ts", "extension"),
            "opencode": ("adapters/opencode/wiki-memory.js", HOME / ".config/opencode/plugins/wiki-memory.js", "plugin")}


def install_adapter(target: str, remove: bool) -> str:
    """omp, Pi and OpenCode load code, not hook commands: copy the adapter with this CLI's path filled in."""
    src, f, kind = ADAPTERS[target]
    name = HARNESSES[target][0]
    ours = f.exists() and "for wiki-memory. Installed by `wiki install" in f.read_text(errors="replace")
    if f.exists() and not ours:
        if remove:
            return f"{name}: {f} is not this CLI's {kind}; left alone"
        raise Usage(f"{f} exists and is not this CLI's {kind}; move it away first")
    if remove:
        f.unlink(missing_ok=True)
        return f"{name}: {'removed ' + str(f) if ours else f'no {kind} installed'}"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text((CODE / src).read_text().replace("__WIKI_COMMAND__", json.dumps(wiki_argv())[1:-1]))
    return f"{name}: {kind} written to {f} (new sessions load it)"


# label, config folder under the home directory, binaries: a harness counts as present when either exists
HARNESSES = {"claude-code": ("Claude Code", ".claude", ("claude",)), "codex": ("Codex", ".codex", ("codex",)),
             "droid": ("Droid", ".factory", ("droid",)),
             "opencode": ("OpenCode", ".config/opencode", ("opencode", "opencode2", "opencode-next")),
             "pi": ("Pi", ".pi/agent", ("pi",)), "omp": ("omp", ".omp/agent", ("omp",)),
             "agy": ("Antigravity", ".gemini/config", ("agy",))}


def detect_harnesses() -> list[str]:
    return [t for t, (_, folder, bins) in HARNESSES.items()
            if (HOME / folder).is_dir() or any(shutil.which(b) for b in bins)]


def hook_installed(target: str) -> bool:
    """Does this harness load the wiki at session start? Unreadable configs count as no."""
    try:
        if target in ADAPTERS:
            return ADAPTERS[target][1].exists()
        if target == "claude-code":
            return bool(claude_hooks(load_config(HOME / ".claude/settings.json")))
        if target == "agy":
            return AGY_KEY in load_config(HOME / ".gemini/config/hooks.json")
        entries = session_hooks(target)[2].get("SessionStart", [])
        return without_wiki_hooks(entries) != entries
    except (Usage, OSError):
        return False


def other_memory_hook(target: str) -> str:
    """claude-memory-hooks loads the per-project memory files and tells the agent to write them; with the
    wiki installed too, an agent gets two memories and two sets of saving rules."""
    try:
        if target in ADAPTERS:
            found = any(ADAPTERS[target][1].parent.glob("project-memory.*"))
        elif target in ("droid", "codex"):
            found = "memory-hook" in session_hook_file(target)[0].read_text(errors="replace")
        elif target == "agy":
            found = "claude-memory-hooks" in (HOME / ".gemini/config/hooks.json").read_text(errors="replace")
        else:
            found = False
    except OSError:
        found = False
    return (f"  note: claude-memory-hooks also loads memory into {HARNESSES[target][0]}; keep one of the two "
            f"(its `./install.sh --uninstall {target}` removes it)") if found else ""


SKILL_DIRS = (HOME / ".agents/skills/wiki-memory", HOME / ".claude/skills/wiki-memory")


def install_skill(remove: bool) -> str:
    """The agent skill: how to set the wiki up, recall, save and maintain it. ~/.agents/skills is read by
    Codex, OpenCode, Pi, omp and Droid; Claude Code reads ~/.claude/skills."""
    done = []
    for d in SKILL_DIRS:
        if remove:
            if (d / "SKILL.md").exists() and "name: wiki-memory" in (d / "SKILL.md").read_text(errors="replace"):
                shutil.rmtree(d)
                done.append(str(d))
        elif d.parts[-3] == ".agents" or (HOME / ".claude").is_dir():
            shutil.copytree(CODE / "skills/wiki-memory", d, dirs_exist_ok=True)
            done.append(str(d))
    return f"skill: {'removed' if remove else 'copied to'} {', '.join(done)}" if done else "skill: not installed"


WIN_SHIM_MARK = "rem wiki-memory command shim"


def _batch_path(p) -> str:
    # Even inside double quotes, batch files expand %NAME% and (with delayed expansion) !NAME!.
    return '"' + os.fspath(p).replace("%", "%%") + '"'


def install_bin_windows(remove: bool) -> str:
    """Windows: `wiki.cmd` in ~/.local/bin starts this CLI, and that folder joins the user PATH."""
    shim = HOME / ".local/bin/wiki.cmd"
    ours = shim.exists() and WIN_SHIM_MARK in shim.read_text(errors="replace")
    if remove:
        if ours:
            shim.unlink()
            return f"removed {shim}"
        return f"{shim} is not this CLI's command; left alone"
    if shim.exists() and not ours:
        raise Usage(f"{shim} already exists and is another program; move it away first")
    shim.parent.mkdir(parents=True, exist_ok=True)
    with shim.open("w", newline="\r\n") as fh:
        fh.write(f"@echo off\n{WIN_SHIM_MARK}\nsetlocal DisableDelayedExpansion\n"
                 f'{_batch_path(sys.executable)} -X utf8 {_batch_path(CODE / "wiki.py")} %*\n')
    return f"wrote {shim}" + add_to_user_path(shim.parent)


def account_profile() -> str:
    """Windows: the signed-in account's profile folder (FOLDERID_Profile), whatever USERPROFILE says."""
    import ctypes
    import uuid

    class GUID(ctypes.Structure):
        _fields_ = [("bytes", ctypes.c_ubyte * 16)]

    guid = GUID()
    ctypes.memmove(ctypes.byref(guid), uuid.UUID("5E6C858F-0E22-4760-9AFE-EA3317B67173").bytes_le, 16)
    out = ctypes.c_wchar_p()
    if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) != 0:
        return ""
    try:
        return out.value or ""
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)


def add_to_user_path(d: Path) -> str:
    """Append d to the user's PATH in the registry (new terminals see it); '' when it is already there. Only
    for the account's own home: a redirected home (a test, a second wiki) leaves the account PATH alone."""
    if fspath(HOME).lower() != fspath(account_profile()).lower():
        return f" (add {d} to your PATH; {HOME} is not this account's profile, so its PATH was left alone)"
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        if any(fspath(os.path.expandvars(e)).rstrip("/").lower() == fspath(d).lower() for e in value.split(";")):
            return ""
        separator = ";" if value and not value.endswith(";") else ""
        winreg.SetValueEx(key, "Path", 0, kind, value + separator + str(d))
    import ctypes  # tell running programs (Explorer, new terminals) that the environment changed
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
    return f" and added {d} to your user PATH (open a new terminal)"


def install_bin(remove: bool) -> str:
    if IS_WIN:
        return install_bin_windows(remove)
    link = HOME / ".local/bin/wiki"
    if remove:
        if link.is_symlink() and os.path.realpath(link) == str(CODE / "wiki.py"):
            link.unlink()
            return f"removed {link}"
        return f"{link} is not this CLI's link; left alone"
    link.parent.mkdir(parents=True, exist_ok=True)
    if (link.exists() or link.is_symlink()) and os.path.realpath(link) != os.path.realpath(CODE / "wiki.py"):
        raise Usage(f"{link} already exists and is another program; move it away first")
    link.unlink(missing_ok=True)
    link.symlink_to(CODE / "wiki.py")
    os.chmod(CODE / "wiki.py", 0o755)
    on_path = str(link.parent) in os.environ.get("PATH", "").split(os.pathsep)
    return f"linked {link}" + ("" if on_path else f" (add {link.parent} to your PATH)")


WIN_TASK = "wiki-memory-nightly"


def schedule_files() -> list[Path]:
    if IS_WIN:
        return [CONFIG / "nightly.cmd"]
    if sys.platform == "darwin":
        return [HOME / f"Library/LaunchAgents/{LAUNCHD_LABEL}.plist"]
    return [HOME / f".config/systemd/user/{SYSTEMD_UNIT}.{ext}" for ext in ("service", "timer")]


def schedule_active() -> bool:
    """Is the nightly job registered with the scheduler (not only written to disk)?"""
    if not all(f.exists() for f in schedule_files()):
        return False
    if IS_WIN:
        cmd = ["schtasks", "/Query", "/TN", WIN_TASK]
    elif sys.platform == "darwin":
        cmd = ["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]
    else:
        cmd = ["systemctl", "--user", "is-enabled", f"{SYSTEMD_UNIT}.timer"]
    try:
        return subprocess.run(cmd, capture_output=True).returncode == 0
    except OSError:
        return False


def install_schedule_windows(remove: bool, hour: int, minute: int, env: dict[str, str], log: Path) -> str:
    """Windows: a Task Scheduler task (current user, while logged on) that runs a small .cmd script, which
    sets today's PATH and WIKI_* settings and appends the pass's output to the log."""
    f = schedule_files()[0]
    if remove:
        subprocess.run(["schtasks", "/Delete", "/TN", WIN_TASK, "/F"], capture_output=True)
        existed = f.exists()
        f.unlink(missing_ok=True)
        return "schedule: removed" if existed else "schedule: none installed"
    if any('"' in x for x in [*env, *env.values()]):
        raise Usage('a PATH entry or a WIKI_* setting holds a double quote; the job script would be unsafe')
    pct = lambda t: t.replace("%", "%%")  # cmd.exe expands %NAME% even inside quotes
    lines = ["@echo off", "rem wiki-memory nightly pass, written by `wiki install schedule`", "setlocal DisableDelayedExpansion"]
    lines += [f'set "{pct(k)}={pct(v)}"' for k, v in env.items()]
    lines.append(f'{_batch_path(sys.executable)} -X utf8 {_batch_path(CODE / "wiki.py")} nightly >> {_batch_path(log)} 2>&1')
    log.parent.mkdir(parents=True, exist_ok=True)
    f.parent.mkdir(parents=True, exist_ok=True)
    # /Create /F replaces the task. Keep the working script and task intact if registration fails.
    existed = f.exists()
    with tempfile.NamedTemporaryFile("w", dir=f.parent, newline="\r\n", delete=False) as fh:
        staged = Path(fh.name)
        fh.write("\n".join(lines) + "\n")
    try:
        if not existed:
            staged.replace(f)  # GetShortPathNameW needs an existing file
        r = subprocess.run(["schtasks", "/Create", "/TN", WIN_TASK, "/TR", win_word(f), "/SC", "DAILY",
                            "/ST", f"{hour:02d}:{minute:02d}", "/F"], capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            raise RuntimeError(f"schtasks /Create failed: {(r.stderr or r.stdout).strip()}")
        if existed:
            staged.replace(f)
    except BaseException:
        if not existed and not staged.exists():
            f.unlink(missing_ok=True)
        raise
    finally:
        staged.unlink(missing_ok=True)
    return (f"schedule: `wiki nightly` every day at {hour:02d}:{minute:02d} (Task Scheduler task {WIN_TASK}, "
            f"runs while you are logged on; log {log})")


def install_schedule(remove: bool, at: str) -> str:
    """A nightly `wiki nightly`: a LaunchAgent on macOS, a systemd user timer on Linux. The job gets
    today's PATH and WIKI_* settings, so it runs against the same wiki with the same runner."""
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", at)
    if not m:
        raise Usage("--at takes HH:MM, 24-hour local time")
    hour, minute = int(m.group(1)), int(m.group(2))
    files, log = schedule_files(), STATE / "logs/nightly.log"
    argv = [sys.executable, str(CODE / "wiki.py"), "nightly"]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),  # the runner and git must be findable at night
           **{k: v for k, v in sorted(os.environ.items()) if k.startswith("WIKI_")}}
    if not remove and any(re.search(r"[\x00-\x1f\x7f]", x) for x in [*argv, *env, *env.values(), str(log)]):
        raise Usage("a path, PATH or a WIKI_* setting holds a control character; the job file would be unsafe")
    if IS_WIN:
        return install_schedule_windows(remove, hour, minute, env, log)
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], capture_output=True)
        if remove:
            existed = files[0].exists()
            files[0].unlink(missing_ok=True)
            return "schedule: removed" if existed else "schedule: none installed"
        esc = lambda t: t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        log.parent.mkdir(parents=True, exist_ok=True)
        files[0].parent.mkdir(parents=True, exist_ok=True)
        files[0].write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>\n'
            f"  <key>Label</key><string>{LAUNCHD_LABEL}</string>\n"
            "  <key>ProgramArguments</key><array>" + "".join(f"<string>{esc(a)}</string>" for a in argv) + "</array>\n"
            "  <key>EnvironmentVariables</key><dict>"
            + "".join(f"<key>{esc(k)}</key><string>{esc(v)}</string>" for k, v in env.items()) + "</dict>\n"
            f"  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>{hour}</integer>"
            f"<key>Minute</key><integer>{minute}</integer></dict>\n"
            f"  <key>StandardOutPath</key><string>{esc(str(log))}</string>\n"
            f"  <key>StandardErrorPath</key><string>{esc(str(log))}</string>\n</dict></plist>\n")
        r = subprocess.run(["launchctl", "bootstrap", domain, str(files[0])], capture_output=True, text=True)
        if r.returncode != 0:
            files[0].unlink(missing_ok=True)  # nothing half-installed
            raise RuntimeError(f"launchctl bootstrap failed, no job installed: {r.stderr.strip()}")
        return f"schedule: `wiki nightly` every day at {hour:02d}:{minute:02d} (LaunchAgent {LAUNCHD_LABEL}; log {log})"
    ctl = ["systemctl", "--user"]

    def clear() -> bool:
        subprocess.run([*ctl, "disable", "--now", f"{SYSTEMD_UNIT}.timer"], capture_output=True)
        existed = any(f.exists() for f in files)
        for f in files:
            f.unlink(missing_ok=True)
        subprocess.run([*ctl, "daemon-reload"], capture_output=True)
        return existed

    if remove:
        return "schedule: removed" if clear() else "schedule: none installed"
    # systemd reads %, $ and quotes in unit files: escape them so a value stays one literal word
    unit = lambda t: '"' + t.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'
    files[0].parent.mkdir(parents=True, exist_ok=True)
    files[0].write_text("[Unit]\nDescription=wiki-memory nightly pass\n\n[Service]\nType=oneshot\n"
                        + "".join(f"Environment={unit(k + '=' + v)}\n" for k, v in env.items())
                        + "ExecStart=" + " ".join(unit(a).replace("$", "$$") for a in argv) + "\n")
    files[1].write_text("[Unit]\nDescription=wiki-memory nightly pass\n\n[Timer]\n"
                        f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n")
    for cmd in (["daemon-reload"], ["enable", "--now", f"{SYSTEMD_UNIT}.timer"]):
        r = subprocess.run([*ctl, *cmd], capture_output=True, text=True)
        if r.returncode != 0:
            clear()  # nothing half-installed
            raise RuntimeError(f"systemctl --user {' '.join(cmd)} failed, no job installed: {r.stderr.strip()}")
    return (f"schedule: `wiki nightly` every day at {hour:02d}:{minute:02d} (systemd user timer {SYSTEMD_UNIT}; "
            f"`journalctl --user -u {SYSTEMD_UNIT}` for output)")


INSTALL_TARGETS = ("bin", *HARNESSES, "skill", "schedule")


def cmd_install(args) -> int:
    """Wire the CLI into this machine: the `wiki` command, each agent's session-start hook and global
    instructions, the skill, the nightly job. With no target: the command, every agent found here and
    the skill (--remove: every agent's hook and the skill)."""
    bad = [t for t in args.targets if t not in INSTALL_TARGETS]
    if bad:
        raise Usage(f"unknown install target: {', '.join(bad)} (choose from {', '.join(INSTALL_TARGETS)})")
    targets, lines = list(args.targets), []
    if not targets:
        found = detect_harnesses()
        targets = [*HARNESSES, "skill"] if args.remove else ["bin", *found, "skill"]
        if not found and not args.remove:
            lines.append(f"no agent found ({', '.join(HARNESSES)}); name one to wire it anyway")
    if args.dry_run:
        lines.append(f"would {'remove' if args.remove else 'install'}: {', '.join(targets)}")
        out(args, {"targets": targets, "done": lines}, "\n".join(lines))
        return 0
    for t in targets:
        if t == "bin":
            lines.append(install_bin(args.remove))
        elif t == "schedule":
            lines.append(install_schedule(args.remove, args.at))
        elif t == "skill":
            lines.append(install_skill(args.remove))
        else:
            lines.append(install_claude(args.remove) if t == "claude-code" else install_agy(args.remove) if t == "agy"
                         else install_adapter(t, args.remove) if t in ADAPTERS else install_session_hook(t, args.remove))
            if t in GLOBAL_FILES and (args.remove or not args.no_instructions):
                lines.append(install_instructions(t, args.remove))
            if not args.remove and other_memory_hook(t):
                lines.append(other_memory_hook(t))
    out(args, {"targets": targets, "done": lines}, "\n".join(lines))
    return 0


SETTINGS = (
    ("WIKI_HOME", "~/.local/share/wiki-memory/wiki", "the data repo: pages, inbox, index, log"),
    ("WIKI_STATE", "~/.local/share/wiki-memory/state", "lock, logs, scratch copies, the import ledger"),
    ("WIKI_PROJECTS", "~/.claude/projects", "where Claude Code memory folders and sessions live"),
    ("WIKI_OMP_SESSIONS", "~/.omp/agent/sessions", "omp sessions for dream and bootstrap"),
    ("WIKI_DROID_SESSIONS", "~/.factory/sessions", "Droid sessions for dream and bootstrap"),
    ("WIKI_CODEX_SESSIONS", "~/.codex/sessions", "Codex sessions for dream and bootstrap"),
    ("WIKI_RUNNER", "first of claude, codex, omp on PATH", "the headless agent that does model passes"),
    ("WIKI_RUNNER_CMD", "", "a custom runner command with {prompt}, {cwd} and {model}"),
    ("WIKI_MODEL", "the runner's default", "model for every pass"),
    ("WIKI_IMPORT_MODEL", "WIKI_MODEL", "model for import and refresh"),
    ("WIKI_FOLD_MODEL", "WIKI_MODEL", "model for fold and merge passes"),
    ("WIKI_DREAM_MODEL", "WIKI_MODEL", "model for dream and bootstrap"),
    ("WIKI_EVAL_MODEL", "the runner's default", "model for notes-audit --judge and recall-eval questions"),
    ("WIKI_SEMANTIC", "1", "0: search by words only"),
    ("WIKI_SEMANTIC_TIMEOUT", "10", "seconds to wait for dejavu"),
    ("WIKI_DEJAVU", "dejavu on PATH", "dejavu executable for search"),
    ("WIKI_DEJAVU_HOME", "~", "home directory for dejavu"),
    ("WIKI_USER_NAMES", "", "comma-separated names for the user in pending items"),
    ("WIKI_HOSTS", "", "comma-separated machine names for pending items"),
    ("WIKI_TUI_THEME", "", "starting theme for the terminal browser"),
    ("WIKI_NIGHTLY", "sync,refresh,fold", "steps of the nightly pass: any of sync, refresh, dream, fold; empty for none"),
    ("WIKI_NOTES_ONLY", "", "1: this machine never runs a model pass"),
    ("WIKI_SANDBOX", "1", "0: run model passes without a sandbox"),
    ("WIKI_EXCLUDE", "~/.config/wiki-memory/exclude.txt", "project directories never read, one per line"),
    ("WIKI_GLOBAL_DIRS", "", "folders whose memory is about everything; imported first"),
    ("WIKI_UMBRELLA", "", "parent folders that hold many repos"),
    ("WIKI_BATCH_CHARS", "220000", "size of one import batch"),
    ("WIKI_MAX_TIME", "50m", "time limit of one import or fold run"),
    ("WIKI_DREAM_MAX_TIME", "60m", "time limit of one dream or bootstrap run"),
)


def cmd_config(args) -> int:
    """Show every setting with its value and where it comes from, or write one to the env file."""
    env_file = CONFIG / "env"
    known = {k for k, _, _ in SETTINGS}
    if args.action in ("set", "unset"):
        if args.key not in known:
            raise Usage(f"unknown setting {args.key}; `wiki config` lists them")
        if args.action == "set" and (args.value is None or re.search(r"[\x00-\x1f\x7f]", args.value)):
            raise Usage("config set KEY VALUE: one line, no control characters")
        lines = env_file.read_text().splitlines() if env_file.exists() else []
        lines = [line for line in lines if line.strip().partition("=")[0].strip() != args.key]
        if args.action == "set":
            value = args.value  # the loader strips blanks and one outer quote pair; wrap what that would change
            if value != value.strip() or (len(value) >= 2 and value[0] == value[-1] and value[0] in "'\""):
                value = f'"{value}"'
            lines.append(f"{args.key}={value}")
        env_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = env_file.with_name(f".env.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(lines) + ("\n" if lines else ""))
        tmp.replace(env_file)
        shadow = args.key in os.environ and args.key not in FROM_FILE
        out(args, {"file": str(env_file), "key": args.key, "value": args.value if args.action == "set" else None},
            f"{'set' if args.action == 'set' else 'unset'} {args.key} in {env_file}"
            + ("; the environment variable of the same name still wins in this shell" if shadow else "")
            + ("; re-run `wiki install schedule` so the nightly job gets it" if schedule_active() else ""))
        return 0
    rows = [{"key": k, "value": os.environ.get(k), "default": d, "help": h,
             "source": "env file" if k in FROM_FILE else "environment" if k in os.environ else "default"}
            for k, d, h in SETTINGS]
    text = [f"settings file: {env_file}" + ("" if env_file.exists() else " (not created yet)")]
    text += [f"  {r['key']:<20} {(r['value'] if r['value'] is not None else r['default'] or '(unset)'):<38} "
             f"{r['source']:<12} {r['help']}" for r in rows]
    out(args, {"file": str(env_file), "settings": rows}, "\n".join(text))
    return 0


def cmd_nightly(args) -> int:
    """The unattended pass: sync, re-import changed memory files, fold notes, sync. One line per step;
    a step that is busy, limited or failing never stops the next."""
    ensure_repo()
    bad = [x for x in NIGHTLY if x not in NIGHTLY_STEPS]
    if bad:
        raise Usage(f"WIKI_NIGHTLY has unknown steps: {', '.join(bad)} (choose from {', '.join(NIGHTLY_STEPS)})")
    remote = bool(git("remote", check=False).stdout.split()) and "sync" in NIGHTLY
    models = os.environ.get("WIKI_NOTES_ONLY") != "1"
    commands = {"refresh": ["import", "--refresh-all"], "dream": ["dream"], "fold": ["fold"]}
    steps = ([["sync"]] if remote else []) + [commands[x] for x in NIGHTLY_STEPS if x in commands and x in NIGHTLY and models]
    if remote and len(steps) > 1:
        steps.append(["sync"])
    worst, done = 0, []
    for step in steps:
        r = subprocess.run([sys.executable, str(CODE / "wiki.py"), *step], capture_output=True, text=True,
                           errors="replace", stdin=subprocess.DEVNULL)
        last = next((line for line in reversed((r.stdout + r.stderr).splitlines()) if line.strip()), "")
        what = {0: "ok", 4: "skipped, the lock is held", 5: "stopped on a provider limit"}.get(r.returncode,
                                                                                             f"failed (exit {r.returncode})")
        done.append({"step": " ".join(step), "rc": r.returncode, "last": last[:300]})
        print(f"[{datetime.now():%Y-%m-%d %H:%M}] wiki {' '.join(step)}: {what}; {last[:300]}", file=sys.stderr, flush=True)
        rank = {0: 0, 4: 1, 5: 2}.get(r.returncode, 3)  # failed outranks limited outranks busy
        if rank > {0: 0, 4: 1, 5: 2, 1: 3}[worst]:
            worst = r.returncode if r.returncode in (4, 5) else 1
    out(args, {"steps": done}, f"nightly: {len(done)} steps, {'all ok' if not worst else 'see the lines above'}")
    return worst


def cmd_doctor(args) -> int:
    """Is everything wired? One line per check; exit 1 when a required one fails."""
    checks: list[dict] = []

    def check(name: str, ok: Optional[bool], detail: str, fix: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, "fix": fix})

    have = (WIKI / ".git").exists()
    check("wiki", have, str(WIKI) + (f": {len(load_pages())} pages" if have else " missing"), "wiki init")
    exe = shutil.which({"custom": RUNNER_CMD[0] if RUNNER_CMD else "", "omp": split_command(os.environ.get("WIKI_OMP", "omp"))[0]}
                       .get(RUNNER, RUNNER)) if RUNNER else None
    notes_only = os.environ.get("WIKI_NOTES_ONLY") == "1"
    check("model runner", True if notes_only else bool(exe),
          "not needed (WIKI_NOTES_ONLY=1)" if notes_only else (f"{RUN_LABEL} ({exe})" if exe else "none found"),
          "install Claude Code, Codex or omp, or set WIKI_RUNNER / WIKI_RUNNER_CMD")
    box = None if IS_WIN else shutil.which("sandbox-exec" if sys.platform == "darwin" else "bwrap")
    off = os.environ.get("WIKI_SANDBOX", "1") == "0"
    check("sandbox", True if notes_only else (None if off else bool(box)),
          "off (WIKI_SANDBOX=0): model runs are unprotected" if off else (box or "none found"),
          "" if off else "wiki config set WIKI_SANDBOX 0   (Windows has no sandbox; model runs still use a scratch copy)" if IS_WIN
          else "install bubblewrap" if sys.platform != "darwin" else "")
    files = sum(len(p["files"]) + len(p["gated"]) for p in source_projects()) if have else 0
    covered = coverage()["pct"] if have and files else None
    check("memory files", True if files else None,
          f"{files} under {PROJECTS}, {covered}% listed on pages" if files else f"none under {PROJECTS}",
          "wiki import --all --dry-run" if files and covered != 100 else
          "" if files else "wiki bootstrap --dry-run   (pages from your session history), or just use `wiki note`")
    link = shutil.which("wiki")
    check("wiki on PATH", bool(link) or None, link or "not on PATH; hooks call the script by its full path",
          "wiki.py install bin")
    hooks = [HARNESSES[t][0] for t in HARNESSES if hook_installed(t)]
    check("session hook", bool(hooks) or None, ", ".join(hooks) or "no agent loads the wiki yet",
          "wiki install   (every agent found on this machine), or name one: " + ", ".join(HARNESSES))
    blocks = [t for t, f in GLOBAL_FILES.items() if f.exists() and BLOCK[0] in f.read_text(errors="replace")]
    check("instructions", bool(blocks) or None, ", ".join(blocks) or "no global instructions file has the wiki block",
          "wiki install claude-code   (writes the hook and the block)")
    check("nightly steps", True, ", ".join(NIGHTLY) or "none")
    sched = schedule_active()
    check("nightly job", sched or None, "registered" if sched else "not scheduled; notes are folded only when you run `wiki fold`",
          "wiki install schedule")
    if have:
        notes = pending_notes()
        last = max((c for c in (last_commit("^import "), last_commit("^note on "), last_commit("^fold ")) if c),
                   key=lambda c: c["date"], default=None)
        age, hours = "", 0
        if notes:
            try:
                hours = int((time.time() - min(datetime.fromisoformat(n["created"]).timestamp() for n in notes)) // 3600)
                age = f", oldest {hours} h"
            except ValueError:
                pass
        stale = hours > 48
        check("pending notes", None if stale else True, f"{len(notes)}{age}; last model pass or page note: "
              + (f"{last['date'][:16]}" if last else "never"), "wiki fold")
        if git("remote", check=False).stdout.split():
            ahead = git("rev-list", "--count", "@{u}..HEAD", check=False)
            check("sync", ahead.returncode == 0 or None,
                  f"{ahead.stdout.strip()} local commits not pushed" if ahead.returncode == 0 else "no upstream branch yet",
                  "wiki sync")
        else:
            check("sync", True, "no remote: this wiki lives on one machine")
        try:
            with Lock():
                check("lock", True, "free")
        except Locked:
            check("lock", None, "held: a model pass or sync is running")
    mark = {True: "ok  ", False: "FAIL", None: "note"}
    text = [f"{mark[c['ok']]}  {c['check']:<14} {c['detail']}" + (f"\n      fix: {c['fix']}" if c["ok"] is not True and c["fix"] else "")
            for c in checks]
    out(args, {"checks": checks}, "\n".join(text))
    return 1 if any(c["ok"] is False for c in checks) else 0


def dream_errors(work: Path, base: dict[str, str], baseline: set[str],
                 report: Path, report_json: Path, fact_baseline: dict) -> tuple[list[str], dict[str, str]]:
    errors = []
    destinations = {}
    try:
        if not plain_file(report) or not report.read_text().strip():
            errors.append("missing or empty Markdown report")
    except (OSError, UnicodeError):
        errors.append("unreadable Markdown report")
    try:
        data = json.loads(report_json.read_text()) if plain_file(report_json) else None
        if not isinstance(data, dict):
            errors.append("missing or invalid JSON report")
        else:
            destinations = merge_destinations(data.get("pageMerges", {}))
    except (OSError, ValueError):
        errors.append("invalid JSON report")
    except PromotionRejected as exc:
        errors.append(str(exc))
    root = work / "wiki/pages"
    inbox = work / "wiki/inbox"
    if (next(scratch_links(work), None) is not None or not root.is_dir() or not inbox.is_dir()
            or any(inbox.iterdir()) or any(not plain_file(p) for p in root.glob("*.md"))):
        return [*errors, "dream wrote outside the page contract or created links"], destinations
    proposed = load_pages(root)
    errors.extend(sorted(set(check_work(work, fact_baseline)["problems"]) - baseline))
    live = load_pages()
    changed = {s for s in base.keys() | proposed.keys()
               if s not in proposed or sha(proposed[s].text) != base.get(s)}
    for s in sorted(changed):
        p, cur = proposed.get(s), live.get(s)
        if (p and p.gated) or (cur and cur.gated):
            errors.append(f"cannot change gated page {s}")
        if (sha(cur.text) if cur else None) != base.get(s):
            errors.append(f"page changed during dream: {s}")
    paths = [*(f"pages/{s}.md" for s in sorted(changed & proposed.keys())), "index.md", "log.md"]
    dirty = git("--literal-pathspecs", "status", "--porcelain", "--ignored=matching", "--", *paths).stdout.splitlines()
    errors.extend(f"path has uncommitted edits: {row[3:]}" for row in dirty)
    return errors, destinations


def dream_pass(since: float, name: str, sessions: Optional[list[dict]] = None, dry_run: bool = False) -> dict:
    """One model run that reads the sessions in the manifest and updates pages. Takes the lock itself."""
    day = today()
    reports = STATE / "reports"
    report, report_json = reports / f"{name}.md", reports / f"{name}.json"
    manifest, sessions = dream_manifest(since, sessions)
    work = STATE / "work" / name
    values = dict(DATE=day, WORK=str(work), REPORT=str(report), REPORT_JSON=str(report_json), TRANSCRIPT=self_command("transcript"),
                  SCHEMA=schema_text(), MANIFEST=manifest, CHECK=self_command("_check", work))
    if dry_run:
        return {"date": day, "sessions": len(sessions), "report": str(report), "prompt": render("dream.md", **values)}
    log_file = STATE / "logs" / f"{name}.log"
    with Lock():
        reports.mkdir(parents=True, exist_ok=True)
        reports.mkdir(parents=True, exist_ok=True)
        snap = git("rev-parse", "HEAD").stdout.strip()
        with INTEGRATE:
            work, base = prepare_work(name)
        fact_baseline = load_fact_baseline(work)
        baseline = set(check_work(work, fact_baseline)["problems"])
        rc, secs = run_model(render("dream.md", **values), work, log_file, DREAM_MAX_TIME,
                             [report, report_json], kind="dream")
        check_limit(rc, log_file)
        errors, destinations = (([f"exit {rc}"], {}) if rc != 0 else
                                dream_errors(work, base, baseline, report, report_json, fact_baseline))
        res, new = empty_integration(), None
        if not errors:
            try:
                res = integrate(work, base, name, destinations=destinations, fact_baseline=fact_baseline)
            except PromotionRejected as exc:
                errors.append(str(exc))
        if not errors:
            failures = res.pop("errors", [])
            paths, units = integration_paths(res), res.pop("units", [])
            res.pop("proofs", None)
            if paths or not failures:
                append_log("dream", name, [f"{len(sessions)} sessions in manifest since {datetime.fromtimestamp(since):%Y-%m-%d %H:%M}",
                                           f"runner {model_used(log_file)}, {secs / 60:.1f} min, report {report}",
                                           *result_lines(res)])
                new = commit_paths(f"dream {name}", paths, metadata=True, operation=name, units=units)
            errors.extend(f"{f['path']}: {f['reason']}" for f in failures)
            if not errors:
                shutil.rmtree(work, ignore_errors=True)
        record_run({"kind": "dream", "batch": name, "rc": rc, "seconds": round(secs), "commit": new,
                    "errors": errors, "date": datetime.now().isoformat(timespec="seconds")})
    data = {"date": day, "name": name, "ok": not errors, "exit": rc, "minutes": round(secs / 60, 1),
            "sessions": len(sessions), "snapshot": snap, "commit": new, "operation": name if new else None,
            "report": str(report) if not errors else None, "changes": {k: v for k, v in res.items() if v},
            "added": len(res["added"]), "updated": len(res["updated"])}
    if errors:
        data.update(errors=errors, work=str(work), artifacts=[str(p) for p in (report, report_json) if plain_file(p)])
    return data


def cmd_dream(args) -> int:
    if not args.dry_run:
        require_writer("wiki dream")
        ensure_repo()
    since = time.time() - args.since_hours * 3600
    data = dream_pass(since, f"dream-{today()}-{os.urandom(8).hex()}", dry_run=args.dry_run)
    if args.dry_run:
        out(args, data, data["prompt"])
        return 0
    if not data["ok"]:
        out(args, data, f"dream {data['date']}: FAILED; {'; '.join(data['errors'])}; scratch: {data['work']}")
        return 5 if LIMIT.is_set() else 1
    out(args, data, f"dream {data['date']}: ok ({data['minutes']:.0f} min); +{data['added']} pages, "
                    f"~{data['updated']} updated; report {data['report']}"
                    + (f"; undo: `wiki undo {data['operation']}`" if data["commit"] else "; no changes"))
    return 0


SEED_PAGES = {
    "user-profile": ("User profile", "user", "Who the user is, how they work and what they prefer; loaded in every session.",
                     "Nothing is recorded yet. Facts about the user go here: role, background, how they like to work."),
    "feedback-working-style": ("Working style", "feedback", "Rules the user gave agents about how to work and reply; loaded in every session.",
                               "No rules are recorded yet. Each rule is one bold line, followed by **Why:** and **How to apply:** lines."),
}
INTERVIEW = (("user", "About you", "What do you do, and what are you mostly working on?"),
             ("feedback", "How to reply", "How should agents reply to you (length, tone, what comes first)?"),
             ("feedback", "Standing rules", "Which rules do you keep repeating to agents? One per line, or leave empty."))


def seed_pages() -> list[str]:
    """The two pages every session loads, so the first user and feedback facts have a home."""
    made = []
    for slug, (title, kind, summary, body) in SEED_PAGES.items():
        f = PAGES / f"{slug}.md"
        if any(p.kind == kind for p in load_pages().values()) or f.exists():
            continue
        f.write_text(dump_frontmatter({"title": title, "summary": summary, "kind": kind, "scope": "global",
                                       "tags": ["core"], "sources": [], "updated": today()}) + f"\n{body}\n")
        made.append(slug)
    return made


def cmd_bootstrap(args) -> int:
    """Start a wiki without memory files: read each project's recent agent sessions (one model run per
    project) and write its first pages. Asks first with --dry-run; reads nothing under excluded dirs."""
    ensure_repo()
    since = time.time() - args.days * 86400
    by_cwd: dict[str, list[dict]] = {}
    for sess in recent_sessions(since, excluded_dirs()):
        by_cwd.setdefault(sess["cwd"], []).append(sess)
    if args.project:
        want = resolve_cwd(args.project)
        by_cwd = {c: v for c, v in by_cwd.items() if c == want}
    plan = sorted(({"cwd": c, "sessions": sorted(v, key=lambda x: -x["mtime"])[:args.max_sessions], "found": len(v)}
                   for c, v in by_cwd.items()), key=lambda b: -b["found"])
    more, plan = max(0, len(plan) - args.max_projects), plan[:args.max_projects]
    kb = sum(x["kb"] for b in plan for x in b["sessions"])
    head = (f"{len(plan)} projects with agent sessions in the last {args.days} days; "
            f"{sum(len(b['sessions']) for b in plan)} sessions ({kb / 1024:.1f} MB of transcripts) would be read, "
            f"one model run per project, newest {args.max_sessions} sessions each"
            + (f"; {more} less active projects left out (--max-projects)" if more else ""))
    rows = [f"  {len(b['sessions']):>3} of {b['found']:<4} {b['cwd']}" for b in plan]
    none = "\nNo sessions found: start using the hook and `wiki note`; pages appear with the first `wiki fold`."
    if args.dry_run:
        hint = (none if not plan else "\nA run reads the dialogue only, in bounded slices, so it costs far less than the "
                "transcript sizes suggest: one measured project (6 sessions, a Haiku-class model) took 4 minutes and "
                "1.3 million tokens, 88% of them cached re-reads. Run without --dry-run to start, or try one project "
                "first with --project.")
        out(args, {"plan": [{"cwd": b["cwd"], "sessions": len(b["sessions"]), "found": b["found"]} for b in plan],
                   "transcriptKB": kb}, "\n".join([head, *rows]) + hint)
        return 0
    require_writer("wiki bootstrap")
    if not plan:  # nothing to read: the seed pages and the questions still give the first sessions something
        print(none.strip(), file=sys.stderr)
    with Lock():
        seeded = seed_pages()
        if seeded:
            append_log("bootstrap", "seed pages", [f"created {', '.join(seeded)}"])
            commit("bootstrap seed pages")
    stamp, results = datetime.now().strftime("%Y%m%d-%H%M%S"), []
    for n, b in enumerate(plan, 1):
        if LIMIT.is_set():
            break
        slug = re.sub(r"[^a-z0-9]+", "-", Path(b["cwd"]).name.lower()).strip("-") or "project"
        r = dream_pass(since, f"bootstrap-{stamp}-{n:02d}-{slug}", sessions=b["sessions"])
        results.append({"cwd": b["cwd"], **{k: r[k] for k in ("ok", "exit", "minutes", "added", "updated", "commit")}})
        print(f"[{datetime.now():%H:%M}] bootstrap {n}/{len(plan)} {b['cwd']}: {'ok' if r['ok'] else 'failed'}, "
              f"{r['minutes']} min, +{r['added']} pages ~{r['updated']}", file=sys.stderr, flush=True)
    asked = []
    if sys.stdin.isatty() and not args.json and not args.no_questions:
        print("\nThree questions, so the first sessions know you. Press Enter to skip one.")
        for kind, title, question in INTERVIEW:
            answer = input(f"{question}\n> ").strip()
            if answer:
                sub = argparse.Namespace(json=True, type=kind, title=title, body=answer, cwd=str(HOME), gated=None, page=None)
                with contextlib.redirect_stdout(open(os.devnull, "w")):
                    cmd_note(sub)
                asked.append(title)
    failed = [r["cwd"] for r in results if not r["ok"]]
    out(args, {"seeded": seeded, "runs": results, "notes": asked, "limited": LIMIT.is_set()},
        f"bootstrap: {len(results) - len(failed)} of {len(plan)} projects done, "
        f"+{sum(r['added'] for r in results)} pages" + (f"; failed: {', '.join(failed)}" if failed else "")
        + (f"; {limit_text()}" if LIMIT.is_set() else "")
        + (f"; saved {len(asked)} notes (fold them with `wiki fold`)" if asked else ""))
    return 5 if LIMIT.is_set() else (1 if failed else 0)


# ---- main --------------------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    p = argparse.ArgumentParser(prog="wiki", description=__doc__.split("\n\n")[0], parents=[common],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def verb(name, fn, help_):
        s = sub.add_parser(name, parents=[common], help=help_)
        s.set_defaults(fn=fn)
        return s

    verb("init", cmd_init, "create the data repo")
    verb("status", cmd_status, "page counts, last import/dream, git state, lint")
    verb("index", cmd_index, "print the index").add_argument("--cwd")
    s = verb("context", cmd_context, "session-start context block")
    s.add_argument("--cwd")
    s.add_argument("--budget-chars", type=int, default=16000,
                   help="hard cap on output chars (default 16000); below the minimal header, the header is "
                        "cut with a note and the exit code is 0")
    s.add_argument("--instructions", action="store_true",
                   help="prepend the recall and `wiki note` instructions an agent session needs "
                        "(about 2,300 chars on top of --budget-chars)")
    s = verb("read", cmd_read, "print pages")
    s.add_argument("--ungated-only", action="store_true")
    s.add_argument("slugs", nargs="+")
    s = verb("search", cmd_search, "ranked search (words + dejavu meaning by default)")
    s.add_argument("terms", nargs="+")
    s.add_argument("--cwd")
    s.add_argument("--gated", action="store_true")
    s.add_argument("-n", type=int, default=15)
    s.add_argument("--semantic", action=argparse.BooleanOptionalAction, default=None,
                   help="fuse dejavu's meaning search (default on when dejavu is on PATH; WIKI_SEMANTIC=0 or "
                        "--no-semantic for literal only)")
    s.add_argument("--read", type=positive_int, default=0, metavar="N",
                   help="also print the top N non-gated hits' pages as `wiki read` does: --read (N=1), "
                        "--read N or --read=N; put it after the terms when a term is a number")
    s = verb("backlinks", cmd_backlinks, "pages linking to a page")
    s.add_argument("--ungated-only", action="store_true")
    s.add_argument("slug")
    s = verb("graph", cmd_graph, "the pages and their [[links]] as one HTML page (gated pages left out)")
    s.add_argument("-o", "--output", help="file to write (default: graph.html in the state folder)")
    s.add_argument("--cwd", help="only global pages and this project's")
    s.add_argument("--anon", action="store_true", help="no titles, slugs or summaries: safe to post")
    s.add_argument("--title", default="wiki-memory", help="name shown on the page")
    s.add_argument("--open", action="store_true", help="open the page in the browser")
    s = verb("serve", cmd_serve, "local Wikipedia-style WebUI for pages, links, search and inbox")
    s.add_argument("--port", type=int, default=7890, help="port to bind (default: 7890; 0 for ephemeral)")
    s.add_argument("--host", default="127.0.0.1", help="host to bind (default: 127.0.0.1)")
    s.add_argument("--open", action="store_true", help="open the UI in the browser")
    s.add_argument("--gated", action="store_true", help="include gated pages and gated inbox notes")
    s = verb("tui", cmd_tui, "interactive Ratatui terminal browser for the wiki")
    s.add_argument("page", nargs="?", help="optional page slug to open first")
    s.add_argument("--gated", action="store_true", help="include gated pages")
    s.add_argument("--theme", help="initial colour theme name")
    verb("log", cmd_log, "recent log entries").add_argument("-n", type=int, default=10)
    verb("lint", cmd_lint, "check the wiki").add_argument("--fix", action="store_true")
    s = verb("history", cmd_history, "commits touching a page")
    s.add_argument("slug")
    s.add_argument("-n", type=int, default=20)
    verb("diff", cmd_diff, "uncommitted changes or a commit").add_argument("ref", nargs="?")
    s = verb("undo", cmd_undo, "revert a commit as a new commit")
    s.add_argument("ref")
    s.add_argument("--dry-run", action="store_true")
    s = verb("import", cmd_import, "(model) compile Claude memory into pages")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true")
    g.add_argument("--project", metavar="CWD", help="that project's files only, as batches proj-<hub>-N")
    g.add_argument("--gaps", action="store_true", help="import memory files no page lists yet")
    g.add_argument("--refresh", nargs="+", metavar="PATH",
                   help="re-import these memory files (<slug>/memory/<file>.md or absolute) whose content changed; "
                        "batches refresh-<YYYYMMDD-HHMMSS>-<rand>-N tell the model they supersede the pages")
    g.add_argument("--refresh-project", metavar="CWD",
                   help="refresh that project's files no page lists or whose content differs from the ingestion "
                        "ledger (state/ingested.json)")
    g.add_argument("--refresh-all", action="store_true",
                   help="--refresh-project for every project not in exclude.txt; gated files are re-copied verbatim")
    g.add_argument("--mark-ingested", action="store_true",
                   help="no model: record the current content hash of every memory file pages list")
    g.add_argument("--report", action="store_true", help="coverage report, no model")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--parallel", type=int, default=4)
    s.add_argument("--replan", action="store_true", help="rebuild the stored batch plan")
    s = verb("verify", cmd_verify, "how much exact detail from the memory files the pages hold (no model)")
    s.add_argument("--project", metavar="CWD")
    s.add_argument("-n", type=int, default=10, help="how many of the weakest files to list")
    s = verb("transcript", cmd_transcript, "a session file's dialogue, bounded (used by dream)")
    s.add_argument("path")
    s.add_argument("--max-chars", type=int, default=1500)
    s.add_argument("--budget-chars", type=int, default=12000)
    s.add_argument("--from-event", type=int, default=0)
    verb("doctor", cmd_doctor, "check the install: runner, sandbox, hooks, schedule, sync")
    s = verb("install", cmd_install, "wire the CLI into this machine")
    s.add_argument("targets", nargs="*", metavar="target",
                   help=f"{', '.join(INSTALL_TARGETS)}; none: bin, every agent found here and the skill")
    s.add_argument("--no-instructions", action="store_true",
                   help="only the hook: leave the agent's global instructions file alone")
    s.add_argument("--remove", action="store_true")
    s.add_argument("--dry-run", action="store_true", help="print the targets and change nothing")
    s.add_argument("--at", default="04:30", help="schedule: HH:MM local time (default 04:30)")
    s = verb("hook", cmd_hook, "the memory block in one agent's hook format (session-start hooks run this)")
    s.add_argument("format", choices=HOOK_FORMATS)
    s = verb("config", cmd_config, "show settings, or write one to the env file")
    s.add_argument("action", nargs="?", choices=("set", "unset"))
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?")
    s = verb("bootstrap", cmd_bootstrap, "(model) first pages from your agent session history")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--max-sessions", type=int, default=15, help="newest sessions read per project (default 15)")
    s.add_argument("--max-projects", type=int, default=20)
    s.add_argument("--project", metavar="CWD")
    s.add_argument("--no-questions", action="store_true")
    verb("nightly", cmd_nightly, "(model) the unattended pass: sync, refresh, fold, sync")
    s = verb("note", cmd_note, "save a fact for later folding (no model)")
    s.add_argument("--title", required=True)
    s.add_argument("--type", required=True, help="user | feedback | project | reference")
    s.add_argument("--cwd", help="project the fact belongs to (default: current directory)")
    s.add_argument("--body", help="note text (default: stdin)")
    s.add_argument("--gated", metavar="TRIGGER", help="keep out of context; read only when TRIGGER applies")
    s.add_argument("--page", metavar="SLUG", help="append the fact to this page now, verbatim, without a model")
    s = verb("notes", cmd_notes, "list pending agent notes")
    s.add_argument("--cwd")
    s.add_argument("--all", action="store_true")
    s = verb("notes-audit", cmd_notes_audit, "every note ever added: folded, thin, dropped or pending (git only)")
    s.add_argument("--since", metavar="DATE", help="only notes added on or after DATE (YYYY-MM-DD)")
    s.add_argument("--top", type=int, default=20, help="how many likely-lost notes to list (default 20)")
    s.add_argument("--judge", type=int, nargs="?", const=10, default=0, metavar="N",
                   help="(model) ask a model about the N most likely lost notes (default 10; never gated ones)")
    s.add_argument("--judge-model", default=EVAL_MODEL,
                   help="model for --judge (default: WIKI_EVAL_MODEL, else the runner's default)")
    s = verb("recall-eval", cmd_recall_eval, "how often context and search surface the page a folded note is on")
    s.add_argument("-n", type=positive_int, default=100, help="notes to ask about (default 100)")
    s.add_argument("--seed", default="recall-v1", help="sample seed (default recall-v1)")
    s.add_argument("--budget", type=positive_int, default=16000, help="context block budget in chars (default 16000)")
    s.add_argument("--no-dejavu", dest="dejavu", action="store_false", help="skip the dejavu and hybrid arms")
    s.add_argument("--no-generate", dest="generate", action="store_false",
                   help="ask only titles and cached questions; no model call")
    s.add_argument("--model", default=EVAL_MODEL,
                   help="model that writes the questions (default: WIKI_EVAL_MODEL, else the runner's default)")
    s = verb("pending", cmd_pending, "open work from pages and notes: needs you, agent can do, blocked on host")
    s.add_argument("--project", metavar="CWD", help="only items of pages and notes scoped to this project")
    s.add_argument("--mark-done", metavar="ID", help="close an item: saves a wiki note (pages are never edited); "
                                                    "the next fold removes the item")
    s.add_argument("--why", help="with --mark-done: what shows the item is done")
    verb("sync", cmd_sync, "commit notes, pull and push the shared wiki")
    verb("fold", cmd_fold, "(model) fold pending notes into pages").add_argument("--dry-run", action="store_true")
    s = verb("dream", cmd_dream, "(model) ingest recent sessions")
    s.add_argument("--since-hours", type=float, default=24)
    s.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("_redact-since", parents=[common])
    s.add_argument("since")
    s.set_defaults(fn=cmd_redact_since)
    s = sub.add_parser("_check", parents=[common])
    s.add_argument("work")
    s.set_defaults(fn=cmd_check)
    return p


def positive_int(s: str) -> int:
    if not re.fullmatch(r"-?\d+", s) or int(s) < 1:
        raise argparse.ArgumentTypeError(f"needs a whole number of 1 or more, got {s!r}")
    return int(s)


def hoist_search_read(argv: list[str]) -> list[str]:
    """
    `wiki search` takes `--read`, `--read N` or `--read=N` anywhere: they move to the end, where
    argparse cannot mistake a term for N or stop collecting terms at them. A bare `--read` takes
    the next token as N only when it is a whole number (`-1` and `0` are refused later); write
    `--read` after the terms when a term is a number.
    """
    verb = next((i for i, a in enumerate(argv) if not a.startswith("-")), None)
    if verb is None or argv[verb] != "search":
        return argv
    rest, tail, spec, i = [], [], None, verb + 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            tail = argv[i:]
            break
        if a.startswith("--read="):
            spec = a[7:]
        elif a == "--read":
            nxt = argv[i + 1] if i + 1 < len(argv) else ""
            if re.fullmatch(r"-?\d+", nxt):
                spec, i = nxt, i + 1
            else:
                spec = "1"
        else:
            rest.append(a)
        i += 1
    return argv[:verb + 1] + rest + ([f"--read={spec}"] if spec is not None else []) + tail


def main(argv: list[str]) -> int:
    args = parser().parse_args(hoist_search_read(argv))
    if threading.current_thread() is threading.main_thread() and args.fn not in (cmd_hook, cmd_serve, cmd_tui):
        signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        return args.fn(args)
    except Usage as e:
        out(args, {"error": str(e)}, f"wiki: {e}")
        return 2
    except Locked:
        out(args, {"error": "locked"}, "another import/dream/undo holds the lock")
        return 4
    except RuntimeError as e:
        out(args, {"error": str(e)}, f"wiki: {e}")
        return 1


if __name__ == "__main__":
    # installed as `pending` too (a symlink to this file): that name is `wiki pending`
    sys.exit(main((["pending"] if Path(sys.argv[0]).name == "pending" else []) + sys.argv[1:]))
