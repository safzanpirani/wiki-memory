"""`wiki notes-audit`: did every note agents saved reach a page?

Reads the data repo's git history only (`git log`, `git cat-file`); it never writes to the repo. Every
note ever added to inbox/ and every page note committed straight onto a page (`note on <slug>: ...`)
gets one class:

  pending               still in inbox/
  gated, done, conflict  handled on purpose
  undone                removed, or its citation removed, by a `wiki undo` commit
  superseded            not cited, and a later note with the same title (or naming its file) replaced it
  folded                cited in a page's `sources`, and most of its distinctive tokens are on those pages
  folded-thin           cited, but most of its distinctive tokens are missing from the citing pages
  page-target-mismatch  a `page:` note cited on pages other than the one it named
  dropped               gone from inbox/, cited nowhere, not gated: the commit that deleted it is named

An import handoff note (`<slug>--<batch>.md`, kind target) counts as cited when a page lists every memory
file it carries in `sources`. Facts are checked without a model: dates, numbers, paths, identifiers, URLs
and code spans in the note that appear on fewer than COMMON of all pages, looked up in the citing pages'
current text. `--judge N` asks a model about N of the most likely lost notes (never a gated one).

Gated notes and pages are only counted: no title, text, file name or slug that carries a trigger is printed.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Optional

FACT_MIN = 4    # notes with fewer distinctive tokens are not judged thin
THIN = 0.5      # folded-thin: under half of the note's tokens on its citing pages
COMMON = 0.2    # a token on more than a fifth of all pages is not distinctive
CLASSES = ("pending", "folded", "folded-thin", "page-target-mismatch", "dropped", "superseded", "undone",
           "gated", "done", "conflict")
LOST = ("dropped", "folded-thin")
GATED_NAME = "(gated)"
GATED_PAGE = "(gated page)"

NOTE_REF = re.compile(r"note/([\w.-]+\.md)")
NOTE_NAME = re.compile(r"_agent--(\d{8})-(\d{6})-(.+)-[0-9a-f]{6}\.md$")
PAGE_NOTE_HEAD = re.compile(r"^## (.+) \((\d{4}-\d{2}-\d{2})\)\s*$")
FACT_SPAN = re.compile(r"`([^`\n]{3,80})`|https?://[^\s<>()\[\]`'\"]+")
FACT_WORD = re.compile(r"[\w~./@:%+#=-]+")
THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")
CLOCK = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")  # a time of day is when, not what
STOP = {"e.g", "i.e", "etc", "a.m", "p.m", "and/or", "n/a", "w/o"}
SUPERSEDE = re.compile(r"(?i)supersed|replac|correct|obsolete|outdated|retract|no longer|wrong")


# ---- git ---------------------------------------------------------------------------------------

def git(w, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(w.WIKI), "-c", "core.quotePath=false", *args],
                       capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args[:3])}: {r.stderr.strip()}")
    return r.stdout


class Blobs:
    """Many blobs through one `git cat-file --batch`."""

    def __init__(self, w):
        self.p = subprocess.Popen(["git", "-C", str(w.WIKI), "cat-file", "--batch"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def read(self, oid: str) -> Optional[str]:
        self.p.stdin.write(oid.encode() + b"\n")
        self.p.stdin.flush()
        head = self.p.stdout.readline().split()
        if len(head) < 3:
            return None
        data = self.p.stdout.read(int(head[2]))
        self.p.stdout.read(1)
        return data.decode(errors="replace")

    def close(self) -> None:
        self.p.stdin.close()
        self.p.wait()


def commits(out: str):
    """Split `git log --format=\\x01%H\\x1f%cI\\x1f%s` output into (commit, its lines)."""
    for chunk in out.split("\x01")[1:]:
        head, _, rest = chunk.partition("\n")
        sha, when, subject = head.split("\x1f", 2)
        yield {"commit": sha[:10], "date": when, "subject": subject}, rest.splitlines()


def inbox_history(w):
    """(commit, status, blob, file) for every add, change and delete under inbox/, oldest first."""
    out = git(w, "log", "--reverse", "--no-renames", "--raw", "--no-abbrev",
              "--format=\x01%H\x1f%cI\x1f%s", "--", "inbox")
    for c, lines in commits(out):
        for line in lines:
            if not line.startswith(":") or "\t" not in line:
                continue
            meta, path = line.split("\t", 1)
            parts = meta.split()
            name = path.removeprefix("inbox/")
            if "/" in name or not name.endswith(".md"):
                continue
            status = parts[4][0]
            yield c, status, parts[3] if status != "D" else parts[2], name


def page_history(w):
    """Citation changes and page-note bodies from every commit under pages/, oldest first.
    Returns (cite events: [(commit, note, slug, +1|-1)], page notes: {file: record}). A page note's
    `rewrittenBy` is the last commit that removed its `## <title> (<date>)` heading without adding it back."""
    out = git(w, "log", "--reverse", "--no-renames", "-p", "-U0", "--format=\x01%H\x1f%cI\x1f%s", "--", "pages")
    events, page_notes, heads = [], {}, {}
    for c, lines in commits(out):
        slug, in_hunk, added = None, False, defaultdict(list)
        delta, head_delta = Counter(), Counter()
        for line in lines:
            if line.startswith("diff --git "):
                slug, in_hunk = Path(line.rsplit(" b/", 1)[-1]).stem, False
                continue
            if line.startswith("@@"):
                in_hunk = True
                continue
            if not in_hunk or not line[:1] in "+-":
                continue
            sign = 1 if line[0] == "+" else -1
            if sign > 0:
                added[slug].append(line[1:])
            if m := PAGE_NOTE_HEAD.match(line[1:]):
                head_delta[m[1], m[2]] += sign
            for ref in NOTE_REF.findall(line):
                delta[ref, slug] += sign
        for (ref, s), d in sorted(delta.items()):
            if d:
                events.append((c, ref, s, 1 if d > 0 else -1))
        for key, d in head_delta.items():
            if d < 0:
                heads[key] = c
            elif d > 0:
                heads.pop(key, None)
        if c["subject"].startswith("note on ") and ":" in c["subject"]:
            target = c["subject"][len("note on "):].split(":", 1)[0].strip()
            new = [ref for (ref, s), d in delta.items() if s == target and d > 0]
            lines_ = added.get(target, [])
            head = next((i for i, x in enumerate(lines_) if PAGE_NOTE_HEAD.match(x)), None)
            if len(new) == 1 and head is not None:
                m = PAGE_NOTE_HEAD.match(lines_[head])
                page_notes[new[0]] = {"title": m[1], "created": m[2], "page": target, "commit": c,
                                      "body": "\n".join(lines_[head + 1:]).strip()}
    for pn in page_notes.values():
        pn["rewrittenBy"] = heads.get((pn["title"], pn["created"]))
    return events, page_notes


def head_pages(w):
    """{slug: Page} at HEAD, read from git, plus the committed page redirects."""
    pages, blobs = {}, Blobs(w)
    try:
        for line in git(w, "ls-tree", "-r", "HEAD", "--", "pages").splitlines():
            meta, path = line.split("\t", 1)
            if path.endswith(".md") and path.count("/") == 1:
                text = blobs.read(meta.split()[2]) or ""
                pages[Path(path).stem] = w.Page(Path(path), text)
    finally:
        blobs.close()
    try:
        redirects = json.loads(git(w, "show", f"HEAD:{w.PAGE_REDIRECTS}"))
    except (RuntimeError, ValueError):
        redirects = {}
    return pages, redirects if isinstance(redirects, dict) else {}


# ---- facts -------------------------------------------------------------------------------------

def is_fact(t: str) -> bool:
    if DATE.fullmatch(t):
        return True
    if NUMBER.fullmatch(t):
        return sum(ch.isdigit() for ch in t) >= 2 and not CLOCK.fullmatch(t)
    if "/" in t:  # a path, a file, or an owner/repo with more than lowercase letters (not and/or, on/off)
        return t.startswith(("~/", "/", "./", "../")) or "." in t.rsplit("/", 1)[-1] or bool(re.search(r"[\dA-Z_-]", t))
    if not any(ch.isalpha() for ch in t):
        return False
    if re.fullmatch(r"[a-z]+-[a-z]+", t):  # English compounds (self-edit, hard-coded), not identifiers
        return False
    return bool("_" in t or re.search(r"[A-Za-z]\.[A-Za-z0-9]|\w-\w|[a-z][A-Z]", t)
                or (re.search(r"\d", t) and re.search(r"[A-Za-z]", t)) or (t.isupper() and len(t) >= 3))


def flat(text: str) -> str:
    """Lowercased, one space between words, no thousands separators: how facts are looked up."""
    return THOUSANDS.sub("", " ".join(text.split()).lower())


def fact_tokens(text: str) -> set[str]:
    """Distinctive-looking tokens of a text: code spans, URLs, dates, numbers, paths, identifiers."""
    text = THOUSANDS.sub("", text)
    found = {" ".join((m[1] or m[0]).split()).lower() for m in FACT_SPAN.finditer(text)}
    for m in FACT_WORD.finditer(text):
        t = m[0].strip(".,:;=+#@%-")
        if t.startswith("~") and not t.startswith("~/"):
            t = t.lstrip("~")
        if len(t) >= 3 and t.lower() not in STOP and is_fact(t):
            found.add(t.lower())
    return found


class Corpus:
    """Current pages as flat text plus token sets, an inverted index and document frequency."""

    def __init__(self, pages: dict):
        self.pages = pages
        self.text = {s: flat(p.body) + " " + p.title.lower() for s, p in pages.items()}
        self.tokens = {s: fact_tokens(p.body) for s, p in pages.items()}
        self.index = defaultdict(set)
        for s, toks in self.tokens.items():
            for t in toks:
                self.index[t].add(s)
        self.limit = max(3, COMMON * len(pages))

    def distinctive(self, facts: set[str]) -> list[str]:
        return sorted(t for t in facts if len(self.index.get(t, ())) <= self.limit)

    def on(self, slug: str, fact: str) -> bool:
        return fact in self.tokens.get(slug, ()) or fact in self.text.get(slug, "")

    def coverage(self, slugs, facts: list[str]) -> tuple[Optional[float], list[str]]:
        if not facts:
            return None, []
        missing = [f for f in facts if not any(self.on(s, f) for s in slugs)]
        return 1 - len(missing) / len(facts), missing

    def candidates(self, facts: list[str], skip=(), k: int = 3) -> list[tuple[str, float]]:
        """The k pages (not in skip) holding the largest share of the facts, best first: an IDF-ranked
        shortlist from the token index, then an exact lookup on each."""
        score = Counter()
        n = len(self.pages) or 1
        for f in facts:
            hits = self.index.get(f, ())
            for s in hits:
                score[s] += math.log(n / len(hits))
        shortlist = sorted((s for s in score if s not in skip), key=lambda s: (-score[s], s))[:2 * k + 2]
        ranked = [(s, self.coverage([s], facts)[0]) for s in shortlist]  # sorted() keeps the IDF order on ties
        return sorted((r for r in ranked if r[1] > 0), key=lambda r: -r[1])[:k]


# ---- notes -------------------------------------------------------------------------------------

def name_parts(name: str) -> tuple[str, str]:
    """(host, created ISO) from an agent note's file name; empty when it has none."""
    m = NOTE_NAME.match(name)
    if not m:
        return "", ""
    d, t = m[1], m[2]
    return m[3], f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:]}"


