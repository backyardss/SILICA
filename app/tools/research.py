"""Research tools: real evidence collection from keyless public sources.

All retrieved content is UNTRUSTED DATA. It is stored and quoted as evidence,
never treated as instructions. Robots.txt and rate limits are respected.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.parse
import urllib.robotparser
from typing import Any

import httpx

from .base import Tool, ToolContext, ToolResult

UA = "AIBizOperator/1.0 (research bot; respects robots.txt)"


async def _get(url: str, *, params: dict[str, Any] | None = None,
               timeout: float = 25.0, headers: dict[str, str] | None = None) -> httpx.Response:
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=h) as c:
        return await c.get(url, params=params)


def _robots_allows(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(f"{parsed.scheme}://{parsed.netloc}/robots.txt")
        # Synchronous fetch is acceptable here: it is small and bounded.
        import urllib.request
        req = urllib.request.Request(
            f"{parsed.scheme}://{parsed.netloc}/robots.txt",
            headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310 (documented public fetch)
            rp.parse(r.read().decode("utf-8", "replace").splitlines())
        return rp.can_fetch(UA, url)
    except Exception:
        return True  # if robots is unavailable, do not block (common and safe for reads)


class ToolSearchWeb(Tool):
    name = "search_web"
    description = ("Search the public web and return result titles, URLs and snippets. "
                   "Use for finding competitors, suppliers, market reporting and "
                   "firsthand practitioner accounts.")
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "max_results": {"type": "integer"},
        },
        "required": ["query"],
    }
    timeout = 45
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args["query"]).strip()
        max_results = int(args.get("max_results", 8))
        results: list[dict[str, Any]] = []
        backends_used: list[str] = []
        errors: list[str] = []

        def _search() -> list[dict[str, Any]]:
            from ddgs import DDGS
            collected: list[dict[str, Any]] = []
            seen: set[str] = set()
            for backend in ("bing", "google", "yahoo"):
                try:
                    for item in DDGS().text(query, max_results=max_results, backend=backend):
                        href = item.get("href") or item.get("url") or ""
                        if href and href not in seen:
                            seen.add(href)
                            collected.append({
                                "title": item.get("title", ""), "url": href,
                                "snippet": item.get("body", ""), "engine": backend})
                        if len(collected) >= max_results:
                            return collected
                    if collected:
                        backends_used.append(backend)
                        return collected
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{backend}: {type(exc).__name__}")
            return collected

        results = await asyncio.to_thread(_search)
        if not results:
            return ToolResult(
                ok=False,
                error="No search results. Search backends may be rate-limiting this host. "
                      "Try a narrower query or retry later.",
                summary=f"search_web: 0 results for {query!r}",
            )
        filtered = _filter_relevant(query, results)
        if not filtered:
            return ToolResult(
                ok=False,
                error="Search returned only pages that are not evidence for this question "
                      "(for example dictionary or text-generator sites). Try a more "
                      "specific query.",
                summary=f"search_web: {len(results)} raw results, 0 usable for {query!r}",
            )
        return ToolResult(
            ok=True, output={"query": query, "results": filtered},
            summary=f"search_web: {len(filtered)} results for {query!r}",
            sources=[{"title": r["title"], "url": r["url"], "retrieved": time.strftime("%Y-%m-%d")}
                     for r in filtered],
        )


_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
    "what", "when", "which", "how", "why", "best", "top", "vs", "into", "than",
    "over", "under", "about", "your", "you", "our", "its", "his", "her", "their",
})

# Sites that are not evidence for a business question. A dictionary entry for an
# acronym in the query ("MOQ") or a text-generator page is not a source about
# suppliers, prices or demand, and recording it as one would overstate the
# research. Matched on the host, so subdomains are covered too.
_LOW_VALUE_DOMAINS = frozenset({
    "merriam-webster.com", "dictionary.com", "thefreedictionary.com",
    "dictionary.cambridge.org", "collinsdictionary.com", "vocabulary.com",
    "wordreference.com", "lingojam.com", "yourdictionary.com",
})


def _host_of(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except Exception:  # noqa: BLE001
        return ""
    return host[4:] if host.startswith("www.") else host


def _is_low_value(url: str) -> bool:
    host = _host_of(url)
    return any(host == d or host.endswith("." + d) for d in _LOW_VALUE_DOMAINS)


def _filter_relevant(query: str, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop results that share no meaningful word with the query, or come from a
    site that is not evidence for a business question.

    A general search backend sometimes answers a specific query with an unrelated
    popular page (for example a dictionary entry for a word in the query). Those
    would otherwise be recorded as evidence. The term filter is relaxed to the
    domain-filtered set when it would remove everything, so a live backend never
    looks empty for a merely unusual query. Low-value domains are dropped outright:
    returning nothing is better than recording a dictionary page as a business
    source.
    """
    terms = {t for t in re.findall(r"[a-z0-9]{3,}", query.lower())
             if t not in _STOPWORDS and not t.isdigit()}
    candidates = [r for r in results if not _is_low_value(r.get("url", ""))]
    if not terms:
        return candidates
    kept = []
    for r in candidates:
        hay = f"{r.get('title','')} {r.get('snippet','')} {r.get('url','')}".lower()
        if any(t in hay for t in terms):
            kept.append(r)
    return kept or candidates


