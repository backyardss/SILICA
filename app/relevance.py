"""Source relevance: drop citations that do not belong to the question.

The research tools return whatever the upstream API matched. Crossref in
particular matches any of the query words, so a report on Indian personal
finance came back citing an "Arid Lands Newsletter" and a "List of IIT Madras
people". Those URLs resolve, so they survive a naive liveness check, and they
make a report look sourced while supporting nothing.

This module scores each candidate source against the command that produced it
and drops the ones with no real connection. It is deterministic - the same
inputs always give the same verdict - and it makes no model call, so filtering
costs nothing and cannot be talked out of its decision by page content.

The rule is deliberately simple and conservative. A source is kept when it
matches enough of the command's distinctive terms; a single generic word in
common ("market", "business") is not enough, which is what removes the noise.
When a command has no distinctive terms at all, nothing is filtered, because a
filter with no signal to work from would only discard real evidence.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# Function words and instruction verbs. These say what to do, not what about,
# so they carry no topic signal.
_STOP = {
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and",
    "any", "are", "as", "at", "be", "because", "been", "before", "being", "below",
    "between", "both", "but", "by", "can", "cannot", "could", "did", "do", "does",
    "doing", "down", "during", "each", "few", "for", "from", "further", "had",
    "has", "have", "having", "he", "her", "here", "hers", "herself", "him",
    "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself",
    "just", "me", "more", "most", "my", "myself", "no", "nor", "not", "now", "of",
    "off", "on", "once", "only", "or", "other", "our", "ours", "ourselves", "out",
    "over", "own", "same", "she", "should", "so", "some", "such", "than", "that",
    "the", "their", "theirs", "them", "themselves", "then", "there", "these",
    "they", "this", "those", "through", "to", "too", "under", "until", "up",
    "very", "was", "we", "were", "what", "when", "where", "which", "while", "who",
    "whom", "why", "will", "with", "would", "you", "your", "yours", "yourself",
    "analyse", "analyze", "assess", "build", "compare", "consider", "create",
    "decide", "develop", "estimate", "evaluate", "examine", "explain", "explore",
    "find", "gather", "help", "identify", "investigate", "look", "make", "need",
    "plan", "prepare", "provide", "report", "research", "review", "run", "show",
    "start", "study", "summarise", "summarize", "tell", "test", "understand",
    "use", "want", "write", "whether", "worth", "worthwhile", "viable",
    "feasible", "small", "large", "new", "good", "best", "great", "simple",
    "practical", "realistic", "potential", "possible", "suitable", "relevant",
    "documented", "current", "today", "now", "starting", "begin", "beginning",
    "open", "opening", "into", "onto", "off", "around", "across", "launching",
    "viability", "profitability", "entry", "enter", "going",
}

# Domain synonyms. A command says "clothing"; a good source says "apparel" or
# "garment". Without this the filter discards the very sources it should keep.
# Kept small and business-focused: a large table invites wrong merges.
_SYNONYMS: dict[str, set[str]] = {
    "clothing": {"apparel", "garment", "textile", "fashion", "clothes", "wear"},
    "apparel": {"clothing", "garment", "textile", "fashion"},
    "garment": {"clothing", "apparel", "textile"},
    "textile": {"clothing", "apparel", "garment"},
    "fashion": {"clothing", "apparel"},
    "shoe": {"footwear", "sneaker"},
    "footwear": {"shoe", "sneaker"},
    "jewellery": {"jewelry"},
    "jewelry": {"jewellery"},
    "newsletter": {"subscription", "bulletin", "newsletters"},
    "subscription": {"newsletter", "subscriber", "recurring", "membership"},
    "bottle": {"flask", "bottles", "container"},
    "coffee": {"cafe", "espresso", "roastery"},
    "restaurant": {"cafe", "food", "dining", "eatery"},
    "software": {"saas", "app", "application", "platform"},
    "saas": {"software", "subscription"},
    "supplier": {"vendor", "manufacturer", "wholesaler", "factory"},
    "suppliers": {"vendor", "manufacturer", "wholesaler", "factory"},
    "manufacturer": {"supplier", "factory", "producer"},
    "wholesaler": {"supplier", "distributor"},
    "shipping": {"freight", "logistics", "delivery", "carriage"},
    "logistics": {"shipping", "freight", "fulfilment"},
    "import": {"importing", "customs", "duty", "tariff"},
    "duty": {"tariff", "customs"},
    "advertising": {"ads", "advertisement", "marketing", "campaign"},
    "ads": {"advertising", "campaign"},
    "customer": {"client", "buyer", "shopper"},
    "buyer": {"customer", "client", "purchaser"},
}

# Words that appear in almost every business question. They are weak evidence
# of relevance: a page about insurance "markets" is not evidence about clothing
# "markets". A source must match at least one term outside this set.
_GENERIC = {
    "business", "businesses", "market", "markets", "marketing", "company",
    "companies", "product", "products", "customer", "customers", "consumer",
    "consumers", "industry", "industries", "brand", "brands", "price", "prices",
    "pricing", "cost", "costs", "profit", "profits", "revenue", "sale", "sales",
    "sell", "selling", "buy", "buying", "money", "cash", "work", "idea", "ideas",
    "opportunity", "opportunities", "demand", "supply", "supplier", "suppliers",
    "competitor", "competitors", "competition", "competitive", "margin",
    "margins", "risk", "risks", "success", "successful", "failure", "failures",
    "strategy", "growth", "scale", "launch", "launching", "test", "testing",
    "research", "data", "report", "reports", "analysis", "overview", "guide",
    "review", "case", "study", "studies", "factors", "level", "levels",
    "summary", "introduction", "article", "journal", "news", "market",
    "information", "resources", "services", "service", "solutions", "value",
    "quality", "performance", "management", "development", "impact", "trends",
    "trend", "forecast", "outlook", "survey", "index", "statistics", "global",
    "international", "local", "online", "digital",
}

_WORD = re.compile(r"[a-z0-9]+")

# How many distinctive ("core") terms a source must match to be kept. A short
# command has few core terms, so a lower bar applies; demanding two matches from
# a one-word topic would discard every source.
_MIN_MATCHES_SHORT = 1
_MIN_MATCHES_LONG = 2
_SHORT_TOPIC = 2   # at most this many core terms counts as "short"


def _singular(word: str) -> str:
    """Crude singularisation, enough to match 'supplier' with 'suppliers'."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    # Only strip a full "es" where it is the plural of an -s/-x/-z/-ch/-sh stem
    # ("boxes" -> "box", "watches" -> "watch"). Otherwise "bottles" would
    # become "bottl" and stop matching "bottle".
    if len(word) > 3 and word.endswith("es"):
        stem = word[:-2]
        if stem.endswith(("s", "x", "z", "ch", "sh")):
            return stem
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _expand(core: set[str]) -> set[str]:
    """Add known synonyms of the core terms.

    Only the command's terms are expanded, never the source's. Expanding both
    sides would chain unrelated words together through a shared synonym.
    """
    out = set(core)
    for w in core:
        out |= _SYNONYMS.get(w, set())
    return out