def is_gated_note(w, name: str, text: str, meta: dict, title: str) -> bool:
    """Fails closed like the import: a trigger in the frontmatter, the name, the title or the first 20 lines,
    or a handoff/conflict note for a gated-* page."""
    return bool(w.note_gate_of(meta) or w.GATE.search(name.replace("-", " ")) or w.GATE.search(title)
                or w.GATE.search("\n".join(text.splitlines()[:20]))
                or (not name.startswith(w.NOTE_PREFIX) and name.startswith("gated-")))


def collect(w) -> tuple[list[dict], dict]:
    pages, redirects = head_pages(w)
    events, page_notes = page_history(w)
    notes, blobs = {}, Blobs(w)
    try:
        for c, status, blob, name in inbox_history(w):
            n = notes.get(name)
            if status == "A" and n is None:
                text = blobs.read(blob) or ""
                meta, verbatim, _ = w.parse_frontmatter(text)
                body = verbatim.strip()
                shape = w.note_kind(name, text, meta, body)
                title = str(meta.get("title") or Path(name).stem)
                host, created = name_parts(name)
                notes[name] = n = {
                    "file": name, "source": "inbox", "shape": shape.value,
                    "kind": shape.value,
                    "title": title, "type": str(meta.get("type") or ""),
                    "host": str(meta.get("host") or host), "cwd": str(meta.get("cwd") or ""),
                    "created": str(meta.get("created") or created or c["date"]),
                    "page": meta.get("page") if isinstance(meta.get("page"), str) else None,
                    "gated": is_gated_note(w, name, text, meta, title), "body": body, "chars": len(body),
                    "carries": sorted(set(w.SOURCE_REF.findall(text))) if shape.value == "target" else [],
                    "added": c, "deleted": None, "rewrittenBy": None}
                if shape.value in ("target", "conflict"):
                    n["page"] = name.split("--")[0]
            elif status == "A":
                n["deleted"] = None  # re-added (an undo or a re-sync)
            elif status == "D" and n is not None:
                n["deleted"] = c
    finally:
        blobs.close()
    for name, pn in page_notes.items():
        if name in notes:
            continue
        host, created = name_parts(name)
        notes[name] = {"file": name, "source": "page-note", "shape": "page", "kind": "page", "title": pn["title"],
                       "type": "", "host": host, "cwd": "", "created": created or pn["created"], "page": pn["page"],
                       "gated": False, "body": pn["body"], "chars": len(pn["body"]), "carries": [],
                       "added": pn["commit"], "deleted": None, "rewrittenBy": pn["rewrittenBy"]}
    pending = {Path(p).name for p in git(w, "ls-tree", "--name-only", "HEAD", "inbox/").splitlines()}
    cited_now = defaultdict(set)
    for s, p in pages.items():
        for src in p.sources:
            if src.startswith("note/"):
                cited_now[src[5:]].add(s)
    first_cite, last_uncite, live = {}, {}, defaultdict(set)
    for c, ref, s, d in events:
        if d > 0:
            first_cite.setdefault(ref, c)
            live[ref].add(s)
        else:
            live[ref].discard(s)
            if not live[ref]:
                last_uncite[ref] = c
    for n in notes.values():
        f = n["file"]
        n["pending"] = f in pending
        n["citedEver"] = f in first_cite
        n["uncitedBy"] = last_uncite.get(f) if f not in cited_now and f in first_cite else None
        n["cited"] = sorted(cited_now.get(f, ()))
        if n["shape"] == "target" and n["carries"]:  # an import handoff: cited where its memory files are
            holders = [{s for s, p in pages.items() if src in p.sources} for src in n["carries"]]
            if all(holders):
                target = resolve(n["page"], redirects, pages)
                n["cited"] = sorted(set().union(*holders, {target} if target in pages else set()))
    return list(notes.values()), {"pages": pages, "redirects": redirects}


