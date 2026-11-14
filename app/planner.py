"""Planning.

A plan is an ordered DAG of steps. Two planners exist:

  * `business_investigation_plan` - a deterministic template covering the full
    business assessment. It always works, needs no model, and guarantees the
    end-to-end workflow runs even when no model provider is reachable.
  * `model_plan` - asks the configured model for a JSON plan using only the
    tools that are enabled. The result is validated hard; anything invalid is
    rejected and we fall back to a safe deterministic plan.

Model output is never executed directly: it is only used to choose from the
tool registry with validated arguments.
"""
from __future__ import annotations

import re

import json
from typing import Any

from .gateway import ModelError, ModelGateway
from .tools import Registry

SYSTEM_PLANNER = """You are the planner inside a business-operations agent.
You produce a short, concrete plan of tool calls that gathers REAL evidence.

Available tools:
{tools}

Rules:
- Reply with ONLY a JSON object: {{"steps": [...]}}.
- Each step: {{"title": str, "tool": str, "args": object, "optional": True, "depends_on": [int, ...],
  "criteria": str}}. `depends_on` refers to earlier step indexes.
- Maximum {max_steps} steps. Prefer 6-12. Keep the plan small and finishable.
- Use ONLY the tools listed above and only their documented arguments.
- Never invent data. Research steps must use search/fetch tools to obtain real sources.
- Use `calc`/`business_model` for all arithmetic; never state numbers you did not compute.
- Do not include steps that spend money, publish, send messages, or sign anything.
  UNLESS the operator's command explicitly asks for that action. A step using a
  tool marked `effects: True` is allowed when the command requests it; the system
  pauses for the operator's approval before it runs, so proposing it is safe. Never
  propose such a step on your own initiative when the command does not ask for it.
- Taking money IN is allowed when the operator asks to sell something or accept
  orders. The operator's UPI details are already stored; embed them in a generated
  site rather than asking for them again. Never invent a UPI ID, price, or payee.
- The final step should write a report with `write_file`.
- When project memory is provided below, it is what this project already knows.
  Do NOT repeat research that is already there, do not recompute numbers already
  computed, and do not re-create files that already exist. Plan only the NEW work
  the latest command asks for, and cite the earlier findings it builds on.
"""


def _tool_catalogue(registry: Registry, permissions: dict[str, bool]) -> str:
    lines = []
    for t in registry.all():
        if not permissions.get(t.name, t.default_enabled):
            continue
        args = ", ".join((t.input_schema or {}).get("properties", {}).keys())
        lines.append(f"- {t.name}: {t.description} | args: {args} | effects: {t.effects}")
    return "\n".join(lines) or "- (no tools enabled)"


# Evidence-gathering tools. A failure here reduces the evidence available but must
# not fail the task: the report is still written from whatever was collected.
OPTIONAL_BY_DEFAULT = frozenset({
    "search_web", "wikipedia", "scholarly_search", "fetch_page",
})


