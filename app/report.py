"""Report assembly.

Reports are built from REAL evidence collected during the task: search results,
fetched pages, scholarly works and deterministic calculations. If the model is
available it is asked to write prose that is strictly grounded in that evidence
and told to mark anything uncertain. If it is not available, a structured
deterministic report is produced instead - the task is never left without output.
"""
from __future__ import annotations

import re
import time
from typing import Any

from .gateway import ModelError, ModelGateway
from .relevance import filter_sources, topic_terms

REPORT_SYSTEM = """You write evidence-grounded business reports.

Hard rules:
- Use ONLY the evidence supplied below. Never invent statistics, prices, suppliers,
  contacts, dates, citations or quotations.
- Cite sources inline as [n] using the numbering given. Every factual sentence needs a citation.
- Clearly separate VERIFIED FACTS, ESTIMATES and ASSUMPTIONS. Label estimates.
- Show calculation steps for any number, and label the assumptions that could change it.
- If the evidence is weak or contradictory, say so plainly.
- Do not give generic online-business advice; explain what the evidence actually supports.
- Include a "What would change this conclusion" section.
- End with a "Human actions required" list.
- Give a clear "Recommendation": say plainly whether the evidence supports proceeding,
  proceeding only with a small test first, or stopping. If the evidence is too weak to
  judge, say that and recommend the cheapest way to obtain the missing evidence.
  Do not assume the idea is worth pursuing.
- Output GitHub-flavoured markdown only."""

MAX_EVIDENCE_CHARS = 12000