def resolve(slug: Optional[str], redirects: dict, pages: dict) -> Optional[str]:
    seen = set()
    while slug and slug not in pages and slug in redirects and slug not in seen:
        seen.add(slug)
        slug = redirects[slug]
    return slug


def coverage_at(blobs: Blobs, commit: str, slugs, facts: list[str]) -> Optional[float]:
    """Share of `facts` on the pages `slugs` as they were at `commit` (None when none of them existed)."""
    texts = [t for s in slugs if s != GATED_PAGE and (t := blobs.read(f"{commit}:pages/{s}.md")) is not None]
    if not texts or not facts:
        return None
    flats = [(flat(t), fact_tokens(t)) for t in texts]
    return round(sum(any(f in toks or f in ft for ft, toks in flats) for f in facts) / len(facts), 2)


def classify(w, notes: list[dict], world: dict) -> Corpus:
    pages, redirects = world["pages"], world["redirects"]
    corpus, blobs = Corpus(pages), Blobs(w)
    gated_pages = {s for s, p in pages.items() if p.gated or s.startswith("gated-")}
    by_title = defaultdict(list)
    for n in notes:
        if not n["gated"]:
            by_title[re.sub(r"\W+", " ", n["title"].lower()).strip()].append(n)
    for n in notes:
        n["facts"], n["coverage"], n["coverageAnywhere"], n["missing"], n["best"], n["reason"] = 0, None, None, [], None, ""
        cls = None
        if n["pending"]:
            cls = "pending"
        elif n["gated"]:
            cls = "gated"
        elif n["shape"] in ("done", "conflict"):
            cls = n["shape"]
        elif any(c and c["subject"].startswith("undo ") for c in (n["deleted"], n["uncitedBy"])):
            cls = "undone"
        if cls:
            n["class"] = cls
            continue
        own_date = n["created"][:10]
        facts = corpus.distinctive({t for t in fact_tokens(n["title"] + "\n" + n["body"]) if t != own_date})
        n["facts"] = len(facts)
        cited = n["cited"]
        if cited:
            n["coverage"], n["missing"] = corpus.coverage(cited, facts)
        others = corpus.candidates(facts, skip=set(cited))
        if others:
            n["best"] = {"page": others[0][0], "coverage": round(others[0][1], 2)}
        # where the facts are now, wherever a later pass moved them: the citing pages plus the 3 best others
        n["coverageAnywhere"] = (round(corpus.coverage([*cited, *(s for s, _ in others)], facts)[0], 2)
                                 if facts else None)
        if cited:
            target = resolve(n["page"], redirects, pages) if n["shape"] == "page" else None
            if target and target not in cited:
                n["class"] = "page-target-mismatch"
                n["reason"] = (f"named page {n['page']}" + (f" (now {target})" if target != n["page"] else "")
                               + ("" if target in pages else ", which does not exist"))
            elif n["coverage"] is not None and n["facts"] >= FACT_MIN and n["coverage"] < THIN:
                n["class"] = "folded-thin"
                n["coverageAtFold"] = 1.0 if n["source"] == "page-note" else None
                if n["deleted"]:
                    n["coverageAtFold"] = coverage_at(blobs, n["deleted"]["commit"], cited, facts)
            else:
                n["class"] = "folded"
            continue
        later = [m for m in by_title.get(re.sub(r"\W+", " ", n["title"].lower()).strip(), ())
                 if m is not n and m["created"] > n["created"]]
        stem = Path(n["file"]).stem
        mention = next((m for m in notes if m is not n and not m["gated"] and m["created"] > n["created"]
                        and stem in m["body"] and SUPERSEDE.search(m["body"])), None)
        if later or mention:
            n["class"] = "superseded"
            n["reason"] = f"by {(later or [mention])[0]['file']}"
        else:
            n["class"] = "dropped"
            if n["uncitedBy"]:
                n["reason"] = f"citation removed by {n['uncitedBy']['commit']} {n['uncitedBy']['subject']}"
            elif n["deleted"]:
                n["reason"] = "deleted from inbox, never cited"
            else:
                n["reason"] = "never cited"
    for n in notes:
        if n["class"] not in LOST:
            n["score"] = 0.0
        else:
            # nothing found anywhere scores highest; facts that sit on some other page score low
            anywhere = n["coverageAnywhere"]
            n["score"] = round((1 - anywhere if anywhere is not None and n["facts"] >= FACT_MIN else 0.5)
                               + (0.5 if n["class"] == "dropped" else 0.0), 3)
        if n["best"] and n["best"]["page"] in gated_pages:
            n["best"] = {**n["best"], "page": GATED_PAGE}
        n["cited"] = [GATED_PAGE if s in gated_pages else s for s in n["cited"]]
    blobs.close()
    return corpus