def business_investigation_plan(command: str, subject: str) -> list[dict[str, Any]]:
    """Deterministic, evidence-first plan for assessing a business idea."""
    return [
        {"title": f"Search the web for demand and customer evidence on {subject}",
         "tool": "search_web",
         "args": {"query": f"{subject} market demand customer demand statistics", "max_results": 8},
         "depends_on": [], "criteria": "At least 3 distinct results with URLs."},
        {"title": f"Search for competitors in {subject}",
         "tool": "search_web",
         "args": {"query": f"{subject} competitors brands market share", "max_results": 8},
         "optional": True, "depends_on": [], "criteria": "At least 3 competitor references with URLs."},
        {"title": f"Search for suppliers and minimum order quantities for {subject}",
         "tool": "search_web",
         "args": {"query": f"{subject} supplier minimum order quantity MOQ wholesale price",
                  "max_results": 8},
         "optional": True, "depends_on": [], "criteria": "At least 3 supplier references with URLs."},
        {"title": "Retrieve encyclopedia context for the industry",
         "tool": "wikipedia",
         "args": {"query": subject, "limit": 5},
         "optional": True, "depends_on": [], "criteria": "Summary or search hits returned."},
        {"title": "Retrieve scholarly and industry research",
         "tool": "scholarly_search",
         "args": {"query": f"{subject} market entry success failure factors", "limit": 6},
         "optional": True, "depends_on": [], "criteria": "At least 3 works with titles."},
        {"title": "Fetch the most relevant source page in full",
         "tool": "fetch_page",
         "args": {"url": "https://en.wikipedia.org/wiki/Clothing_industry", "max_chars": 4000},
         "optional": True, "depends_on": [3], "criteria": "Readable text returned."},
        {"title": "Compute unit economics and break-even with stated assumptions",
         "tool": "business_model",
         "args": {"sell_price": 45.0, "unit_cost": 18.0, "variable_cost_per_unit": 6.0,
                  "fixed_costs_monthly": 600.0, "monthly_units_expected": 60,
                  "initial_inventory_units": 100, "one_off_costs": 300.0},
         "depends_on": [], "criteria": "Gross margin, contribution and break-even computed."},
        {"title": "Compute landed cost per unit for a supplier quote",
         "tool": "supplier_cost",
         "args": {"unit_cost": 18.0, "quantity": 100, "shipping_total": 220.0,
                  "duty_rate": 0.12, "defect_rate": 0.03, "sell_price": 45.0},
         "optional": True, "depends_on": [], "criteria": "Landed unit cost and gross margin computed."},
        {"title": "Build a comparison table of positioning options",
         "tool": "table",
         "args": {
             "columns": ["option", "price", "unit_cost"],
             "rows": [
                 {"option": "budget direct", "price": 25, "unit_cost": 11},
                 {"option": "mid market", "price": 45, "unit_cost": 18},
                 {"option": "premium", "price": 85, "unit_cost": 34}],
             "derived": {"gross_profit": "price - unit_cost",
                         "gross_margin_pct": "(price - unit_cost) / price * 100"}},
         "optional": True, "depends_on": [], "criteria": "Table with computed margins."},
        {"title": "Draft a supplier enquiry for human review",
         "tool": "draft_communication",
         "args": {"recipient_type": "supplier",
                  "purpose": "Confirm pricing, minimum order quantity and lead times",
                  "details": "We are evaluating a small first production run and need unit "
                             "prices at 50, 100 and 250 units, plus shipping to our market.",
                  "tone": "professional and concise"},
         "optional": True, "depends_on": [], "criteria": "A draft is produced and clearly marked unsent."},
        {"title": "Add the supplier confirmation to your action queue",
         "tool": "request_human_action",
         "args": {
             "title": "Confirm supplier pricing and minimum order quantity",
             "description": "Contact at least two candidate suppliers found in the research and "
                            "confirm real unit prices, minimum order quantity, lead time and "
                            "shipping cost to your market.",
             "why": "The cost model uses assumed figures. Real quotes are required before any "
                    "spending decision, and the agent will not obtain binding quotes or commit "
                    "to an order without you.",
             "evidence": "See the 'Suppliers and minimum order quantities' search results and the "
                         "supplier_cost calculation in this project.",
             "next_step": "Review the supplier sources, send the prepared draft, and record the "
                          "confirmed prices back into this project.",
             "est_cost": "No cost to enquire; any sample order is a separate spend you must approve.",
             "risk": "Low. This step only gathers information.",
         },
         "depends_on": [2, 7], "criteria": "An open human-action item exists."},
        {"title": "Add the demand-validation decision to your action queue",
         "tool": "request_human_action",
         "args": {
             "title": "Approve the smallest demand-validation experiment",
             "description": "Decide whether to run a low-cost demand test (for example a small "
                            "pre-order page or a paid test with a strict budget) before buying "
                            "any inventory.",
             "why": "Every demand figure in this report is an assumption, not evidence. A small "
                    "test is the cheapest way to replace assumption with data.",
             "evidence": "See the demand search results and the risk flags in the business model "
                         "calculation.",
             "next_step": "Review the report's 'What would change this conclusion' section, choose "
                          "a budget, and approve or decline the test.",
             "est_cost": "Depends on the test you choose. Nothing is spent without your approval.",
             "risk": "Medium if a large budget is used. Keep the first test small.",
         },
         "depends_on": [6], "criteria": "An open human-action item exists."},
        {"title": "Write the sourced investigation report",
         "tool": "write_file",
         "args": {"path": "report.md", "content": "{{REPORT}}", "mode": "overwrite"},
         "depends_on": [0, 1, 2, 3, 4, 6, 7, 8, 9, 10, 11],
         "criteria": "report.md written to the workspace."},
    ]