def build_evidence(events: list[dict[str, Any]], findings: list[dict[str, Any]],
                   topic: str = "",
                   ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect citable evidence and produce numbered sources.

    Returns (evidence_text, kept_sources, dropped_sources).

    Sources are filtered against `topic` before numbering. The research tools
    return whatever the upstream API matched, and Crossref in particular matches
    any query word, so a report would otherwise cite pages with no connection to
    the question. Filtering here - once, at assembly - keeps the numbering the
    model sees consistent with the list the report prints.

    A candidate that no kept block cites is dropped rather than renumbered, so
    the source list and the evidence text can never disagree.
    """
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()
    blocks: list[str] = []
    used = 0
    # (source_index, block_text) for blocks that cite a source.
    pending: list[tuple[int, str]] = []

    def add_source(title: str, url: str, extra: str = "") -> int:
        key = url or title
        if key in seen:
            return next(i for i, s in enumerate(sources, 1) if (s["url"] or s["title"]) == key)
        seen.add(key)
        sources.append({"title": title or url, "url": url, "extra": extra})
        return len(sources)

    for e in events:
        data = e.get("data") or {}
        if e.get("kind") == "step.result":
            tool = e.get("tool")
            output = data.get("output") or {}
            if tool == "search_web" and isinstance(output, dict):
                for r in output.get("results", [])[:8]:
                    n = add_source(r.get("title", ""), r.get("url", ""), "search result")
                    snippet = (r.get("snippet") or "")[:400]
                    if used < MAX_EVIDENCE_CHARS:
                        pending.append((n, f"[{n}] {r.get('title', '')} — {r.get('url', '')}\n{snippet}"))
                        used += len(snippet) + 80
            elif tool == "fetch_page" and isinstance(output, dict):
                n = add_source(output.get("title", ""), output.get("url", ""),
                               f"page fetched {output.get('published_at', '')}".strip())
                text = (output.get("text") or "")[:2500]
                if used < MAX_EVIDENCE_CHARS:
                    pending.append((n, f"[{n}] {output.get('title', '')} — {output.get('url', '')}\n{text}"))
                    used += len(text) + 80
            elif tool in ("wikipedia", "scholarly_search", "worldbank_indicator"):
                for src in (data.get("sources") or []):
                    n = add_source(src.get("title", ""), src.get("url", ""), tool)
                    if used < MAX_EVIDENCE_CHARS:
                        pending.append((n, f"[{n}] {src.get('title', '')} — {src.get('url', '')}"))
                        used += 120
            elif tool in ("calc", "business_model", "supplier_cost", "table", "compare"):
                text = _render_calc(tool, output)
                if text and used < MAX_EVIDENCE_CHARS:
                    blocks.append(f"[CALC {tool}]\n{text}")
                    used += len(text)
            elif tool == "build_artifact" and isinstance(output, dict):
                # The artifact's own stdout is the primary evidence: it is what the
                # program actually computed when it ran, not a claim about it.
                text = _render_artifact(output)
                if text and used < MAX_EVIDENCE_CHARS:
                    blocks.append(f"[ARTIFACT]\n{text}")
                    used += len(text)
            elif tool == "run_tests" and isinstance(output, dict):
                # A rerun that exited 0 is the reproducibility check.
                out = (output.get("stdout") or "").strip()
                if out and used < MAX_EVIDENCE_CHARS:
                    blocks.append(f"[RERUN exit {output.get('exit_code')}]\n{out[:800]}")
                    used += len(out[:800]) + 40

    # Findings recorded explicitly (with their own source info)
    for f in findings[:40]:
        n = add_source(f.get("title", ""), f.get("url", ""), f.get("publisher", ""))
        excerpt = (f.get("excerpt") or "")[:500]
        if used < MAX_EVIDENCE_CHARS:
            pending.append((n, f"[{n}] {f.get('title', '')} — {f.get('url', '')}\n"
                               f"claim: {f.get('claim', '')}\n{excerpt}"))
            used += len(excerpt) + 100

    # Filter the cited sources by relevance to the topic, then renumber so the
    # evidence text and the source list stay in step.
    cited = {n for n, _ in pending}
    candidates = [s for i, s in enumerate(sources, 1) if i in cited]
    kept, dropped = (filter_sources(topic, candidates) if topic.strip()
                     else (candidates, []))
    remap = {id(s): i for i, s in enumerate(kept, 1)}
    renumbered: list[str] = []
    for n, block in pending:
        s = sources[n - 1]
        new = remap.get(id(s))
        if new is None:
            continue
        renumbered.append(re.sub(r"^\[\d+\]", f"[{new}]", block))
    blocks.extend(renumbered)
    return "\n\n".join(blocks), kept, dropped


def _render_artifact(output: dict[str, Any]) -> str:
    """Render a built artifact's real run as citable evidence.

    The program's own stdout is the point: it is what ran, not a description of
    what might run. The generator is named so a reader can tell a model-written
    program from a built-in one.
    """
    lines = []
    if output.get("program"):
        lines.append(f"program: {output['program']} (generator: {output.get('generator', '?')})")
    if output.get("notes"):
        lines.append(f"note: {output['notes']}")
    stdout = (output.get("stdout") or "").strip()
    if stdout:
        lines.append("actual output when run:")
        lines.extend("  " + ln for ln in stdout.splitlines()[:40])
    produced = output.get("produced_files") or []
    if produced:
        lines.append(f"files produced: {', '.join(produced)}")
    return "\n".join(lines)


def _render_calc(tool: str, output: dict[str, Any]) -> str:
    lines = []
    if tool == "business_model":
        lines.append(f"gross margin: {output.get('gross_margin_pct')}%")
        lines.append(f"contribution per unit: {output.get('contribution_per_unit')}")
        lines.append(f"break-even units/month: {output.get('break_even_units_monthly')}")
        lines.append(f"monthly operating profit at expected volume: {output.get('monthly_operating_profit')}")
        lines.append(f"initial cash requirement: {output.get('initial_cash_requirement')}")
        for s in output.get("steps", []):
            lines.append("  - " + s)
        for r in output.get("risk_flags", []):
            lines.append(f"  ! {r}")
    elif tool == "supplier_cost":
        lines.append(f"landed unit cost: {output.get('defect_adjusted_unit_cost')}")
        if output.get("gross_margin_pct") is not None:
            lines.append(f"gross margin at price: {output.get('gross_margin_pct')}%")
        for s in output.get("steps", []):
            lines.append("  - " + s)
    elif tool == "calc":
        for s in output.get("steps", []):
            lines.append(f"  {s['name']} = {s['expression']} = {s['value']}")
    elif tool == "table":
        lines.append(f"columns: {output.get('columns')}")
        for row in output.get("rows", [])[:8]:
            lines.append(f"  {row}")
        for k, v in (output.get("formulas") or {}).items():
            lines.append(f"  formula {k}: {v}")
    elif tool == "compare":
        for item in output.get("ranking", [])[:6]:
            lines.append(f"  #{item['rank']} {item['name']} score {item['weighted_score']}")
    return "\n".join(lines)


def _guaranteed_sections(evidence: str, sources: list[dict[str, Any]],
                         calculations: list[dict[str, Any]],
                         human_actions: list[dict[str, Any]],
                         dropped: list[dict[str, Any]] | None = None) -> str:
    """Sections that are always present, whatever the model produced.

    The model writes the interpretation. These blocks are assembled from the
    ledger so that calculations, assumptions, risks, sources and the human-action
    list are never missing - even if the model omits them or is unavailable.
    """
    lines = ["", "## Calculations (deterministic, inputs shown)", ""]
    if calculations:
        lines += _render_calculations(calculations)
    else:
        lines.append("_No calculations were recorded for this task._")
    lines += ["", "## Estimates and assumptions", "",
              "Every figure above depends on the inputs shown with it. Where an input came "
              "from the plan rather than from a source, it is an assumption, not observed data. "
              "The result changes materially if any of the following differ:",
              "",
              "- actual unit cost at the quantity you would really order",
              "- shipping, duty and defect rates",
              "- achievable selling price and monthly volume",
              "- fixed monthly costs",
              "", "## Sources collected", ""]
    if sources:
        for i, s in enumerate(sources, 1):
            lines.append(f"{i}. [{s['title']}]({s['url']})")
    else:
        lines.append("_None. No factual claim in this report can be verified._")
    if dropped:
        lines += ["", f"_{len(dropped)} collected source(s) were excluded as off-topic "
                      "for this question; the titles are listed so the filter is auditable._", ""]
        for s in dropped[:25]:
            lines.append(f"- ~~{s.get('title') or s.get('url')}~~")
        if len(dropped) > 25:
            lines.append(f"- _...and {len(dropped) - 25} more_")
    lines += ["", "## Risks and limitations", "",
              "- Demand is not evidenced: no primary demand data (search volume, pre-orders or "
              "paid-test conversion) was collected.",
              "- Supplier terms are unconfirmed: no binding quote, minimum order quantity or "
              "lead time was obtained.",
              "- Competitive intensity and marketing cost were not quantified from the sources.",
              "- Public web sources are secondary and may be outdated or self-interested; each "
              "is a claim by its publisher, not a verified fact.",
              "", "## Human actions required", ""]
    if human_actions:
        for a in human_actions:
            lines.append(f"- **{a.get('title', '')}** — {a.get('next_step', '')}")
    else:
        lines += ["- Review the sources above and confirm which claims to rely on.",
                  "- Approve any test that involves spending money."]
    lines += ["", "## Raw evidence", "", "```", evidence[:6000] or "(none)", "```"]
    return "\n".join(lines)


async def compose_report(command: str, kind: str, events: list[dict[str, Any]],
                         findings: list[dict[str, Any]], gateway: ModelGateway | None,
                         human_actions: list[dict[str, Any]] | None = None,
                         ) -> tuple[str, list[dict[str, Any]], str]:
    """Return (markdown, sources, generator).

    The model, when available, writes the interpretive narrative. The
    calculations, assumptions, risks, sources and human actions are always
    appended from the ledger, so a report is never missing its evidence.
    """
    evidence, sources, dropped = build_evidence(events, findings, topic=command)
    calculations = collect_calculations(events)
    source_list = "\n".join(
        f"[{i}] {s['title']} — {s['url']}" for i, s in enumerate(sources, 1)) or "(no sources collected)"
    calc_block = ""
    if calculations:
        calc_block = "\n".join(
            f"{c['tool']} inputs={_fmt(c['inputs'])} result={_fmt(c['result'])}"
            for c in calculations)
    actions_block = ""
    if human_actions:
        actions_block = "\n".join(
            f"- {a.get('title', '')}: {a.get('next_step', '')}" for a in human_actions)
    guaranteed = _guaranteed_sections(evidence, sources, calculations, human_actions or [],
                                      dropped=dropped)
    model_note = "No model provider is configured."
    if gateway is not None:
        prompt = [
            {"role": "system", "content": REPORT_SYSTEM},
            {"role": "user", "content":
             f"Goal: {command}\nTask kind: {kind}\nToday: {time.strftime('%Y-%m-%d')}\n\n"
             f"SOURCES\n{source_list}\n\nEVIDENCE\n{evidence[:MAX_EVIDENCE_CHARS]}\n\n"
             + (f"DETERMINISTIC CALCULATIONS (these numbers are exact; use them verbatim "
                f"and never alter them)\n{calc_block}\n\n" if calc_block else "")
             + (f"HUMAN ACTIONS ALREADY QUEUED\n{actions_block}\n\n" if actions_block else "")
             + "Write the report now. Include a 'Risks' section and a 'Recommendation'. "
               "If evidence is thin, say so explicitly and reduce claims to what the "
               "evidence supports. Do not repeat the raw source list; it is appended."},
        ]
        # The free keyless provider is intermittent: the same prompt sometimes
        # succeeds and sometimes returns 400 "output_token_limit_exceeded" when the
        # routed model spends its budget on reasoning. That is not a rate limit, so
        # there is nothing to wait for; the gateway already handles rate limits.
        # Vary the budget instead. A shorter report is better than none, and the
        # final attempt reuses the original budget because the failure is variance,
        # not a fixed ceiling.
        for attempt_tokens in (3000, 2000, 3000):
            try:
                comp = await gateway.complete(prompt, max_tokens=attempt_tokens,
                                              temperature=0.25, retries=2)
                if comp.text.strip():
                    body = _trim_incomplete_tail(comp.text.strip())
                    suffix = _drop_written_sections(guaranteed, body)
                    if not body.endswith("\n"):
                        body += "\n"
                    return body + suffix, sources, f"model:{comp.provider}:{comp.model}"
            except ModelError as exc:
                model_note = str(exc)[:300]
                if "exhausted its output token" not in str(exc) and "output_token_limit" not in str(exc):
                    break
    return (_deterministic_report(command, kind, evidence, sources, calculations,
                                 human_actions, model_note),
            sources, "deterministic")


_SECTION_HEADINGS = ("## Calculations", "## Estimates and assumptions",
                     "## Sources collected", "## Risks and limitations",
                     "## Human actions required", "## Raw evidence")


def _trim_incomplete_tail(text: str) -> str:
    """Drop a trailing line the model did not finish.

    Output can stop at the token limit mid-sentence or mid-table. An unfinished
    last line reads as a defect in the report, so remove it and note the cut. A
    short bullet without terminal punctuation is left alone (it may be a
    deliberate fragment); a long one is treated as a truncated sentence.
    """
    lines = text.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return text
    last = lines[-1].rstrip()
    terminal = last.endswith((".", "!", "?", ":", "|", "`", ")", "]"))
    truncated = not terminal and (len(last) > 40 or last.endswith(","))
    if truncated and not last.startswith("#") and last.count("**") % 2 == 0:
        lines.pop()
        return "\n".join(lines).rstrip() + "\n\n_(The model's output was truncated here.)_"
    return text


def _norm_heading(line: str) -> str:
    """Normalise a markdown heading for duplicate detection.

    A model may number its sections ("## 5. Calculation Steps") where the
    guaranteed block uses "## Calculations". Compare on the significant words so
    the guaranteed block is still dropped rather than repeated.
    """
    if not line.startswith("#"):
        return ""
    text = line.lstrip("#").strip().lower()
    text = re.sub(r"^[0-9]+[.)]\s*", "", text)
    words = [w for w in re.findall(r"[a-z]+", text)
             if w not in {"and", "the", "of", "steps", "required", "collected", "limitations"}]
    return " ".join(words)


# Each guaranteed heading, and the model headings that make it redundant. The
# bundled "Estimates and assumptions" section is only dropped when the model wrote
# both, so covering one does not silently discard the other.
_GUARANTEED_KEYS = {
    "## Calculations": ("calculation",),
    "## Estimates and assumptions": ("estimate", "assumption"),
    "## Sources collected": ("source",),
    "## Risks and limitations": ("risk",),
    "## Human actions required": ("human action",),
    "## Raw evidence": ("raw evidence",),
}


def _drop_written_sections(guaranteed: str, body: str) -> str:
    """Remove guaranteed blocks the model already wrote, to avoid duplication."""
    body_headings = {_norm_heading(l) for l in body.split("\n") if l.startswith("#")}
    body_headings.discard("")
    kept: list[str] = []
    current: list[str] = []
    for line in guaranteed.split("\n"):
        if line in _SECTION_HEADINGS:
            if current:
                kept.extend(current)
            keys = _GUARANTEED_KEYS.get(line, ())
            covered = bool(keys) and all(
                any(h.startswith(k) or k in h for h in body_headings) for k in keys)
            current = [] if covered else [line]
            continue
        current.append(line)
    if current:
        kept.extend(current)
    return "\n".join(kept)


CALC_TOOLS = ("calc", "business_model", "supplier_cost", "table", "worldbank_indicator")


def collect_calculations(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pull the deterministic computation results out of the ledger.

    These are the only numbers in a report that are not model-generated, so they
    are always shown in full with their inputs.
    """
    out: list[dict[str, Any]] = []
    for e in events:
        if e.get("kind") != "step.result" or e.get("tool") not in CALC_TOOLS:
            continue
        data = e.get("data") or {}
        args = data.get("args") or {}
        output = data.get("output")
        if output is None:
            continue
        out.append({"tool": e.get("tool"), "inputs": args, "result": output,
                    "summary": e.get("summary", "")})
    return out


def _render_calculations(calcs: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for c in calcs:
        lines.append(f"**{c['tool']}** — inputs: `{_fmt(c['inputs'])}`")
        if isinstance(c["result"], dict):
            for k, v in c["result"].items():
                if isinstance(v, (dict, list)):
                    continue
                lines.append(f"- {k}: {v}")
        else:
            lines.append(f"- result: {c['result']}")
        lines.append("")
    return lines


def _fmt(obj: Any, limit: int = 600) -> str:
    """Render an object as compact JSON for the report.

    Truncation is marked explicitly: a silent cut mid-token looks like malformed
    data and is harder to read than a clear "truncated" note.
    """
    try:
        import json
        s = json.dumps(obj, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        s = str(obj)
    return s if len(s) <= limit else s[:limit] + " …(truncated)"


def _deterministic_report(command: str, kind: str, evidence: str,
                          sources: list[dict[str, Any]],
                          calculations: list[dict[str, Any]] | None = None,
                          human_actions: list[dict[str, Any]] | None = None,
                          model_note: str = "") -> str:
    calculations = calculations or []
    human_actions = human_actions or []
    if model_note:
        why = model_note.rstrip(".")
    else:
        why = "No model provider was reachable"
    lines = [
        "# Investigation report",
        "",
        f"**Goal:** {command}",
        f"**Task kind:** {kind}",
        f"**Generated:** {time.strftime('%Y-%m-%d %H:%M')} "
        f"(deterministic report — {why})",
        "",
        "> This report was assembled directly from collected evidence and deterministic "
        "calculations because the interpretive model pass did not produce text. Prose "
        "interpretation has deliberately been omitted rather than invented. Every claim "
        "is limited to the sources listed, and every number comes from a recorded "
        "calculation.",
        "",
        "## Sources collected",
        "",
    ]
    if sources:
        lines.append(
            f"{len(sources)} sources were retrieved and are listed below. These are "
            "claims made by their publishers, not facts this report verified: nothing "
            "here is asserted beyond what those sources state, and no source was "
            "independently cross-checked.")
    else:
        lines.append("_No sources were collected. This is a significant limitation: no factual "
                     "claim in this report can be verified._")
    lines += ["", "## Recommendation", "",
              "The evidence gathered is not sufficient to recommend starting this business. "
              "No primary demand data and no confirmed supplier terms were obtained, so the "
              "profitability figures above are arithmetic on assumed inputs, not a forecast. "
              "The defensible position is: do not commit money yet. Run the smallest possible "
              "demand test first, and replace the assumed costs with real quotes. If either the "
              "demand test or the quotes come back materially worse than the assumptions, the "
              "right decision is to stop.",
              "",
              "## What would change this conclusion", "",
              "- New supplier quotes with confirmed minimum order quantities and lead times.",
              "- Primary demand data (search volume, pre-orders, or paid test conversion).",
              "- Confirmed landed costs including duty, freight and defect rates."]
    return "\n".join(lines) + _guaranteed_sections(
        evidence, sources, calculations, human_actions)