def _terms(text: str) -> set[str]:
    return {_singular(w) for w in _WORD.findall((text or "").lower()) if len(w) > 2}


def topic_terms(topic: str) -> tuple[set[str], set[str]]:
    """Return (core, generic) terms for a command.

    `core` is the distinctive vocabulary that decides relevance, expanded with
    known synonyms; `generic` is the weak vocabulary that is only ever
    supporting evidence.
    """
    words = _terms(topic)
    core = {w for w in words if w not in _STOP and w not in _GENERIC}
    generic = {w for w in words if w not in _STOP and w in _GENERIC}
    # A command made only of generic words still has a topic; promote them so
    # the filter has something to work with rather than discarding everything.
    if not core:
        core, generic = generic, set()
    return _expand(core), generic


def core_count(topic: str) -> int:
    """How many distinctive terms the command itself has, before expansion.

    The match threshold depends on this, not on the expanded set: synonyms
    widen what may match, they must not raise the bar for matching.
    """
    words = _terms(topic)
    core = {w for w in words if w not in _STOP and w not in _GENERIC}
    return len(core) if core else len({w for w in words if w not in _STOP})


def is_relevant(core: set[str], generic: set[str], *texts: str,
                n_core: int | None = None) -> bool:
    """Whether a source's text is about the command's topic.

    `n_core` is the command's own distinctive-term count (see `core_count`),
    used to pick the match threshold. It defaults to the size of `core`.
    """
    if not core:
        return True
    seen: set[str] = set()
    for t in texts:
        seen |= _terms(t)
    matched = seen & core
    count = n_core if n_core is not None else len(core)
    needed = _MIN_MATCHES_SHORT if count <= _SHORT_TOPIC else _MIN_MATCHES_LONG
    if len(matched) >= needed:
        return True
    # One core match plus several generic matches is still about the topic; one
    # core match alone usually is not (the "Arid Lands Newsletter" case).
    if matched and len(seen & generic) >= 2:
        return True
    return False


def filter_sources(topic: str, sources: Iterable[dict[str, Any]],
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split sources into (kept, dropped) by relevance to the topic."""
    core, generic = topic_terms(topic)
    n_core = core_count(topic)
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for s in sources:
        title = str(s.get("title") or "")
        url = str(s.get("url") or "")
        extra = str(s.get("extra") or s.get("publisher") or "")
        snippet = str(s.get("snippet") or s.get("excerpt") or "")
        (kept if is_relevant(core, generic, title, snippet, url, extra, n_core=n_core)
         else dropped).append(s)
    return kept, dropped


def relevant(topic: str, *texts: str) -> bool:
    """Convenience check for a single candidate."""
    core, generic = topic_terms(topic)
    return is_relevant(core, generic, *texts, n_core=core_count(topic))