def general_fallback_plan(command: str) -> list[dict[str, Any]]:
    """Used when no model is available: gather evidence, then report."""
    return [
        {"title": "Search the web for background evidence",
         "tool": "search_web", "args": {"query": command[:300], "max_results": 8},
         "optional": True, "depends_on": [], "criteria": "At least one result with a URL."},
        {"title": "Look up encyclopedic context",
         "tool": "wikipedia", "args": {"query": command[:120], "limit": 5},
         "optional": True, "depends_on": [], "criteria": "Summary or hits returned."},
        {"title": "Retrieve scholarly references",
         "tool": "scholarly_search", "args": {"query": command[:200], "limit": 5},
         "optional": True, "depends_on": [], "criteria": "Works returned."},
        {"title": "Add a review step to your action queue",
         "tool": "request_human_action",
         "args": {
             "title": "Review the findings and decide the next step",
             "description": "Read the generated report and confirm which findings to rely on.",
             "why": "The report is assembled from public sources and may contain gaps or "
                    "contradictions that only you can resolve.",
             "next_step": "Open the project workspace, read report.md, and record your decision.",
             "est_cost": "None.", "risk": "Low.",
         },
         "depends_on": [0, 1, 2], "criteria": "An open human-action item exists."},
        {"title": "Write the findings report",
         "tool": "write_file", "args": {"path": "report.md", "content": "{{REPORT}}",
                                        "mode": "overwrite"},
         "depends_on": [0, 1, 2], "criteria": "report.md written."},
    ]


def _validate_plan(raw: dict[str, Any], registry: Registry,
                   permissions: dict[str, bool], max_steps: int) -> list[dict[str, Any]] | None:
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    steps = steps[:max_steps]

    # Pass 1: decide which raw steps survive. Dropped steps must not shift the
    # meaning of a later step's `depends_on`, which refers to raw indices.
    kept: list[tuple[int, dict[str, Any], Any]] = []
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            continue
        tool_name = str(s.get("tool", ""))
        tool = registry.get(tool_name)
        if tool is None or not permissions.get(tool_name, tool.default_enabled):
            continue  # silently drop unavailable tools rather than failing the plan
        args = s.get("args") if isinstance(s.get("args"), dict) else {}
        ok, _ = tool.validate_args(args)
        if not ok:
            continue
        kept.append((i, s, tool))

    # Pass 2: build raw-index -> compacted-index map, then translate dependencies.
    raw_to_clean = {raw_i: clean_i for clean_i, (raw_i, _, _) in enumerate(kept)}
    cleaned: list[dict[str, Any]] = []
    for clean_i, (_, s, tool) in enumerate(kept):
        deps = []
        for d in (s.get("depends_on") or []):
            if not isinstance(d, int):
                continue
            mapped = raw_to_clean.get(d)
            # Keep only dependencies on steps that survived and come strictly
            # earlier. This is what prevents a self-dependency or a cycle.
            if mapped is not None and mapped < clean_i:
                deps.append(mapped)
        # A step is optional if the model said so, or if it only gathers evidence:
        # a failed search or fetch must not fail the whole task, because the report
        # can still be written from whatever evidence was collected. Steps that
        # compute or write are required.
        optional = bool(s.get("optional")) or tool.name in OPTIONAL_BY_DEFAULT
        cleaned.append({
            "title": str(s.get("title", f"Step {clean_i + 1}"))[:200],
            "tool": tool.name, "args": s.get("args") if isinstance(s.get("args"), dict) else {},
            "depends_on": deps,
            "criteria": str(s.get("criteria", ""))[:300],
            "optional": optional,
        })
    # If the model produced steps but none survived validation, reject the whole
    # plan so the caller falls back to the deterministic template (which filters
    # tools again and always yields at least a report step when permitted).
    if not cleaned:
        return None
    # Otherwise guarantee a final report step when write_file is permitted.
    wf = registry.get("write_file")
    wf_allowed = bool(wf) and permissions.get("write_file", wf.default_enabled)
    if wf_allowed and not any(c["tool"] == "write_file" for c in cleaned):
        cleaned.append({
            "title": "Write the findings report", "tool": "write_file",
            "args": {"path": "report.md", "content": "{{REPORT}}", "mode": "overwrite"},
            "depends_on": list(range(len(cleaned))),
            "criteria": "report.md written."})
    return cleaned