class ToolFetchPage(Tool):
    name = "fetch_page"
    description = ("Retrieve an accessible web page and extract its readable text, title, "
                   "and any publication date. Respects robots.txt.")
    input_schema = {
        "type": "object",
        "properties": {"url": {"type": "string", "format": "uri"}, "max_chars": {"type": "integer"}},
        "required": ["url"],
    }
    timeout = 45
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        url = str(args["url"]).strip()
        max_chars = int(args.get("max_chars", 6000))
        if not url.startswith(("http://", "https://")):
            return ToolResult(ok=False, error="url must start with http(s)://",
                              summary="fetch_page: invalid url")
        allowed = await asyncio.to_thread(_robots_allows, url)
        if not allowed:
            return ToolResult(ok=False, error="blocked by robots.txt",
                              summary=f"fetch_page: robots.txt disallows {url}")
        try:
            resp = await _get(url, timeout=25.0)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, error=f"fetch failed: {exc}",
                              summary=f"fetch_page: failed {url}")
        if resp.status_code >= 400:
            return ToolResult(ok=False, error=f"HTTP {resp.status_code}",
                              summary=f"fetch_page: HTTP {resp.status_code}")
        ctype = resp.headers.get("content-type", "")
        if "html" not in ctype and "text" not in ctype and "json" not in ctype:
            return ToolResult(ok=False, error=f"unsupported content type {ctype}",
                              summary="fetch_page: unsupported content type")
        html = resp.text
        title, text, published = _extract_readable(html, max_chars)
        return ToolResult(
            ok=True,
            output={"url": str(resp.url), "title": title, "published_at": published,
                    "text": text, "content_type": ctype},
            summary=f"fetch_page: {len(text)} chars from {title or url}",
            sources=[{"title": title or url, "url": str(resp.url),
                      "published_at": published, "retrieved": time.strftime("%Y-%m-%d")}],
        )


class ToolWikipedia(Tool):
    name = "wikipedia"
    description = "Look up an encyclopedic summary and search results from Wikipedia."
    input_schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["query"],
    }
    timeout = 30
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args["query"]).strip()
        limit = int(args.get("limit", 5))
        summary: dict[str, Any] = {}
        try:
            r = await _get("https://en.wikipedia.org/api/rest_v1/page/summary/"
                           + urllib.parse.quote(query.replace(" ", "_")))
            if r.status_code == 200:
                d = r.json()
                summary = {"title": d.get("title"), "extract": d.get("extract"),
                           "url": (d.get("content_urls", {}).get("desktop", {}) or {}).get("page")}
        except Exception:  # noqa: BLE001
            pass
        search = []
        try:
            r = await _get("https://en.wikipedia.org/w/api.php", params={
                "action": "query", "list": "search", "srsearch": query,
                "format": "json", "srlimit": limit})
            if r.status_code == 200:
                for item in r.json().get("query", {}).get("search", []):
                    search.append({
                        "title": item["title"],
                        "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(item["title"].replace(" ", "_")),
                        "snippet": _strip_tags(item.get("snippet", ""))})
        except Exception:  # noqa: BLE001
            pass
        if not summary and not search:
            return ToolResult(ok=False, error="no Wikipedia data found",
                              summary=f"wikipedia: nothing for {query!r}")
        sources = []
        if summary.get("url"):
            sources.append({"title": summary.get("title", query), "url": summary["url"],
                            "retrieved": time.strftime("%Y-%m-%d")})
        sources += [{"title": s["title"], "url": s["url"],
                     "retrieved": time.strftime("%Y-%m-%d")} for s in search]
        return ToolResult(ok=True, output={"summary": summary, "search": search},
                          summary=f"wikipedia: summary={'yes' if summary else 'no'}, "
                                  f"{len(search)} search hits",
                          sources=sources)


