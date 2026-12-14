"""`wiki recall-eval`: how often memory surfaces the page that holds a fact an agent saved.

The answer key comes from git history (notes_audit): every agent note that a fold placed on a page, with its
facts still there, is a question whose answer is that page. Each note is asked two ways: its own title (what an
agent that remembers the subject types) and a plain-words question a model wrote once from the note (cached in
state/evals/recall-questions.json, so later runs are free and comparable). Every retrieval arm then ranks pages
and the report counts how often a gold page comes back in the top k:

- context: the session-start block for the note's project (`wiki context`): gold page loaded whole, or listed;
- keyword: `wiki search` with the query's words;
- grep: pages ranked by how many query words they hold, then by occurrences (a grep-and-read agent);
- dejavu: `dejavu memory search` (keyword plus embeddings), wiki hits only;
- hybrid: what `wiki search --semantic` returns (keyword and dejavu fused by reciprocal rank).

Writes nothing to the wiki; the question cache and the report go to the state folder.
"""
from __future__ import annotations

import hashlib
import json
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional

import notes_audit as na

KS = (1, 3, 5, 10)
QUERY_KINDS = ("title", "question")
STOP = set("""a an and are as at be been but by can could did do does for from has have how i if in into is it its
of on or our should so than that the their them then there these they this to was we were what when where which
who why will with would you your about after any all also between both each few more most other over same some
such through under until up very via""".split())
WORD = re.compile(r"[\w][\w./~-]*[\w]|\w")

QUESTION_PROMPT = """Below is a fact an AI coding agent saved to its memory. Write the one question a later agent
session would type into a memory search when it needs this fact. Plain words, under 20 words. You may name the
tool, host or project the fact is about, but do not copy the note's title, and do not copy its numbers, dates,
paths, commands or code. Answer with the question only, on one line.

# Note: {title}

{body}
"""


def sample_notes(notes: list[dict], pages: dict, n: int, seed: str) -> list[dict]:
    """Folded, non-gated agent notes whose cited pages all exist and still hold the facts; a stable sample."""
    pool = [x for x in notes if x["class"] == "folded" and not x["gated"] and x["kind"] in ("plain", "page")
            and x["cited"] and all(s in pages and not pages[s].gated for s in x["cited"])
            and x["facts"] >= na.FACT_MIN and x["title"].strip()]
    pool.sort(key=lambda x: hashlib.sha1((seed + x["file"]).encode()).hexdigest())
    return pool[:n]


def load_cache(path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str) and v.strip()} if isinstance(data, dict) else {}


def write_question(w, note: dict, model: str) -> Optional[str]:
    prompt = QUESTION_PROMPT.format(title=note["title"], body=note["body"][:6000])
    text = w.ask_model(prompt, model)
    lines = [ln.strip().strip('"') for ln in (text or "").splitlines() if ln.strip()]
    q = lines[-1] if lines else ""
    return q if 3 <= len(q) <= 300 else None


def words(q: str) -> list[str]:
    return list(dict.fromkeys(t for t in (m.lower() for m in WORD.findall(q)) if len(t) >= 3 and t not in STOP))


def grep_rank(q: str, texts: dict[str, str], k: int) -> list[str]:
    ts = words(q)
    scored = []
    for slug, text in texts.items():
        found = [text.count(t) for t in ts]
        hit = sum(c > 0 for c in found)
        if hit:
            scored.append((-hit, -sum(found), slug))
    return [s for *_, s in sorted(scored)[:k]]


def rank_of(ranked: Optional[list[str]], gold: set[str]) -> Optional[int]:
    if ranked is None:
        return None
    return next((i for i, s in enumerate(ranked, 1) if s in gold), 0)


def summarize(ranks: list[Optional[int]]) -> dict:
    valid = [r for r in ranks if r is not None]
    if not valid:
        return {"n": 0}
    res = {"n": len(valid), **{f"hit@{k}": round(sum(0 < r <= k for r in valid) / len(valid), 3) for k in KS}}
    res["mrr"] = round(sum(1 / r for r in valid if r) / len(valid), 3)
    return res


ARMS = ("keyword", "grep", "dejavu", "hybrid")


