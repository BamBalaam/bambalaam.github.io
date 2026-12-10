"""MkDocs hook: render StoryGraph shelves in place of HTML-comment placeholders.

- ``<!-- storygraph -->`` becomes the "currently reading" shelf: full-size book
  covers (each linking to its book page) laid out horizontally, with a short
  intro line above them.
- ``<!-- storygraph-read -->`` becomes a "recently read" shelf of smaller
  covers, taken from the most recent entries of the "books read" page.

Configuration lives under ``extra.storygraph`` in mkdocs.yml::

    extra:
      storygraph:
        username: bambalaam          # required
        base_url: https://app.thestorygraph.com   # optional
        intro_message: "Click a cover to open the book on The StoryGraph."  # optional
        empty_message: "Nothing on the nightstand right now."  # optional
        read_limit: 12               # optional; max covers on the recently-read shelf

The page sits behind a Cloudflare challenge that rejects non-browser TLS
fingerprints, so fetching uses ``curl_cffi`` browser impersonation when it is
installed. Any fetch/parse failure is logged as a warning and falls back to the
cached result (``data/storygraph/<username>-<shelf>.json``, committed to the
repo) rather than breaking the build.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from typing import Any

try:
    from curl_cffi import requests as curl_requests
except ImportError:  # optional; see _fetch
    curl_requests = None

log = logging.getLogger("mkdocs.hooks.storygraph")

PLACEHOLDER = "<!-- storygraph -->"
READ_PLACEHOLDER = "<!-- storygraph-read -->"
DEFAULT_BASE_URL = "https://app.thestorygraph.com"
DEFAULT_INTRO_MESSAGE = "Click a cover to open the book on The StoryGraph."
DEFAULT_EMPTY_MESSAGE = "No books to show right now."
DEFAULT_READ_LIMIT = 12
DEFAULT_CACHE_TTL = 3600  # seconds; StoryGraph rate-limits repeated build-time fetches
TIMEOUT = 20

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

_BOOK_PATH_RE = re.compile(r"^/books/[0-9a-fA-F-]+$")
_ALT_BY_AUTHOR_RE = re.compile(r"\s+by\s+.+$")


class _CurrentlyReadingParser(HTMLParser):
    """Extract cover, title and book path from each ``.book-pane`` on the page.

    Each top-level ``.book-pane`` div carries a ``data-book-id`` and contains a
    cover ``<a href="/books/ID"><img></a>`` followed by an ``<h3>`` whose first
    ``/books/`` anchor holds the title. Nested/mobile duplicates share the same
    book id, so we only open one record per pane and keep the first values seen.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.books: list[dict[str, str]] = []
        self._depth = 0
        self._book: dict[str, Any] | None = None
        self._book_depth: int | None = None
        self._in_h3 = 0
        self._in_title_anchor = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}

        if tag == "div":
            self._depth += 1
            if (
                self._book is None
                and "book-pane" in a.get("class", "").split()
                and a.get("data-book-id")
            ):
                self._book = {
                    "cover": None,
                    "title": None,
                    "path": None,
                    "alt": None,
                }
                self._book_depth = self._depth
            return

        if self._book is None:
            return

        if tag == "img" and self._book["cover"] is None:
            if a.get("src"):
                self._book["cover"] = a["src"]
            if a.get("alt") and not self._book["alt"]:
                self._book["alt"] = a["alt"]
        elif tag == "a":
            href = a.get("href", "")
            if self._book["path"] is None and _BOOK_PATH_RE.match(href):
                self._book["path"] = href
            if self._in_h3 and self._book["title"] is None and _BOOK_PATH_RE.match(href):
                self._in_title_anchor = True
        elif tag == "h3":
            self._in_h3 += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._in_title_anchor = False
        elif tag == "h3" and self._in_h3:
            self._in_h3 -= 1
        elif tag == "div":
            if self._book is not None and self._depth == self._book_depth:
                self._finalize_book()
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title_anchor and self._book is not None:
            text = data.strip()
            if text:
                self._book["title"] = ((self._book["title"] or "") + " " + text).strip()

    def _finalize_book(self) -> None:
        book = self._book
        self._book = None
        self._book_depth = None
        if book is None:
            return
        if not book["title"] and book["alt"]:
            book["title"] = _ALT_BY_AUTHOR_RE.sub("", book["alt"]).strip()
        # A book is only usable if we can both name it and link to it.
        if book["cover"] and book["title"] and book["path"]:
            self.books.append(
                {
                    "cover": book["cover"],
                    "title": book["title"],
                    "path": book["path"],
                }
            )


_sessions: dict[tuple[str, str], Any] = {}


def _session(target: str, warmup_url: str | None) -> Any:
    """Return a curl_cffi session for ``target``, warmed up once per build.

    Some pages (notably ``/currently-reading/``) are served a Cloudflare
    managed challenge unless the request already carries the app's
    ``_storygraph_session`` cookie. Other pages (profile, books-read) are not
    challenged and hand that cookie out, so we visit one first and reuse the
    session for every shelf.
    """
    key = (target, warmup_url or "")
    sess = _sessions.get(key)
    if sess is None:
        sess = curl_requests.Session(impersonate=target)
        if warmup_url:
            try:
                sess.get(warmup_url, timeout=TIMEOUT)
            except Exception as exc:
                log.info("storygraph: warm-up fetch of %s failed (%s)", warmup_url, exc)
        _sessions[key] = sess
    return sess