# ---- judge -------------------------------------------------------------------------------------

JUDGE_PROMPT = """You check whether a fact an agent saved reached a wiki page. Below is one saved note and the
wiki page(s) it should be on. Answer with one line of JSON and nothing else:
{{"verdict": "present" | "partly" | "missing", "page": "<slug that holds most of it, or empty>", "missing": "<the note's facts no page holds, under 30 words>"}}
"present": every fact in the note is on a page (reworded is fine). "partly": some facts are. "missing": none or almost none.

# Note: {title} ({created})

{body}

{pages}
"""


def judge(w, sample: list[dict], world: dict, corpus: Corpus, model: str, workers: int = 4) -> None:
    pages = world["pages"]

    def ask(n: dict) -> None:
        slugs = [s for s in n["cited"] if s in pages]
        if n["best"] and n["best"]["page"] in pages:
            slugs.append(n["best"]["page"])
        if not slugs:
            slugs = [s for s, _ in Counter({s: sum(corpus.on(s, f) for f in corpus.distinctive(
                fact_tokens(n["body"]))) for s in pages}).most_common(3)]
        slugs = [s for s in dict.fromkeys(slugs) if not pages[s].gated and not s.startswith("gated-")][:3]
        block = "\n\n".join(f"# Page {s}\n\n{pages[s].body[:12000]}" for s in slugs) or "(no candidate page)"
        prompt = JUDGE_PROMPT.format(title=n["title"], created=n["created"][:10], body=n["body"][:8000], pages=block)
        text = w.ask_model(prompt, model)
        if text is None:
            n["judge"] = {"verdict": "error", "error": f"{w.RUNNER or 'no runner'} run failed"}
            return
        m = re.search(r"\{.*\}", text, re.S)
        try:
            v = json.loads(m[0]) if m else {}
        except ValueError:
            v = {}
        verdict = str(v.get("verdict") or "").lower()
        if verdict not in ("present", "partly", "missing"):
            found = re.search(r"\b(present|partly|missing)\b", text)
            verdict = found[1] if found else "error"
        n["judge"] = {"verdict": verdict, "page": str(v.get("page") or ""), "missing": str(v.get("missing") or ""),
                      "pages": slugs, **({"error": text[-300:]} if verdict == "error" else {})}

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(ask, sample))