async def model_plan(command: str, kind: str, registry: Registry, permissions: dict[str, bool],
                     gateway: ModelGateway, max_steps: int,
                     project_context: str = "") -> tuple[list[dict[str, Any]], str]:
    """Return (plan, source). Never raises.

    `project_context` is the durable memory of the project this command belongs
    to (see app/context.py). Handing it to the planner is what lets a follow-up
    command ("now find suppliers for that") build on earlier work instead of
    planning blind and repeating it.
    """
    catalogue = _tool_catalogue(registry, permissions)
    if catalogue.strip() == "- (no tools enabled)":
        return general_fallback_plan(command), "fallback_no_tools"
    prompt = SYSTEM_PLANNER.format(tools=catalogue, max_steps=max_steps)
    user = f"Task kind: {kind}\nGoal: {command}"
    if project_context.strip():
        user = (f"{project_context}\n\n---\n"
                f"Task kind: {kind}\n"
                f"NEW COMMAND (plan for this, building on the memory above): {command}")
    try:
        raw, comp = await gateway.complete_json([
            {"role": "system", "content": prompt},
            {"role": "user", "content": user},
        ], max_tokens=2500, temperature=0.2, retries=2)
    except ModelError:
        return general_fallback_plan(command), "fallback_no_model"
    cleaned = _validate_plan(raw, registry, permissions, max_steps)
    if cleaned is None:
        return general_fallback_plan(command), "fallback_invalid_plan"
    return cleaned, "model"


def build_plan(command: str, kind: str, registry: Registry, permissions: dict[str, bool],
               max_steps: int) -> tuple[list[dict[str, Any]], str]:
    """Synchronous deterministic plan used when we must not call a model.

    The template is filtered by the same permission rules as a model plan so a
    disabled tool can never be executed.
    """
    if kind == "business_investigation":
        subject = _subject(command)
        raw = business_investigation_plan(command, subject)
        source = "template"
    elif kind == "web_build":
        subject = _subject(command)
        raw = web_build_plan(command, subject)
        source = "template"
    elif kind == "artifact_build":
        raw = artifact_build_plan(command)
        source = "template"
    else:
        raw = general_fallback_plan(command)
        source = "fallback_no_model"
    # The web_build launch steps are the point of the command, so they stay in the
    # plan even while their tool is still disabled: the operator needs to see that
    # going live is the next step, and what to switch on. Execution is still
    # refused by the runtime gate, which marks the step blocked and records the
    # exact action needed — so a disabled tool can never actually run.
    keep_effectful = kind == "web_build"

    def _keep(s: dict[str, Any]) -> bool:
        tool = registry.get(s["tool"])
        if tool is None:
            return False
        if permissions.get(s["tool"], tool.default_enabled):
            return True
        return keep_effectful and tool.effects

    filtered = [s for s in raw if _keep(s)]
    # Re-map dependencies onto the filtered list, keeping the graph consistent.
    kept = {i: n for n, s in enumerate(filtered) for i, orig in enumerate(raw)
            if orig is s}
    for n, s in enumerate(filtered):
        s = dict(s)
        s["depends_on"] = [kept[d] for d in (s.get("depends_on") or []) if d in kept]
        # Mark evidence-gathering steps optional here too. The model path does this
        # in normalise_plan; without it on the template path a failed search fails
        # the whole task, even though the report can still be written from the
        # evidence that was collected.
        tool = registry.get(s["tool"])
        s["optional"] = bool(s.get("optional")) or (
            tool is not None and tool.name in OPTIONAL_BY_DEFAULT)
        filtered[n] = s
    return filtered[:max_steps], source


