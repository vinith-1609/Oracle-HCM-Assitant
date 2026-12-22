"""Free documentation lookup, done on the server so each question needs only one AI request.

1. Web search (via the free `ddgs` library) for the question on Oracle's sites.
2. Download the best Oracle documentation page and keep the most relevant part.
3. Optionally add matching lines from your own notes in ./knowledge.

Everything here is best effort: if a search engine is slow or blocks the
request, the agent still answers from the model's own knowledge.
"""

from __future__ import annotations

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import httpx

BASE_DIR = Path(__file__).resolve().parent
KNOWLEDGE_DIR = BASE_DIR / "knowledge"

ALLOWED_HOSTS = ("docs.oracle.com", "community.oracle.com", "blogs.oracle.com", "www.oracle.com")
SEARCH_ENABLED = os.getenv("DOC_SEARCH", "on").lower() not in {"off", "0", "false", "no"}
SEARCH_TIMEOUT = 8
FETCH_TIMEOUT = 8
MAX_RESULTS = 5
PAGE_EXCERPT_CHARS = 1600   # per page; two pages are read
PAGES_TO_READ = 2
SNIPPET_CHARS = 260
NOTES_CHARS = 900
CACHE_SECONDS = 6 * 3600

STOPWORDS = set(
    "a an and are as at be by can do does for from how i in is it me my of on or our "
    "the this to we what when where which who why with you your please tell explain "
    "oracle fusion hcm cloud".split()
)

_cache: dict[str, tuple[float, dict]] = {}


def keywords(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9_]+", text.lower())
    return [w for w in words if len(w) > 2 and w not in STOPWORDS]


def _allowed(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


# ---------------------------------------------------------------- search
def web_search(query: str) -> list[dict]:
    """Return [{title, url, snippet}] from Oracle sites. Never raises."""
    try:
        from ddgs import DDGS
    except ImportError:
        return []
    results: list[dict] = []
    seen: set[str] = set()
    attempts = [f"{query} site:docs.oracle.com", f"Oracle Fusion HCM {query}"]
    for q in attempts:
        try:
            hits = DDGS(timeout=SEARCH_TIMEOUT).text(q, max_results=10, region="us-en") or []
        except Exception:
            hits = []
        for h in hits:
            url = h.get("href") or h.get("url") or ""
            if not url or url in seen or not _allowed(url):
                continue
            seen.add(url)
            results.append({
                "title": (h.get("title") or url).strip(),
                "url": url,
                "snippet": re.sub(r"\s+", " ", h.get("body") or "").strip()[:SNIPPET_CHARS],
            })
        if len(results) >= 3:
            break
    return results[:MAX_RESULTS]


# ---------------------------------------------------------------- page text
class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form"}
    BLOCK = {"p", "li", "tr", "h1", "h2", "h3", "h4", "pre", "div", "section", "td", "th", "dt", "dd"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip_depth += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(data)


def page_text(url: str) -> str:
    """Download an Oracle page and return its readable text. Never raises."""
    if not _allowed(url):
        return ""
    try:
        r = httpx.get(
            url,
            timeout=FETCH_TIMEOUT,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; HCM-Assistant/1.0)"},
        )
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            return ""
        if not _allowed(str(r.url)):
            return ""
        parser = _TextExtractor()
        parser.feed(r.text[:600_000])
        text = "".join(parser.parts)
        lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in text.splitlines()]
        return "\n".join(ln for ln in lines if ln)
    except Exception:
        return ""


def best_excerpt(text: str, terms: list[str], limit: int = PAGE_EXCERPT_CHARS) -> str:
    """Pick the window of the page that mentions the question's words most."""
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    hits = [sum(ln.lower().count(t) for t in terms) for ln in lines]
    best_score, best_start = -1, 0
    for i in range(len(lines)):
        score = sum(hits[i:i + 10])
        if score > best_score:
            best_score, best_start = score, i
    # Start just before the first matching line in the best window.
    for j in range(best_start, min(best_start + 10, len(lines))):
        if hits[j]:
            best_start = max(0, j - 2)
            break
    out, size = [], 0
    for ln in lines[best_start:]:
        if size + len(ln) > limit:
            break
        out.append(ln)
        size += len(ln) + 1
    return "\n".join(out)


# ---------------------------------------------------------------- own notes
def notes_excerpt(question: str) -> str:
    terms = keywords(question)
    if not terms or not KNOWLEDGE_DIR.exists():
        return ""
    best = (0, "", "")
    for path in KNOWLEDGE_DIR.rglob("*"):
        if not path.is_file() or path.name.lower() == "readme.md":
            continue
        if path.suffix.lower() not in {".md", ".txt", ".csv", ".dat", ".sql"}:
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for i in range(0, max(len(lines), 1), 15):
            chunk = "\n".join(lines[i:i + 30])
            low = chunk.lower()
            score = sum(1 for t in terms if t in low)
            if score > best[0]:
                best = (score, path.name, chunk)
    if best[0] < 2:  # require at least two matching words
        return ""
    return f"From personal notes ({best[1]}):\n{best[2][:NOTES_CHARS]}"


# ---------------------------------------------------------------- combined
def rank_results(results: list[dict], terms: list[str]) -> list[dict]:
    """Put the pages whose title and summary best match the question first."""
    def score(item):
        pos, r = item
        title = r["title"].lower()
        body = r["snippet"].lower()
        s = sum(3 for t in terms if t in title) + sum(1 for t in terms if t in body)
        if "docs.oracle.com" in r["url"]:
            s += 2
        return (-s, pos)  # ties keep the search engine's order
    return [r for _, r in sorted(enumerate(results), key=score)]


def gather_context(question: str) -> dict:
    """Return {'context': str, 'sources': [{title,url}]} for the question."""
    key = " ".join(sorted(set(keywords(question))))[:300]
    now = time.time()
    if key and key in _cache and now - _cache[key][0] < CACHE_SECONDS:
        return _cache[key][1]

    parts: list[str] = []
    sources: list[dict] = []

    notes = notes_excerpt(question)
    if notes:
        parts.append(notes)

    if SEARCH_ENABLED:
        results = web_search(question)
        if results:
            terms = keywords(question)
            ranked = rank_results(results, terms)
            docs = [r for r in ranked if "docs.oracle.com" in r["url"]] or ranked
            to_read = docs[:PAGES_TO_READ]
            # Read the best pages at the same time to keep answers quick.
            with ThreadPoolExecutor(max_workers=len(to_read)) as pool:
                texts = list(pool.map(lambda r: page_text(r["url"]), to_read))
            read_urls = set()
            for r, text in zip(to_read, texts):
                excerpt = best_excerpt(text, terms)
                if excerpt:
                    parts.append(f"Oracle documentation: {r['title']}\n{r['url']}\n{excerpt}")
                    read_urls.add(r["url"])
            others = [r for r in ranked if r["url"] not in read_urls][:3]
            if others:
                listing = "\n".join(f"- {r['title']} ({r['url']}): {r['snippet']}" for r in others)
                parts.append("Other search results:\n" + listing)
            sources = [{"title": r["title"], "url": r["url"]} for r in ranked]

    result = {"context": "\n\n".join(parts), "sources": sources}
    if key and (sources or notes):
        _cache[key] = (now, result)
        if len(_cache) > 300:
            _cache.pop(next(iter(_cache)))
    return result
