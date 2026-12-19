"""Local Wikipedia-style HTTP server for wiki-memory (`wiki serve`)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import stat
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_SNIPPET_RE = re.compile(r"\s+")


def _read_markdown(path: Path) -> str:
    # Pin the file for both frontmatter and body, and never follow a symlink.
    if os.name == "nt":  # no O_NOFOLLOW: refuse links and junctions (reparse points) before opening
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("symlink")
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError("not a regular file")
        return f.read()


def _make_snippet(text: str, terms: list[str], radius: int = 90) -> str:
    flat = _SNIPPET_RE.sub(" ", text).strip()
    if not flat:
        return ""
    low = flat.lower()
    pos = -1
    for t in terms:
        i = low.find(t)
        if i != -1 and (pos == -1 or i < pos):
            pos = i
    if pos == -1:
        return flat[: radius * 2] + ("..." if len(flat) > radius * 2 else "")
    start = max(0, pos - radius)
    end = min(len(flat), pos + radius + 40)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(flat) else ""
    return prefix + flat[start:end].strip() + suffix


class WikiData:
    """Thread-safe read-only view of the live wiki directory."""

    def __init__(self, wiki_mod: Any, include_gated: bool = False):
        self.wiki = wiki_mod
        self.include_gated = include_gated

    def _visible_pages(self) -> tuple[dict[str, Any], set[str]]:
        # The CLI cache defers reading the body; a concurrent rewrite can pair
        # old (open) frontmatter with a new gated body. Parse one snapshot here.
        hidden = set()
        visible = {}
        for path in self.wiki.PAGES.glob("*.md"):
            slug = path.stem
            if not self.wiki.SLUG_OK.fullmatch(slug):
                continue
            try:
                page = self.wiki.Page(path, text=_read_markdown(path))
            except OSError:
                continue
            if page.gated and not self.include_gated:
                hidden.add(slug)
                continue
            visible[slug] = page
        return visible, hidden

    def _backlink_map(self, pages: dict[str, Any]) -> dict[str, list[str]]:
        back: dict[str, list[str]] = {s: [] for s in pages}
        for slug, page in pages.items():
            for target in set(page.links()):
                if target in back and target != slug:
                    back[target].append(slug)
        for s in back:
            back[s].sort()
        return back

    def index_payload(self) -> dict[str, Any]:
        pages, hidden = self._visible_pages()
        back = self._backlink_map(pages)
        by_kind: dict[str, int] = {}
        rows = []
        for slug, p in sorted(pages.items()):
            kind = p.kind or "topic"
            by_kind[kind] = by_kind.get(kind, 0) + 1
            out_links = {t for t in p.links() if t != slug and t not in hidden}
            rows.append({
                "slug": slug,
                "title": p.title,
                "summary": p.summary,
                "kind": kind,
                "updated": str(p.meta.get("updated") or ""),
                "tags": p.meta.get("tags") if isinstance(p.meta.get("tags"), list) else [],
                "gated": bool(p.gated),
                "linkCount": len(out_links),
                "backlinkCount": len(back.get(slug, ())),
            })
        inbox = self.inbox_payload()["notes"]
        return {
            "pages": rows,
            "counts": {
                "total": len(rows),
                "byKind": by_kind,
                "inbox": len(inbox),
                "gatedHidden": len(hidden),
            },
            "gatedEnabled": self.include_gated,
        }

    def page_payload(self, raw_slug: str) -> dict[str, Any] | None:
        slug = self.wiki.link_target(raw_slug)
        if not self.wiki.SLUG_OK.fullmatch(slug):
            return None
        pages, hidden = self._visible_pages()
        page = pages.get(slug)
        if page is None:
            return None
        back = self._backlink_map(pages)
        out_links = []
        seen: set[str] = set()
        for target in page.links():
            if target in seen or target == slug or target in hidden:
                continue
            seen.add(target)
            tp = pages.get(target)
            out_links.append({
                "slug": target,
                "title": tp.title if tp else target,
                "summary": tp.summary if tp else "",
                "kind": tp.kind if tp else "",
                "exists": tp is not None,
            })
        backlinks = [
            {
                "slug": s,
                "title": pages[s].title,
                "summary": pages[s].summary,
                "kind": pages[s].kind or "topic",
            }
            for s in back.get(slug, ())
        ]
        history = []
        try:
            r = self.wiki.git("log", "-12", "--format=%H%x09%cI%x09%s", "--", f"pages/{slug}.md", check=False)
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    parts = line.split("\t", 2)
                    if len(parts) == 3:
                        history.append({"commit": parts[0][:7], "date": parts[1][:16], "subject": parts[2]})
        except OSError:
            pass
        sources = page.meta.get("sources") if isinstance(page.meta.get("sources"), list) else []
        return {
            "slug": slug,
            "title": page.title,
            "summary": page.summary,
            "kind": page.kind or "topic",
            "updated": str(page.meta.get("updated") or ""),
            "tags": page.meta.get("tags") if isinstance(page.meta.get("tags"), list) else [],
            "scope": page.scope,
            "gated": bool(page.gated),
            "sources": [str(s) for s in sources],
            "body": page.body,
            "links": out_links,
            "backlinks": backlinks,
            "history": history,
        }

    def search_payload(self, query: str, kind: str = "", limit: int = 40) -> dict[str, Any]:
        pages, _ = self._visible_pages()
        terms = [t.lower() for t in query.strip().split() if t.strip()]
        if not terms:
            return {"query": query, "results": []}
        scored = []
        for slug, p in pages.items():
            if kind and (p.kind or "topic") != kind:
                continue
            slug_l = slug.lower()
            title_l = p.title.lower()
            sum_l = p.summary.lower()
            body_l = p.body.lower()
            score = 0
            matched_all = True
            for t in terms:
                pts = 0
                if t == slug_l:
                    pts += 120
                elif t in slug_l:
                    pts += 50
                if t in title_l:
                    pts += 40
                if t in sum_l:
                    pts += 20
                bc = body_l.count(t)
                if bc:
                    pts += min(bc * 3, 24)
                if pts == 0:
                    matched_all = False
                score += pts
            if score > 0:
                if matched_all:
                    score += 60
                snippet = _make_snippet(p.body, terms) if any(t in body_l for t in terms) else p.summary
                scored.append((score, slug, {
                    "slug": slug,
                    "title": p.title,
                    "summary": p.summary,
                    "kind": p.kind or "topic",
                    "updated": str(p.meta.get("updated") or ""),
                    "snippet": snippet,
                    "score": score,
                }))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return {"query": query, "results": [item for _, _, item in scored[:limit]]}

    def inbox_payload(self) -> dict[str, Any]:
        notes = []
        for n in self.wiki.pending_notes(read_text=_read_markdown):
            if n.get("gated") and not self.include_gated:
                continue
            notes.append({
                "file": n.get("file", ""),
                "title": n.get("title", ""),
                "type": n.get("type", ""),
                "cwd": n.get("cwd", ""),
                "host": n.get("host", ""),
                "created": n.get("created", ""),
                "gated": bool(n.get("gated")),
                "body": n.get("body", ""),
            })
        return {"notes": notes}

    def recent_payload(self) -> dict[str, Any]:
        pages, hidden = self._visible_pages()
        link_counts = {p.slug: len(set(p.links()) - hidden - {p.slug}) for p in pages.values()}
        back = self._backlink_map(pages)
        recent = sorted(
            pages.values(),
            key=lambda p: (str(p.meta.get("updated") or ""), p.slug),
            reverse=True,
        )[:14]
        hubs = sorted(
            pages.values(),
            key=lambda p: (len(back.get(p.slug, ())), link_counts[p.slug], p.slug),
            reverse=True,
        )[:12]
        return {
            "recent": [
                {
                    "slug": p.slug,
                    "title": p.title,
                    "summary": p.summary,
                    "kind": p.kind or "topic",
                    "updated": str(p.meta.get("updated") or ""),
                }
                for p in recent
            ],
            "hubs": [
                {
                    "slug": p.slug,
                    "title": p.title,
                    "summary": p.summary,
                    "kind": p.kind or "topic",
                    "backlinkCount": len(back.get(p.slug, ())),
                    "linkCount": link_counts[p.slug],
                }
                for p in hubs
            ],
        }


def make_handler(data: WikiData, html_path: Path, bind_host: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self) -> None:
            nonce = secrets.token_urlsafe(18)
            raw = html_path.read_bytes().replace(b"<script>", f'<script nonce="{nonce}">'.encode(), 1)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", f"default-src 'none'; script-src 'nonce-{nonce}'; "
                             "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                             "base-uri 'none'; form-action 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            # Loopback binding alone does not protect against browser DNS rebinding.
            headers = self.headers.get_all("Host", [])
            expected_port = self.server.server_address[1]
            host, _, port = (headers[0] if len(headers) == 1 else "").lower().partition(":")
            allowed = host == bind_host.lower() or (bind_host == "127.0.0.1" and host == "localhost")
            if bind_host in ("", "0.0.0.0"):
                try:
                    allowed = host == "localhost" or bool(ipaddress.IPv4Address(host))
                except ValueError:
                    allowed = False
            if not allowed or (port or "80") != str(expected_port):
                self._send_json({"error": "invalid host"}, HTTPStatus.BAD_REQUEST)
                return
            if not self.path.startswith("/"):
                self._send_json({"error": "invalid request path"}, HTTPStatus.BAD_REQUEST)
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/index":
                self._send_json(data.index_payload())
                return
            if path == "/api/inbox":
                self._send_json(data.inbox_payload())
                return
            if path == "/api/recent":
                self._send_json(data.recent_payload())
                return
            if path == "/api/search":
                q = (qs.get("q") or [""])[0]
                kind = (qs.get("kind") or [""])[0]
                self._send_json(data.search_payload(q, kind=kind))
                return
            if path.startswith("/api/page/"):
                slug = urllib.parse.unquote(path[len("/api/page/"):])
                payload = data.page_payload(slug)
                if payload is None:
                    self._send_json({"error": "not found", "slug": slug}, HTTPStatus.NOT_FOUND)
                else:
                    self._send_json(payload)
                return
            if path == "/" or path in ("/inbox", "/recent") or path.startswith("/page/"):
                self._send_html()
                return
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    return Handler


def create_server(wiki_mod: Any, host: str = "127.0.0.1", port: int = 7890, include_gated: bool = False) -> ThreadingHTTPServer:
    html_path = Path(__file__).resolve().parent / "serve.html"
    data = WikiData(wiki_mod, include_gated=include_gated)
    return ThreadingHTTPServer((host, port), make_handler(data, html_path, host))