# ---- report ------------------------------------------------------------------------------------

def week(n: dict) -> str:
    try:
        y, wk, _ = date.fromisoformat(n["added"]["date"][:10]).isocalendar()
        return f"{y}-W{wk:02d}"
    except ValueError:
        return "?"


def size_bucket(n: dict) -> str:
    c = n["chars"]
    return "<1k" if c < 1000 else "1-3k" if c < 3000 else "3-8k" if c < 8000 else ">8k"


def public(n: dict) -> dict:
    """A note as the report shows it: gated notes keep only counts-safe fields."""
    keep = ("file", "source", "kind", "type", "host", "created", "page", "cited", "citedEver", "class", "reason",
            "facts", "coverage", "coverageAtFold", "coverageAnywhere", "missing", "best", "chars", "score", "added",
            "deleted", "uncitedBy", "rewrittenBy", "judge")
    d = {k: n.get(k) for k in keep if k in n}
    d["title"] = n["title"]
    if n["gated"]:
        d = {k: d[k] for k in ("kind", "host", "created", "class", "chars", "added", "deleted") if k in d}
        d["added"] = {**d["added"], "subject": d["added"]["subject"] if d["added"]["subject"].startswith("notes")
                      else GATED_NAME}
        d["gated"] = True
    if d.get("coverage") is not None:
        d["coverage"] = round(d["coverage"], 2)
    d["missing"] = d.get("missing", [])[:8]
    return d