def run(args, w) -> int:
    notes, world = na.collect(w)
    na.classify(w, notes, world)
    pages = world["pages"]
    sample = sample_notes(notes, pages, args.n, args.seed)
    if not sample:
        raise w.Usage("no folded notes to ask about")
    cache_file = w.STATE / "evals" / "recall-questions.json"
    cache = load_cache(cache_file)
    todo = [x for x in sample if x["file"] not in cache] if args.generate else []
    if todo:
        with ThreadPoolExecutor(4) as pool:
            for x, q in zip(todo, pool.map(lambda x: write_question(w, x, args.model), todo)):
                if q:
                    cache[x["file"]] = q
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
    texts = {s: (p.title + "\n" + p.summary + "\n" + p.body).lower() for s, p in pages.items() if not p.gated}
    k = max(KS)
    contexts = {cwd: w.build_context(cwd, args.budget) for cwd in {x["cwd"] or str(w.HOME) for x in sample}}
    def ask(x: dict) -> dict:
        gold = set(x["cited"])
        cwd = x["cwd"] or str(w.HOME)
        ctx = contexts[cwd]
        index = ctx["text"].partition("\n\n## Index\n")[2].partition("\n\n## Pages\n")[0]
        row = {"file": x["file"], "title": x["title"], "cwd": cwd, "gold": sorted(gold),
               "context": {"loaded": bool(gold & (set(ctx["pagesIncluded"]) - set(ctx["truncated"]))),
                           "listed": any(line.startswith(f"- [[{s}]]") for s in gold for line in index.splitlines())},
               "queries": {}}
        for kind in QUERY_KINDS:
            q = x["title"] if kind == "title" else cache.get(x["file"])
            if not q:
                continue
            arms = {"keyword": [h["slug"] for h in w.search(q.split(), None, False, k, semantic=False)],
                    "grep": grep_rank(q, texts, k), "dejavu": None, "hybrid": None}
            secs = 0.0
            if args.dejavu:
                t0 = time.monotonic()
                dj, err = w.dejavu_search(" ".join(q.lower().split()), 2 * k)  # the query fuse_semantic sends
                secs = time.monotonic() - t0
                if err is None and w.search_terms(q.split()):
                    arms["dejavu"] = [s for s in dj if s in texts][:k]
                    arms["hybrid"] = [h["slug"] for h in w.search(
                        q.split(), None, False, k, semantic=True, semantic_hits=dj)]
            row["queries"][kind] = {"q": q, "dejavuSeconds": round(secs, 2),
                                    "ranks": {a: rank_of(r, gold) for a, r in arms.items()}}
        return row

    with ThreadPoolExecutor(4 if args.dejavu else 1) as pool:
        rows = list(pool.map(ask, sample))

    data = {"date": datetime.now().isoformat(timespec="seconds"), "n": len(rows), "budget": args.budget,
            "head": na.git(w, "log", "-1", "--format=%h %cs").strip(),
            "context": {"loaded": round(sum(r["context"]["loaded"] for r in rows) / len(rows), 3),
                        "listed": round(sum(r["context"]["listed"] for r in rows) / len(rows), 3)},
            "arms": {kind: {a: summarize([r["queries"][kind]["ranks"][a] for r in rows if kind in r["queries"]])
                            for a in ARMS} for kind in QUERY_KINDS},
            "rows": rows}
    secs = [q["dejavuSeconds"] for r in rows for q in r["queries"].values() if q["dejavuSeconds"]]
    if secs:
        data["dejavuMedianSeconds"] = round(statistics.median(secs), 2)
    lines = [f"recall eval: {len(rows)} folded notes, wiki {data['head']}",
             f"context block ({args.budget} chars): gold page loaded {data['context']['loaded']:.0%}, "
             f"listed in the index {data['context']['listed']:.0%}"]
    for kind in QUERY_KINDS:
        lines += ["", f"query = {kind}" + ("" if kind == "title" else " (model-written)"),
                  f"  {'arm':<8} {'n':>4} " + " ".join(f"{'hit@' + str(k_):>7}" for k_ in KS) + f" {'mrr':>6}"]
        for a in ARMS:
            s = data["arms"][kind][a]
            if not s["n"]:
                lines.append(f"  {a:<8}    - (not run)")
                continue
            lines.append(f"  {a:<8} {s['n']:>4} " + " ".join(f"{s[f'hit@{k_}']:>7.0%}" for k_ in KS)
                         + f" {s['mrr']:>6.3f}")
    if secs:
        lines.append(f"\ndejavu median {data['dejavuMedianSeconds']} s per query")
    report = w.STATE / "reports" / f"recall-eval-{datetime.now():%Y%m%d-%H%M%S}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(data, indent=1) + "\n")
    lines.append(f"report: {report}")
    w.out(args, {k_: v for k_, v in data.items() if k_ != "rows"} | {"report": str(report)}, "\n".join(lines))
    return 0