def web_build_plan(command: str, subject: str) -> list[dict[str, Any]]:
    """Build, launch and market a real website.

    The order matters: research what actually sells and how it ranks, then build a
    dynamic app, then put it live, then find buyers. The build step is not
    optional; the launch steps are marked optional so a missing credential holds
    the launch rather than failing the whole task.
    """
    return [
        {"title": f"Research what sells and how it ranks for {subject}",
         "tool": "search_web",
         "args": {"query": f"{subject} trending products best sellers 2026"},
         "optional": True, "depends_on": [], "criteria": "Recent sources on what sells."},
        {"title": "Research the search terms buyers use",
         "tool": "search_web",
         "args": {"query": f"{subject} high search volume keywords SEO guide"},
         "optional": True, "depends_on": [], "criteria": "Sources naming buyer search terms."},
        {"title": "Research the dynamic techniques that convert and rank",
         "tool": "search_web",
         "args": {"query": f"{subject} ecommerce conversion rate optimisation case study"},
         "optional": True, "depends_on": [],
         "criteria": "Evidence on layout, speed and structured data that improve conversion."},
        {"title": "Find where the buyers are",
         "tool": "find_buyers",
         "args": {"product": subject},
         "optional": True, "depends_on": [],
         "criteria": "A buyer-channel plan grounded in sources."},
        {"title": "Research competitor advertising",
         "tool": "research_ads",
         "args": {"query": subject, "countries": ["US", "GB"]},
         "optional": True, "depends_on": [],
         "criteria": "Live competitor ads, or a recorded gap if Meta access is absent."},
        {"title": "Check which services are connected",
         "tool": "connector_status",
         "args": {}, "optional": True, "depends_on": [],
         "criteria": "A list of connected and missing services."},
        {"title": "Build the dynamic website",
         "tool": "build_web_app",
         "args": {
             "title": subject,
             "description": f"{subject} — browse the range, search the catalogue and ask us anything.",
             "products": [
                 {"name": f"{subject} — standard", "description": "Placeholder; replace with a "
                  "researched product and its real price.", "price": 0.0, "tags": [subject]},
             ],
         },
         "depends_on": [0], "criteria": "A runnable FastAPI + SQLite app is written."},
        {"title": "Verify the built site by running it",
         "tool": "verify_artifact",
         "args": {"path": "webapp", "repair": True},
         "depends_on": [6],
         "criteria": ("The app boots and the order flow passes its checks, after automatic "
                      "repair of any recognised fault. Required: a site that fails is not "
                      "pushed or deployed.")},
        {"title": "Push the site to GitHub",
         "tool": "push_to_github",
         "args": {"source_dir": "webapp", "repo_name": "{{SLUG}}", "private": True},
         "optional": True, "depends_on": [7],
         "criteria": "Repository contains the site, or a credential action is queued."},
        {"title": "Deploy the site live",
         "tool": "deploy_render",
         "args": {"repo": "{{SLUG}}", "name": "{{SLUG}}", "runtime": "python"},
         "optional": True, "depends_on": [8],
         "criteria": "A live URL is returned, or a credential action is queued."},
        {"title": "Write the launch report",
         "tool": "write_file",
         "args": {"path": "report.md", "content": "{{REPORT}}"},
         "depends_on": [6], "criteria": "A sourced report is written."},
    ]