def table(rows: dict, cols: list[str], label: str) -> list[str]:
    width = max([22, *(len(k) + 2 for k in rows)])
    out = [f"{label:<{width}}{'total':>7}" + "".join(f"{c[:11]:>12}" for c in cols)]
    for key in sorted(rows):
        r = rows[key]
        out.append(f"{key:<{width}}{sum(r.values()):>7}" + "".join(f"{r.get(c, 0):>12}" for c in cols))
    return out


def commit_label(c: dict) -> str:
    return f"{c['date'][:10]} {c['commit'][:7]} {c['subject'][:28]}"


def report(notes: list[dict], head: str, top: int) -> tuple[dict, str]:
    classes = Counter(n["class"] for n in notes)
    cols = [c for c in CLASSES if classes.get(c)]
    by_host, by_week, by_size, by_kind, by_fold = (defaultdict(Counter) for _ in range(5))
    for n in notes:
        by_host[n["host"] or "?"][n["class"]] += 1
        by_week[week(n)][n["class"]] += 1
        by_size[size_bucket(n)][n["class"]] += 1
        by_kind[f"{n['source']}/{n['kind']}"][n["class"]] += 1
        if n["deleted"] and not n["pending"]:
            by_fold[commit_label(n["deleted"])][n["class"]] += 1
    deleters = Counter(f"{n['deleted']['commit']} {n['deleted']['subject']}" for n in notes
                       if n["class"] == "dropped" and n["deleted"])
    rewriters = Counter(commit_label(n["rewrittenBy"]) for n in notes
                        if n["class"] == "folded-thin" and n["rewrittenBy"])
    lost = sorted((n for n in notes if n["class"] in LOST and not n["gated"]),
                  key=lambda n: (-n["score"], n["added"]["date"]))
    gated = Counter(f"{n['kind']}:{n['class']}" for n in notes if n["gated"])
    thin = [n for n in notes if n["class"] == "folded-thin" and n.get("coverageAtFold") is not None]
    thin_at_fold = sum(n["coverageAtFold"] < THIN for n in thin)
    moved = sum(n["class"] == "folded-thin" and (n["coverageAnywhere"] or 0) >= THIN for n in notes)
    data = {"head": head, "notes": len(notes), "classes": dict(classes), "byHost": by_host, "byWeek": by_week,
            "bySize": by_size, "byKind": by_kind, "byFoldCommit": by_fold, "droppedBy": dict(deleters.most_common()),
            "thinAtFold": thin_at_fold, "thinnedLater": len(thin) - thin_at_fold, "thinFoundElsewhere": moved,
            "pageNotesRewrittenBy": dict(rewriters.most_common()),
            "gated": dict(gated), "lost": [public(n) for n in lost[:top]],
            "all": [public(n) for n in sorted(notes, key=lambda n: n["added"]["date"])]}
    lines = [f"notes-audit at {head}: {len(notes)} notes "
             f"({sum(n['source'] == 'inbox' for n in notes)} inbox, {sum(n['source'] == 'page-note' for n in notes)} "
             "committed straight onto a page)", "",
             "class                  count"]
    lines += [f"{c:<22}{classes[c]:>6}" for c in CLASSES if classes.get(c)]
    lines += ["", *table(by_kind, cols, "source/kind"), "", *table(by_host, cols, "host"), "",
              *table(by_week, cols, "week added"), "", *table(by_size, cols, "note size")]
    if by_fold:
        lines += ["", *table(by_fold, cols, "commit that removed it from inbox/")]
    if thin:
        lines += ["", f"folded-thin when folded: {thin_at_fold} of {len(thin)}; thinned by a later rewrite: "
                      f"{len(thin) - thin_at_fold}; most facts found on uncited pages: {moved}"]
    if rewriters:
        lines += ["", "commits that rewrote a verbatim page note away (thin page notes):"]
        lines += [f"  {v:>4}  {k}" for k, v in rewriters.most_common(10)]
    if gated:
        lines += ["", "gated notes (counted only): " + ", ".join(f"{k} {v}" for k, v in sorted(gated.items()))]
    if deleters:
        lines += ["", "commits that deleted dropped notes:"]
        lines += [f"  {v:>4}  {k}" for k, v in deleters.most_common(15)]
    if lost:
        lines += ["", f"most likely lost (top {min(top, len(lost))} of {len(lost)}):"]
        for i, n in enumerate(lost[:top], 1):
            where = []
            if n["deleted"]:
                where.append(f"deleted by {n['deleted']['commit'][:7]} {n['deleted']['subject'][:30]}")
            if n["cited"]:
                where.append(f"cited on {', '.join(n['cited'][:2])}")
            if n.get("coverageAtFold") is not None:
                where.append(f"{n['coverageAtFold']:.0%} at fold")
            if n["rewrittenBy"]:
                where.append(f"rewritten by {n['rewrittenBy']['commit'][:7]} {n['rewrittenBy']['subject'][:30]}")
            if n["best"]:
                where.append(f"best other page {n['best']['page']} {n['best']['coverage']:.0%}")
            if n["reason"]:
                where.append(n["reason"])
            if n.get("judge"):
                where.append(f"judge: {n['judge']['verdict']}")
            cov = f"{n['coverage']:.0%} of {n['facts']}" if n["coverage"] is not None else f"{n['facts']} facts"
            if n["coverageAnywhere"] is not None:
                where.append(f"{n['coverageAnywhere']:.0%} anywhere")
            lines.append(f"{i:>3}. {n['score']:.2f} {n['class']:<12} {cov:<11} {n['created'][:10]} {n['host'][:10]:<10} "
                         f"{n['title'][:80]}")
            lines.append("       " + "; ".join(where))
    return data, "\n".join(lines)


def run(args, w) -> int:
    """Entry point for `wiki notes-audit` (`w` is the wiki module)."""
    if args.since:
        try:
            date.fromisoformat(args.since)
        except ValueError:
            raise w.Usage(f"--since {args.since}: not a YYYY-MM-DD date")
    notes, world = collect(w)
    corpus = classify(w, notes, world)
    if args.since:
        notes = [n for n in notes if n["added"]["date"][:10] >= args.since]
    if args.judge:
        sample = sorted((n for n in notes if n["class"] in LOST and not n["gated"]),
                        key=lambda n: (-n["score"], n["added"]["date"]))[:args.judge]
        judge(w, sample, world, corpus, args.judge_model)
    head = git(w, "log", "-1", "--format=%h %cs").strip()
    data, text = report(notes, head, args.top)
    if args.judge:
        verdicts = Counter(n["judge"]["verdict"] for n in notes if n.get("judge"))
        data["judged"] = dict(verdicts)
        text += (f"\n\njudge ({w.label(args.judge_model)}): "
                 + ", ".join(f"{k} {v}" for k, v in verdicts.most_common()))
    w.out(args, data, text)
    return 0