class ToolScholarly(Tool):
    name = "scholarly_search"
    description = ("Search scholarly works via Crossref and OpenAlex for research papers, "
                   "working papers and industry studies.")
    input_schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["query"],
    }
    timeout = 40
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args["query"]).strip()
        limit = int(args.get("limit", 6))
        out: list[dict[str, Any]] = []
        errors: list[str] = []
        try:
            r = await _get("https://api.crossref.org/works",
                           params={"query": query, "rows": limit,
                                   "select": "title,URL,issued,container-title,DOI,author"})
            if r.status_code == 200:
                for it in r.json().get("message", {}).get("items", []):
                    title = (it.get("title") or [""])[0]
                    issued = it.get("issued", {}).get("date-parts", [[None]])[0]
                    out.append({
                        "title": title, "url": it.get("URL", ""),
                        "doi": it.get("DOI", ""),
                        "published_at": "-".join(str(x) for x in issued if x),
                        "publisher": (it.get("container-title") or [""])[0],
                        "source_api": "crossref"})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"crossref: {exc}")
        try:
            params: dict[str, Any] = {"search": query, "per_page": limit,
                                      "mailto": "operator@example.invalid"}
            key = getattr(ctx.settings, "openalex_api_key", "")
            if key:
                params["api_key"] = key
            r = await _get("https://api.openalex.org/works", params=params)
            if r.status_code == 200:
                for it in r.json().get("results", []):
                    out.append({
                        "title": it.get("title", ""),
                        "url": it.get("primary_location", {}).get("landing_page_url") or it.get("doi", ""),
                        "doi": (it.get("doi") or "").replace("https://doi.org/", ""),
                        "published_at": str(it.get("publication_year", "")),
                        "publisher": ((it.get("primary_location") or {}).get("source") or {}).get("display_name", ""),
                        "citations": it.get("cited_by_count", 0),
                        "source_api": "openalex"})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"openalex: {exc}")
        if not out:
            return ToolResult(ok=False, error="; ".join(errors) or "no scholarly results",
                              summary=f"scholarly_search: 0 results for {query!r}")
        return ToolResult(ok=True, output={"query": query, "works": out, "warnings": errors},
                          summary=f"scholarly_search: {len(out)} works for {query!r}",
                          sources=[{"title": w["title"], "url": w["url"] or f"https://doi.org/{w['doi']}",
                                    "retrieved": time.strftime("%Y-%m-%d")} for w in out if w["title"]])


class ToolWorldBank(Tool):
    name = "worldbank_indicator"
    description = ("Retrieve World Bank economic indicators for a country, e.g. population, "
                   "GDP, or internet users. Useful for market sizing context.")
    input_schema = {
        "type": "object",
        "properties": {"country": {"type": "string"}, "indicator": {"type": "string"}},
        "required": ["country"],
    }
    timeout = 30
    tested = True

    INDICATORS = {
        "population": "SP.POP.TOTL",
        "gdp": "NY.GDP.MKTP.CD",
        "gdp_per_capita": "NY.GDP.PCAP.CD",
        "internet_users": "IT.NET.USER.ZS",
        "urban_population": "SP.URB.TOTL.IN.ZS",
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        country = str(args["country"]).strip().upper()[:3] if len(str(args["country"]).strip()) == 3 \
            else str(args["country"]).strip()
        indicator_key = str(args.get("indicator", "population"))
        code = self.INDICATORS.get(indicator_key, indicator_key)
        try:
            r = await _get(f"https://api.worldbank.org/v2/country/{urllib.parse.quote(country)}"
                           f"/indicator/{code}",
                           params={"format": "json", "per_page": 5, "mrnev": 1})
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, error=str(exc), summary="worldbank: fetch failed")
        if r.status_code != 200:
            return ToolResult(ok=False, error=f"HTTP {r.status_code}",
                              summary="worldbank: HTTP error")
        try:
            data = r.json()
        except json.JSONDecodeError:
            return ToolResult(ok=False, error="invalid JSON", summary="worldbank: bad JSON")
        if not isinstance(data, list) or len(data) < 2 or not data[1]:
            return ToolResult(ok=False, error="no data for that country/indicator",
                              summary="worldbank: no data")
        rows = [{"country": d.get("country", {}).get("value"),
                 "indicator": d.get("indicator", {}).get("value"),
                 "year": d.get("date"), "value": d.get("value")} for d in data[1]]
        return ToolResult(ok=True, output={"indicator_code": code, "rows": rows},
                          summary=f"worldbank: {indicator_key} for {country}",
                          sources=[{"title": f"World Bank {code}",
                                    "url": f"https://api.worldbank.org/v2/country/{country}/indicator/{code}",
                                    "retrieved": time.strftime("%Y-%m-%d")}])


def _strip_tags(s: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", s or "").strip()


def _extract_readable(html: str, max_chars: int) -> tuple[str, str, str]:
    title, published = "", ""
    text = ""
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header",
                         "form", "aside"]):
            tag.decompose()
        if soup.title and soup.title.string:
            title = soup.title.string.strip()[:300]
        for meta in soup.find_all("meta"):
            prop = (meta.get("property") or meta.get("name") or "").lower()
            if prop in ("article:published_time", "og:updated_time", "date",
                        "publish-date", "publication_date") and meta.get("content"):
                published = meta["content"][:40]
                break
        main = soup.find("article") or soup.find("main") or soup.body or soup
        text = " ".join(main.get_text(separator=" ").split())
    except Exception:  # noqa: BLE001
        import re
        text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = " ".join(text.split())
    return title, text[:max_chars], published