def artifact_build_plan(command: str) -> list[dict[str, Any]]:
    """Build a working artifact and prove it works.

    The order matters: build the artifact, then check the result independently of
    the build step. The build step is not optional - an artifact that was not
    built is not an artifact. Writing a report last keeps the record with the
    work, and is written from the artifact's real output.
    """
    goal = _artifact_goal(command)
    return [
        {"title": f"Build a working artifact: {goal}",
         "tool": "build_artifact",
         "args": {"goal": goal},
         "depends_on": [], "criteria":
         "A self-contained program is written and run, and it exits 0 printing a "
         "real result. A program that does not run is not a finished artifact."},
        {"title": "Check the artifact independently",
         "tool": "run_tests",
         "args": {"command":
                  "python3 artifacts/*.py > /dev/null && echo artifact-reruns-clean"},
         "depends_on": [0],
         "criteria": ("The artifact runs again from a clean start and exits 0, so its "
                      "result is reproducible and not a one-off.")},
        {"title": "Write the artifact report",
         "tool": "write_file",
         "args": {"path": "report.md", "content": "{{REPORT}}"},
         "depends_on": [0], "criteria": "A report naming the artifact and its real output."},
    ]


def _artifact_goal(command: str) -> str:
    """The thing to build, taken from the command.

    "synthesise a working model of a Mobius strip" -> "a working model of a
    Mobius strip", so the goal handed to the builder is what was asked for, not
    the whole instruction.
    """
    text = command.strip().rstrip(".!?")
    m = re.search(
        r"\b(?:synthesi[sz]e|build|create|make|construct|generate|model|simulate|"
        r"develop|write|implement|produce|design)\s+(.+)$",
        text, re.I)
    if m:
        goal = m.group(1).strip()
        if goal:
            return goal[:200]
    return text[:200] or "a working model of the requested thing"


def classify_command(command: str) -> str:
    """Pick the plan template from the wording, so the operator does not have to.

    Deliberately conservative: it only chooses `web_build` or
    `business_investigation` when the words are unambiguous, and returns
    "general" otherwise (which lets the model plan, or the generic fallback).
    """
    text = command.lower()
    build_words = ("build", "create", "make", "design", "develop", "launch", "set up", "deploy")
    web_words = ("website", "web site", "web app", "webapp", "store", "storefront",
                 "shop", "ecommerce", "e-commerce", "landing page", "online store")
    if any(w in text for w in build_words) and any(w in text for w in web_words):
        return "web_build"
    # An artifact to build and run, as opposed to a business to assess. The verbs
    # are the ones that ask for a made thing ("synthesise a working model of a
    # Mobius strip"); a website is excluded above so it keeps its own plan.
    artifact_words = ("model", "simulation", "simulate", "synthesise", "synthesize",
                      "prototype", "diagram", "visualisation", "visualization",
                      "working model", "program", "script", "calculator", "solver")
    artifact_verbs = ("build", "create", "make", "construct", "generate", "synthesise",
                      "synthesize", "simulate", "model", "develop", "produce", "design")
    if any(w in text for w in artifact_words) and any(v in text for v in artifact_verbs):
        return "artifact_build"
    if re.search(r"whether\s+.*\b(is|would be)\s+worth", text) or (
            "investigate" in text and "business" in text):
        return "business_investigation"
    return "general"


def _subject(command: str) -> str:
    import re
    text = command.strip()
    patterns = [
        r"whether\s+(?:starting|opening|launching)\s+(?:a|an|the)?\s*(.+?)\s+(?:business\s+)?is\s+worth",
        r"(?:investigate|research|analyse|analyze|evaluate)\s+(?:whether\s+)?(?:starting\s+)?(?:a|an|the)?\s*(.+?)(?:\s+business)?\s*(?:is\s+worth|$)",
    ]
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            return m.group(1).strip(" .?")[:80] or "the business idea"
    return text[:80] or "the business idea"