def _fetch_impersonated(url: str, warmup_url: str | None = None) -> str | None:
    """Fetch with a real browser TLS fingerprint via curl_cffi.

    Cloudflare's challenge keys on the TLS handshake, not the headers, so a
    plain urllib request gets a 403 whatever User-Agent it sends.
    """
    for target in ("chrome", "firefox", "safari"):
        try:
            resp = _session(target, warmup_url).get(url, timeout=TIMEOUT)
        except Exception as exc:  # curl_cffi raises its own error hierarchy
            log.warning("storygraph: could not fetch %s as %s (%s)", url, target, exc)
            continue
        if resp.status_code == 200:
            return resp.text
        log.info("storygraph: HTTP %s fetching %s as %s", resp.status_code, url, target)
    return None


def _fetch_urllib(url: str) -> str | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("storygraph: could not fetch %s (%s)", url, exc)
        return None


def _fetch(url: str, warmup_url: str | None = None) -> str | None:
    if curl_requests is not None:
        body = _fetch_impersonated(url, warmup_url)
    else:
        log.info("storygraph: curl_cffi not installed; plain urllib is usually blocked")
        body = _fetch_urllib(url)
    if body is None:
        return None

    if "book-pane" not in body:
        # Almost certainly the Cloudflare "Just a moment..." challenge page.
        log.warning("storygraph: no books found in response from %s (blocked?)", url)
        return None
    return body


def _cache_path(config: Any, username: str, shelf: str) -> str:
    # Kept outside .cache/ (which CI's actions/cache restores over the checkout)
    # so the committed copy is always the one a CI build falls back to.
    project_root = os.path.dirname(config.get("config_file_path") or os.getcwd())
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", username)
    return os.path.join(project_root, "data", "storygraph", f"{safe}-{shelf}.json")


def _read_cache(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("books"), list):
        return data
    return None


def _write_cache(path: str, books: list[dict[str, str]]) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"fetched_at": time.time(), "books": books}, fh)
    except OSError as exc:
        log.warning("storygraph: could not write cache %s (%s)", path, exc)


def _get_books(
    config: Any, base_url: str, username: str, shelf: str, cache_ttl: int
) -> list[dict[str, str]]:
    """Return the books on a shelf page (``currently-reading`` or ``books-read``),
    preferring a fresh cache and falling back to a stale cache when the live
    fetch is blocked."""
    cache_file = _cache_path(config, username, shelf)
    cached = _read_cache(cache_file)

    if cached is not None and (time.time() - cached.get("fetched_at", 0)) < cache_ttl:
        return cached["books"]

    body = _fetch(f"{base_url}/{shelf}/{username}", f"{base_url}/profile/{username}")
    if body is not None:
        parser = _CurrentlyReadingParser()
        parser.feed(body)
        _write_cache(cache_file, parser.books)
        return parser.books

    if cached is not None:
        log.info("storygraph: using stale %s cache for %s (live fetch unavailable)", shelf, username)
        return cached["books"]

    return []


def _build_shelf(books: list[dict[str, str]], base_url: str, modifier: str = "") -> str:
    cards = []
    for book in books:
        href = _escape(base_url + book["path"])
        title = _escape(book["title"])
        cover = _escape(book["cover"])
        cards.append(
            f"""    <article class="storygraph-book">
      <a class="storygraph-cover" href="{href}" target="_blank" rel="noopener" title="{title}">
        <img src="{cover}" alt="Cover of {title}" loading="lazy">
      </a>
    </article>"""
        )

    classes = "storygraph-shelf" + (f" storygraph-shelf--{modifier}" if modifier else "")
    return f'<div class="{classes}">\n' + "\n".join(cards) + "\n</div>"


def _build_html(
    books: list[dict[str, str]], base_url: str, intro_message: str, empty_message: str
) -> str:
    if not books:
        return f'<p class="storygraph-empty">{empty_message}</p>'
    return f"<p>{_escape(intro_message)}</p>\n" + _build_shelf(books, base_url)


def _build_read_html(books: list[dict[str, str]], base_url: str, empty_message: str) -> str:
    if not books:
        return f'<p class="storygraph-empty">{empty_message}</p>'
    return _build_shelf(books, base_url, "small")


def _escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def on_page_markdown(markdown: str, *, page, config, files, **kwargs) -> str:
    if PLACEHOLDER not in markdown and READ_PLACEHOLDER not in markdown:
        return markdown

    settings = (config.get("extra") or {}).get("storygraph") or {}
    username = settings.get("username")
    base_url = (settings.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    intro_message = settings.get("intro_message") or DEFAULT_INTRO_MESSAGE
    empty_message = settings.get("empty_message") or DEFAULT_EMPTY_MESSAGE
    cache_ttl = settings.get("cache_ttl", DEFAULT_CACHE_TTL)
    read_limit = settings.get("read_limit", DEFAULT_READ_LIMIT)

    if not username:
        log.warning("storygraph: no extra.storygraph.username configured")
        return markdown.replace(PLACEHOLDER, "", 1).replace(READ_PLACEHOLDER, "", 1)

    if PLACEHOLDER in markdown:
        books = _get_books(config, base_url, username, "currently-reading", cache_ttl)
        html = _build_html(books, base_url, intro_message, empty_message)
        markdown = markdown.replace(PLACEHOLDER, html, 1)

    if READ_PLACEHOLDER in markdown:
        # The books-read page lists the most recently finished books first.
        books = _get_books(config, base_url, username, "books-read", cache_ttl)[:read_limit]
        html = _build_read_html(books, base_url, empty_message)
        markdown = markdown.replace(READ_PLACEHOLDER, html, 1)

    return markdown
