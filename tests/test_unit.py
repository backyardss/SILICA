"""Unit tests for the deterministic core: store, orchestrator controls,
calculator safety, planner validation, and the sync outbox.

Run with:  python3 -m pytest tests/ -q     (or: python3 tests/test_unit.py)
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("OPERATOR_TOKEN", "unit-test-token")
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="op_test_")

from app.config import Settings              # noqa: E402
from app.db import Database                  # noqa: E402
from app.gateway import ModelGateway         # noqa: E402
from app.orchestrator import Orchestrator    # noqa: E402
from app.planner import _validate_plan, build_plan, business_investigation_plan  # noqa: E402
from app.store import Store                  # noqa: E402
from app.tools import Registry               # noqa: E402
from app.tools.analysis import ToolCalc, ToolSupplierCost  # noqa: E402
from app.tools.base import ToolContext       # noqa: E402
from app.tools.development import ToolWriteFile  # noqa: E402


def _fresh():
    s = Settings.load()
    s.data_dir = __import__("pathlib").Path(tempfile.mkdtemp(prefix="op_test_"))
    db = Database(s.db_path)
    return s, Store(db), Registry(), ModelGateway(s)


def test_calc_is_deterministic_and_safe():
    tool = ToolCalc()
    ctx = ToolContext("p", "t", "s", ".", None)
    r = asyncio.run(tool.execute(
        {"expressions": {"gross": "(45 - 18)", "margin_pct": "(45-18)/45*100"}}, ctx))
    assert r.ok, r.error
    assert r.output["results"]["gross"] == 27.0
    assert abs(r.output["results"]["margin_pct"] - 60.0) < 1e-9
    # injection attempt must be rejected, not executed
    bad = asyncio.run(tool.execute({"expressions": {"x": "__import__('os').system('id')"}}, ctx))
    assert bad.output["results"]["x"].get("error")


def test_supplier_cost_landed_and_margin():
    tool = ToolSupplierCost()
    ctx = ToolContext("p", "t", "s", ".", None)
    r = asyncio.run(tool.execute(
        {"unit_cost": 18, "quantity": 100, "shipping_total": 220,
         "duty_rate": 0.12, "defect_rate": 0.03, "sell_price": 45}, ctx))
    assert r.ok
    # 18 + 2.2 + 2.16 = 22.36 ; /0.97 = 23.0515...
    assert abs(r.output["defect_adjusted_unit_cost"] - 23.0515) < 0.001
    assert r.output["gross_margin_pct"] > 0


def test_planner_validation_rejects_unknown_tools_and_accepts_valid():
    reg = Registry()
    perms = {t.name: True for t in reg.all()}
    bad = {"steps": [{"tool": "rm_rf", "args": {}}]}
    assert _validate_plan(bad, reg, perms, 40) is None
    good = {"steps": [
        {"tool": "calc", "args": {"expressions": {"x": "1+1"}}, "depends_on": []},
        {"tool": "write_file", "args": {"path": "a.md", "content": "hi"}, "depends_on": [0]},
    ]}
    plan = _validate_plan(good, reg, perms, 40)
    assert plan and len(plan) == 2


def test_planner_validation_drops_disabled_tools():
    reg = Registry()
    # A model plan asking only for a disabled tool is rejected outright, so the
    # caller falls back to the deterministic template.
    perms = {t.name: (t.name == "write_file") for t in reg.all()}
    assert _validate_plan({"steps": [{"tool": "calc", "args": {"expressions": {"x": "1"}}}]},
                          reg, perms, 40) is None

    # The deterministic template, filtered by the same permissions, keeps the
    # permitted report step and drops everything else.
    plan = build_plan("do a thing", "general", reg, perms, 40)[0]
    assert plan and all(s["tool"] == "write_file" for s in plan)

    # With every tool disabled there is no usable plan at all.
    none_perms = {t.name: False for t in reg.all()}
    assert _validate_plan({"steps": [{"tool": "calc", "args": {"expressions": {"x": "1"}}}]},
                          reg, none_perms, 40) is None
    assert build_plan("do a thing", "general", reg, none_perms, 40)[0] == []


def test_business_plan_has_human_actions_and_report():
    plan = business_investigation_plan("Investigate whether starting a small clothing business is worth it",
                                       "small clothing")
    tools = [s["tool"] for s in plan]
    assert "request_human_action" in tools
    assert tools[-1] == "write_file"
    assert any(s["tool"] == "business_model" for s in plan)


def test_write_file_blocks_path_traversal():
    tool = ToolWriteFile()
    ctx = ToolContext("proj", "t", "s", tempfile.mkdtemp(), None)
    r = asyncio.run(tool.execute({"path": "../../etc/passwd", "content": "x"}, ctx))
    assert not r.ok
    assert "escape" in (r.error or "")


def test_sync_outbox_cursor_and_ack():
    _, store, _, _ = _fresh()
    p = store.create_project("P", "obj")
    t = store.create_task(p["id"], "do something")
    items, cursor = store.pull_since(0)
    assert items and cursor > 0
    ids = [i["sync_id"] for i in items]
    n = store.acknowledge(ids)
    assert n == len(ids)
    items2, cursor2 = store.pull_since(cursor)
    assert items2 == []
    # acking again is a no-op (idempotent)
    assert store.acknowledge(ids) == 0


def test_sync_ack_is_idempotent_and_retention_prunes():
    _, store, _, _ = _fresh()
    p = store.create_project("P", "")
    items, _ = store.pull_since(0)
    store.acknowledge([i["sync_id"] for i in items])
    assert store.prune_acknowledged(0) == len(items)


def test_orchestrator_pause_resume_cancel_and_retry():
    s, store, reg, gw = _fresh()
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    orch.pause_task(t["id"])
    assert store.get_task(t["id"])["state"] == "paused"
    orch.resume_task(t["id"])
    assert store.get_task(t["id"])["state"] == "running"
    orch.cancel_task(t["id"])
    assert store.get_task(t["id"])["state"] == "cancelled"
    res = orch.retry_task(t["id"])
    assert res["ok"]


def test_done_steps_are_not_reexecuted_after_restart():
    """Simulates a worker restart: a completed step must never run again."""
    s, store, reg, gw = _fresh()
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    steps = store.create_steps(t["id"], [
        {"title": "a", "tool": "calc", "args": {"expressions": {"x": "1+1"}}, "depends_on": []},
        {"title": "b", "tool": "write_file", "args": {"path": "a.md", "content": "x"},
         "depends_on": [0]},
    ])
    store.update_step(steps[0]["id"], status="done", output_json=json.dumps({"ok": True}))
    nxt = store.next_eligible_step(t["id"])
    assert nxt["title"] == "b", "completed step must be skipped"


def test_optional_dependency_failure_does_not_block_report():
    """A failed optional research step must not prevent the report step running."""
    _, store, _, _ = _fresh()
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "cmd")
    steps = store.create_steps(t["id"], [
        {"title": "search", "tool": "search_web", "args": {"query": "x"}, "optional": True},
        {"title": "report", "tool": "write_file", "args": {"path": "r.md", "content": "x"},
         "depends_on": [0]},
    ])
    store.update_step(steps[0]["id"], status="failed", error="rate limited")
    nxt = store.next_eligible_step(t["id"])
    assert nxt is not None and nxt["title"] == "report", "optional failure must not block"
    # a required failure DOES block
    steps2 = store.create_steps(t["id"], [
        {"title": "must", "tool": "search_web", "args": {"query": "y"}},
        {"title": "after", "tool": "write_file", "args": {"path": "r2.md", "content": "x"},
         "depends_on": [0]},
    ])
    store.update_step(steps2[0]["id"], status="failed", error="boom")
    store.update_step(steps2[1]["id"], status="pending")
    nxt2 = store.next_eligible_step(t["id"])
    assert nxt2 is None or nxt2["title"] != "after", "required failure must block dependents"


def test_task_not_failed_by_optional_step_only():
    _, store, _, _ = _fresh()
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "cmd")
    steps = store.create_steps(t["id"], [
        {"title": "search", "tool": "search_web", "args": {}, "optional": True},
        {"title": "report", "tool": "write_file", "args": {}, "depends_on": [0]},
    ])
    store.update_step(steps[0]["id"], status="failed", error="x")
    store.update_step(steps[1]["id"], status="done", output_json="{}")
    assert store.any_step_failed(t["id"]) is True
    assert store.required_step_failed(t["id"]) is False


def test_model_plan_marks_evidence_steps_optional():
    """A model plan that fails a research step must not fail the whole task.

    Regression: a model-planned fetch_page step with a bad URL made the task fail,
    even though the report could still be written from the evidence collected.
    """
    from app.planner import _validate_plan
    _, _, reg, _ = _fresh()
    perms = {n: True for n in ("search_web", "fetch_page", "write_file", "business_model")}
    raw = {"steps": [
        {"title": "search", "tool": "search_web", "args": {"query": "x"}},
        {"title": "fetch", "tool": "fetch_page", "args": {"url": "https://example.org/a"}},
        {"title": "model", "tool": "business_model",
         "args": {"sell_price": 10, "unit_cost": 4}},
        {"title": "report", "tool": "write_file", "args": {"path": "r.md", "content": "x"}},
    ]}
    cleaned = _validate_plan(raw, reg, perms, 20)
    by_tool = {c["tool"]: c for c in cleaned}
    assert by_tool["search_web"]["optional"] is True, "research steps must be optional"
    assert by_tool["fetch_page"]["optional"] is True, "fetch_page must be optional"
    assert by_tool["business_model"].get("optional") is not True, "compute steps are required"
    assert by_tool["write_file"].get("optional") is not True, "the report is required"


def test_plan_dependencies_never_self_reference():
    """Dropping an invalid step must not make a later step depend on itself.

    Regression: raw-index dependencies were kept against a compacted index, so a
    step could end up depending on its own id and never become eligible. The
    worker then looped forever setting the task back to running.
    """
    from app.planner import _validate_plan
    _, store, reg, _ = _fresh()
    perms = {n: True for n in ("search_web", "business_model", "write_file")}
    raw = {"steps": [
        {"title": "search", "tool": "search_web", "args": {"query": "x"}},
        {"title": "bad", "tool": "fetch_page", "args": {"url": "not-a-url"}},  # dropped
        {"title": "model", "tool": "business_model", "args": {"sell_price": 10, "unit_cost": 4},
         "depends_on": [1]},  # points at the dropped step
        {"title": "report", "tool": "write_file", "args": {"path": "r.md", "content": "x"},
         "depends_on": [0, 1, 2]},
    ]}
    cleaned = _validate_plan(raw, reg, perms, 20)
    assert [c["tool"] for c in cleaned] == ["search_web", "business_model", "write_file"]
    # every dependency index must be strictly earlier than the step
    for i, c in enumerate(cleaned):
        for d in c["depends_on"]:
            assert isinstance(d, int) and d < i, f"step {i} has bad dep {d}"

    # and the store must refuse a self-dependency even if one is passed directly
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "cmd")
    steps = store.create_steps(t["id"], [
        {"title": "a", "tool": "search_web", "args": {}},
        {"title": "b", "tool": "write_file", "args": {}, "depends_on": [0, 1]},
    ])
    assert steps[1]["depends_on"] == [steps[0]["id"]], "self-dependency must be dropped"


def test_search_results_filtered_for_relevance():
    """A general backend sometimes answers a specific query with an unrelated page.

    Those hits must not be recorded as evidence. Unrelated pages are dropped by
    term match; dictionary-style pages are dropped by domain, since a definition
    of a query acronym is not a source about suppliers, prices or demand.
    """
    from app.tools.research import _filter_relevant, _is_low_value
    query = "top reusable water bottle brands price 2024"
    results = [
        {"title": "Top - definition of top by The Free Dictionary",
         "url": "https://thefreedictionary.com/top", "snippet": ""},
        {"title": "Best Reusable Water Bottles of 2024 - Wirecutter",
         "url": "https://nytimes.com/wirecutter/best-water-bottle",
         "snippet": "Tested for price and durability."},
    ]
    kept = _filter_relevant(query, results)
    assert len(kept) == 1 and "Wirecutter" in kept[0]["title"]

    # A dictionary entry for a query acronym is dropped by domain even though the
    # query terms appear in it (this is what polluted the MOQ research).
    moq = [{"title": "MOQ Definition & Meaning - Merriam-Webster",
            "url": "https://www.merriam-webster.com/dictionary/MOQ",
            "snippet": "minimum order quantity"},
           {"title": "Supplier MOQs explained for small retailers",
            "url": "https://example.com/moq-guide",
            "snippet": "minimum order quantity and lead time"}]
    kept2 = _filter_relevant("minimum order quantity supplier", moq)
    assert [r["url"] for r in kept2] == ["https://example.com/moq-guide"]
    assert _is_low_value("https://www.merriam-webster.com/dictionary/MOQ")
    assert not _is_low_value("https://www.supplier.example.com/pricing")
    # An unusual query matching nothing is reported as no usable evidence. The old
    # behaviour kept the whole domain-filtered set here, which is how an unrelated
    # page ("Small - Wiley Online Library" for a query containing "small") ended up
    # recorded as a source. Returning nothing lets the caller report the gap.
    odd = [{"title": "Wholesale textiles", "url": "https://example.org/t",
            "snippet": "trade directory"}]
    assert _filter_relevant("zzzq", odd) == []

    # Junk observed in a real clothing-business run must not survive. Each of these
    # matched only a generic word from the query ("small" or "investigate").
    query = "Investigate whether starting a small clothing business is worthwhile"
    junk = [
        {"title": "SMALL Synonyms & Antonyms | Thesaurus.com",
         "url": "https://www.thesaurus.com/browse/small", "snippet": ""},
        {"title": "Smallpdf - A Free Solution to all your PDF Problems",
         "url": "https://smallpdf.com/", "snippet": ""},
        {"title": "Small - Wiley Online Library",
         "url": "https://onlinelibrary.wiley.com/journal/16136829", "snippet": ""},
        {"title": "Small | Nanoscience & Nanotechnology Journal",
         "url": "https://onlinelibrary.wiley.com/journal/16136829", "snippet": ""},
        {"title": "Investigate - Etymology, Origin & Meaning - Etymonline",
         "url": "https://www.etymonline.com/word/investigate", "snippet": ""},
    ]
    assert _filter_relevant(query, junk) == []

    # Genuine on-topic results survive the same filter and keep their order.
    good = [
        {"title": "Clothing industry - Wikipedia",
         "url": "https://en.wikipedia.org/wiki/Clothing_industry",
         "snippet": "clothing manufacturing"},
        {"title": "Sourcing clothing suppliers and minimum order quantities",
         "url": "https://example.com/sourcing",
         "snippet": "clothing supplier MOQ for a small brand"},
    ]
    kept3 = _filter_relevant(query, good)
    assert [r["url"] for r in kept3] == [r["url"] for r in good]


def test_report_retries_at_smaller_budget_on_token_exhaustion():
    """The keyless provider rejects an over-large output budget for some inputs.

    That error is not retryable at the same budget, so compose_report must try a
    smaller one instead of dropping straight to a deterministic-only report. The
    narrative is recovered and the guaranteed evidence sections are still appended.
    """
    from app.gateway import ModelError
    from app.report import compose_report

    class StubGateway:
        def __init__(self):
            self.budgets = []

        async def complete(self, messages, max_tokens=2000, temperature=0.3, retries=3):
            self.budgets.append(max_tokens)
            if max_tokens == 3000:
                raise ModelError(
                    "provider 400: output_token_limit_exceeded: the model exhausted "
                    "its output token limit before producing an answer",
                    retryable=False)

            class C:
                text = "## Interpretation\nNarrative recovered at a smaller budget.\n"
                provider = "stub"
                model = "stub-model"
            return C()

    async def main():
        gw = StubGateway()
        md, sources, generator = await compose_report(
            "goal", "business_investigation", [],
            [{"title": "S", "url": "https://example.com/a"}], gw, [])
        assert gw.budgets == [3000, 2000], gw.budgets
        assert generator.startswith("model:")
        assert "Narrative recovered" in md
        assert "## Sources collected" in md, "evidence sections must still be appended"

    asyncio.run(main())


def test_written_section_dedup_handles_numbered_headings():
    """A model may number its headings; the guaranteed block must not then repeat.

    If it wrote both Estimates and Assumptions, the bundled guaranteed section is
    dropped. If it wrote only one, the guaranteed section is kept, so the other is
    not silently lost.
    """
    from app.report import _drop_written_sections

    guaranteed = ("## Calculations\ncalc body\n\n## Estimates and assumptions\nest body\n\n"
                  "## Sources collected\nsrc body\n")
    numbered = ("## 5. Calculation Steps\nmodel calc\n\n## 3. Estimates\nmodel est\n\n"
                "## 4. Assumptions\nmodel asm\n\n## 7. Sources\nmodel src\n")
    out = _drop_written_sections(guaranteed, numbered)
    assert "## Calculations" not in out
    assert "## Estimates and assumptions" not in out
    assert "## Sources collected" not in out

    partial = "## 3. Estimates\nmodel est only\n"
    out2 = _drop_written_sections(guaranteed, partial)
    assert "## Estimates and assumptions" in out2, "partial coverage must not drop it"
    assert "## Calculations" in out2


def test_human_action_queue_roundtrip():
    _, store, _, _ = _fresh()
    p = store.create_project("P", "")
    a = store.add_human_action(p["id"], None, title="Confirm quote",
                               next_step="Email supplier", why="Need real prices")
    assert a["status"] == "open"
    upd = store.update_human_action(a["id"], status="done", notes="done 12 Nov")
    assert upd["status"] == "done" and upd["notes"] == "done 12 Nov"
    items, _ = store.pull_since(0)
    kinds = {i["kind"] for i in items}
    assert "human_action" in kinds


def test_approval_gate_blocks_effectful_tool():
    """An effectful tool must never run without approval."""
    s, store, reg, gw = _fresh()

    class EffectTool(reg.get("write_file").__class__):
        name = "effect_tool"
        description = "pretend irreversible"
        effects = True
        input_schema = {"type": "object", "properties": {}, "required": []}

        async def run(self, args, ctx):
            from app.tools.base import ToolResult
            return ToolResult(ok=True, output="SHOULD NOT RUN")

    reg._tools["effect_tool"] = EffectTool()
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "danger", "tool": "effect_tool", "args": {},
                                  "depends_on": []}])
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))
    task = store.get_task(t["id"])
    assert task["state"] == "waiting_approval"
    step = store.list_steps(t["id"])[0]
    # The step is held, not failed: approval is a state the operator resolves, and a
    # failed step would be wrong because nothing was attempted yet.
    assert step["status"] == "pending"
    assert step["approval_status"] == "required"
    assert step["approval"]["ready"] is True
    # Rejecting skips it without running.
    assert orch.reject(t["id"], "no")["ok"]
    assert store.list_steps(t["id"])[0]["status"] == "skipped"
    assert store.list_steps(t["id"])[0]["approval_status"] == "rejected"


def test_approval_granted_lets_effectful_tool_run():
    """With approval the effectful tool actually runs - the gate is consent, not refusal."""
    s, store, reg, gw = _fresh()

    class EffectTool(reg.get("write_file").__class__):
        name = "effect_tool"
        description = "pretend irreversible"
        effects = True
        default_enabled = True
        input_schema = {"type": "object", "properties": {}, "required": []}

        async def run(self, args, ctx):
            from app.tools.base import ToolResult
            return ToolResult(ok=True, output="RAN")

    reg._tools["effect_tool"] = EffectTool()
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "danger", "tool": "effect_tool", "args": {},
                                  "depends_on": []}])
    store.set_task_state(t["id"], "running")

    async def _flow():
        await orch.run_task(t["id"])
        assert store.get_task(t["id"])["state"] == "waiting_approval"
        assert orch.approve(t["id"])["ok"]
        await orch.run_task(t["id"])

    asyncio.run(_flow())
    step = store.list_steps(t["id"])[0]
    assert step["status"] == "done"
    assert step["approval_status"] == "granted"
    assert step["output"]["output"] == "RAN"


def test_export_shape():
    _, store, _, _ = _fresh()
    p = store.create_project("P", "objective")
    data = {
        "export_version": 1, "projects": store.list_projects(),
        "tasks": store.list_tasks(), "events": store.list_events(),
        "human_actions": store.list_human_actions(), "settings": store.db.all_settings(),
    }
    assert data["projects"][0]["id"] == p["id"]
    json.dumps(data)  # must be serialisable


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} unit tests passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)


# ---- outbound (consequential) tools -------------------------------------

def _ctx(tmpdir):
    return ToolContext("p", "t", "s", str(tmpdir), None, workspace=str(tmpdir))


def test_purchase_order_computes_and_blocks_over_budget():
    from app.tools.outbound import ToolPurchaseOrder
    tool = ToolPurchaseOrder()
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="po_test_"))

    ok = asyncio.run(tool.execute(
        {"supplier": "Acme", "items": [{"description": "tee", "quantity": 100, "unit_cost": 3.5}],
         "shipping": 40, "budget_ceiling": 500}, _ctx(tmp)))
    assert ok.ok
    assert ok.output["subtotal"] == 350.0
    assert ok.output["total"] == 390.0
    assert ok.output["within_budget"] is True

    over = asyncio.run(tool.execute(
        {"supplier": "Acme", "items": [{"description": "tee", "quantity": 100, "unit_cost": 9.0}],
         "budget_ceiling": 500}, _ctx(tmp)))
    assert not over.ok and "exceeds the budget" in over.error


def test_send_email_without_smtp_saves_draft_and_reports_honestly():
    """No SMTP configured must not look like a sent email."""
    from app.tools.outbound import ToolSendEmail
    for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"):
        os.environ.pop(k, None)
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="em_test_"))
    r = asyncio.run(ToolSendEmail().execute(
        {"to": "a@b.com", "subject": "Hi", "body": "Hello"}, _ctx(tmp)))
    assert not r.ok
    assert "SMTP_HOST" in (r.output or {}).get("missing_credentials", [])
    assert r.output["sent"] is False
    assert __import__("pathlib").Path(r.output["saved_to"]).is_file()


def test_send_email_rejects_bad_recipient():
    from app.tools.outbound import ToolSendEmail
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="em2_test_"))
    r = asyncio.run(ToolSendEmail().execute(
        {"to": "not-an-address", "subject": "s", "body": "b"}, _ctx(tmp)))
    assert not r.ok and "recipient" in r.error


def test_register_business_uses_official_registry_only():
    from app.tools.outbound import ToolRegisterBusiness
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="reg_test_"))
    r = asyncio.run(ToolRegisterBusiness().execute(
        {"legal_name": "Test Ltd", "jurisdiction": "United Kingdom"}, _ctx(tmp)))
    assert r.ok
    assert r.output["registry"] == "Companies House"
    assert "gov.uk" in r.output["registry_url"]
    assert "not submitted" in r.output["status"].lower()


def test_publish_site_rejects_path_escape():
    from app.tools.outbound import ToolPublishSite
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="pub_test_"))
    r = asyncio.run(ToolPublishSite().execute(
        {"site_dir": "../../etc", "site_name": "x"}, _ctx(tmp)))
    assert not r.ok and "escapes" in r.error


def test_publish_site_builds_bundle_without_token():
    from app.tools.outbound import ToolPublishSite
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="pub2_test_"))
    site = tmp / "site"
    site.mkdir()
    (site / "index.html").write_text("<h1>hi</h1>")
    os.environ.pop("NETLIFY_AUTH_TOKEN", None)
    r = asyncio.run(ToolPublishSite().execute(
        {"site_dir": "site", "site_name": "my-site"}, _ctx(tmp)))
    assert not r.ok
    assert (r.output or {})["published"] is False
    assert "NETLIFY_AUTH_TOKEN" in r.output["missing_credential"]
    assert __import__("pathlib").Path(r.output["bundle"]).is_file()


# ---- connectors: connect the work to real services ----------------------

def _cctx(store, project_id, tmpdir):
    return ToolContext(project_id, "t", "s", str(tmpdir), None,
                       store=store, workspace=str(tmpdir))


def test_connector_status_lists_every_service_and_credential():
    from app.tools.connectors import ToolConnectorStatus
    _, store, _, _ = _fresh()
    p = store.create_project("C", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="cs_test_"))
    for k in ("GITHUB_TOKEN", "RENDER_API_KEY", "NETLIFY_AUTH_TOKEN"):
        os.environ.pop(k, None)
    r = asyncio.run(ToolConnectorStatus().execute({}, _cctx(store, p["id"], tmp)))
    assert r.ok
    names = {c["service"] for c in r.output["connectors"]}
    assert {"github", "render", "wordpress", "meta_ads", "instagram"} <= names
    assert r.output["connected"] == []


def test_push_to_github_refuses_secret_files_before_anything_else():
    """A .env in the tree must be refused even with no token configured."""
    from app.tools.connectors import ToolPushToGithub
    _, store, _, _ = _fresh()
    p = store.create_project("C", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="gh_test_"))
    (tmp / "site").mkdir()
    (tmp / "site" / "index.html").write_text("<h1>x</h1>")
    (tmp / "site" / ".env").write_text("GITHUB_TOKEN=leak")
    os.environ.pop("GITHUB_TOKEN", None)
    r = asyncio.run(ToolPushToGithub().execute(
        {"source_dir": "site", "repo_name": "demo"}, _cctx(store, p["id"], tmp)))
    assert not r.ok and "secret" in r.error.lower()


def test_push_to_github_without_token_records_one_human_action():
    from app.tools.connectors import ToolPushToGithub
    _, store, _, _ = _fresh()
    p = store.create_project("C", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="gh2_test_"))
    (tmp / "site").mkdir()
    (tmp / "site" / "index.html").write_text("<h1>x</h1>")
    os.environ.pop("GITHUB_TOKEN", None)
    for _ in range(3):
        r = asyncio.run(ToolPushToGithub().execute(
            {"source_dir": "site", "repo_name": "demo"}, _cctx(store, p["id"], tmp)))
    assert not r.ok
    assert r.output["missing_credential"] == "GITHUB_TOKEN"
    actions = store.list_human_actions(project_id=p["id"])
    assert len(actions) == 1, "the same missing credential must not queue up copies"
    assert "GITHUB_TOKEN" in actions[0]["title"]


def test_deploy_render_without_key_says_so():
    from app.tools.connectors import ToolDeployRender
    _, store, _, _ = _fresh()
    p = store.create_project("C", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="rd_test_"))
    os.environ.pop("RENDER_API_KEY", None)
    r = asyncio.run(ToolDeployRender().execute(
        {"repo": "me/app", "name": "x"}, _cctx(store, p["id"], tmp)))
    assert not r.ok and r.output["missing_credential"] == "RENDER_API_KEY"
    assert "750" in r.error or "RENDER_API_KEY" in r.error


def test_wordpress_publish_without_creds_says_so():
    from app.tools.connectors import ToolWordpressPublish
    _, store, _, _ = _fresh()
    p = store.create_project("C", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="wp_test_"))
    for k in ("WORDPRESS_URL", "WORDPRESS_USER", "WORDPRESS_APP_PASSWORD"):
        os.environ.pop(k, None)
    r = asyncio.run(ToolWordpressPublish().execute(
        {"title": "t", "content": "c"}, _cctx(store, p["id"], tmp)))
    assert not r.ok and r.output["missing_credential"] == "WORDPRESS_APP_PASSWORD"


# ---- marketing: find and reach buyers ------------------------------------

def test_launch_ad_campaign_refuses_without_budget():
    from app.tools.marketing import ToolLaunchAdCampaign
    _, store, _, _ = _fresh()
    p = store.create_project("M", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="ad_test_"))
    os.environ["META_ACCESS_TOKEN"] = "x"
    os.environ["META_AD_ACCOUNT_ID"] = "act_1"
    os.environ["META_PAGE_ID"] = "1"
    try:
        r = asyncio.run(ToolLaunchAdCampaign().execute(
            {"name": "c", "daily_budget": 0.5, "destination_url": "https://e.com"},
            _cctx(store, p["id"], tmp)))
        assert not r.ok and "1.00" in r.error
    finally:
        for k in ("META_ACCESS_TOKEN", "META_AD_ACCOUNT_ID", "META_PAGE_ID"):
            os.environ.pop(k, None)


def test_launch_ad_campaign_without_creds_says_so():
    from app.tools.marketing import ToolLaunchAdCampaign
    _, store, _, _ = _fresh()
    p = store.create_project("M", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="ad2_test_"))
    for k in ("META_ACCESS_TOKEN", "META_AD_ACCOUNT_ID", "META_PAGE_ID"):
        os.environ.pop(k, None)
    r = asyncio.run(ToolLaunchAdCampaign().execute(
        {"name": "c", "daily_budget": 5, "destination_url": "https://e.com"},
        _cctx(store, p["id"], tmp)))
    assert not r.ok and r.output["missing_credential"] == "META_ACCESS_TOKEN"


def test_research_ads_without_token_does_not_fabricate_ads():
    """The Ad Library now needs a token; the tool must report the gap, not invent ads."""
    from app.tools.marketing import ToolResearchAds
    _, store, _, _ = _fresh()
    p = store.create_project("M", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="ads_test_"))
    os.environ.pop("META_ACCESS_TOKEN", None)
    r = asyncio.run(ToolResearchAds().execute(
        {"query": "linen shirt", "countries": ["GB"]}, _cctx(store, p["id"], tmp)))
    assert not r.ok
    assert r.output["ads"] == []
    assert any("Meta" in a["title"] for a in store.list_human_actions(project_id=p["id"]))


def test_all_new_tools_declare_their_contract():
    """Every consequential tool must be effects=True, default-off, and declare credentials."""
    reg = Registry()
    for name in ("push_to_github", "deploy_render", "wordpress_publish",
                 "launch_ad_campaign"):
        t = reg.get(name)
        assert t is not None, f"{name} is not registered"
        assert t.effects is True, f"{name} must be gated on approval"
        assert t.default_enabled is False, f"{name} must be off by default"
        assert t.timeout > 0
    assert reg.get("connector_status").effects is False
    assert reg.get("find_buyers").effects is False


# ---- dynamic web app generator -------------------------------------------

def test_build_web_app_generates_a_real_dynamic_app():
    """The generated app must be a database-backed FastAPI app, not static HTML."""
    from app.tools.webapp import ToolBuildWebApp
    _, store, _, _ = _fresh()
    p = store.create_project("S", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="web_test_"))
    r = asyncio.run(ToolBuildWebApp().execute({
        "title": "Nord Linen", "description": "Linen shirts.",
        "currency": "GBP", "free_shipping_over": 60,
        "products": [{"name": "Coastal Shirt", "description": "Soft linen.", "price": 59.0,
                      "tags": ["linen"]}]}, _cctx(store, p["id"], tmp)))
    assert r.ok, r.error
    app = tmp / "webapp"
    main = (app / "app" / "main.py").read_text()
    # Dynamic, not static: a database, a query, a form handler and SEO endpoints.
    assert "sqlite3" in main
    assert "CREATE TABLE IF NOT EXISTS products" in main
    assert "SELECT * FROM products WHERE name LIKE" in main
    assert '@app.post("/contact")' in main
    assert '@app.get("/sitemap.xml")' in main
    assert "schema.org" in (app / "templates" / "product.html").read_text()
    # It must actually be valid Python.
    import ast
    ast.parse(main)
    assert (app / "requirements.txt").is_file()
    assert (app / "render.yaml").is_file()
    assert r.output["dynamic"] is True
    assert r.output["products"] == 1


def test_build_web_app_rejects_empty_and_bad_input():
    from app.tools.webapp import ToolBuildWebApp
    _, store, _, _ = _fresh()
    p = store.create_project("S", "")
    tmp = __import__("pathlib").Path(tempfile.mkdtemp(prefix="web2_test_"))
    r = asyncio.run(ToolBuildWebApp().execute({"title": "x", "products": []},
                                              _cctx(store, p["id"], tmp)))
    assert not r.ok and "product" in r.error
    r = asyncio.run(ToolBuildWebApp().execute(
        {"title": "x", "products": [{"name": "a", "price": "not-a-number"}]},
        _cctx(store, p["id"], tmp)))
    assert not r.ok and "number" in r.error


# ---- connect-and-launch: planner, blocked status, connectors endpoint ----

def test_classify_command_picks_the_right_template():
    from app.planner import classify_command
    assert classify_command("Build me a website for selling linen shirts") == "web_build"
    assert classify_command("Design an online store for candles") == "web_build"
    assert classify_command(
        "Investigate whether starting a small clothing business is worthwhile"
    ) == "business_investigation"
    # Anything ambiguous stays general so the model can plan it.
    assert classify_command("Compare two suppliers") == "general"


def test_web_build_plan_orders_build_before_deploy():
    """A service cannot deploy before its repository exists; order is correctness."""
    from app.planner import web_build_plan
    plan = web_build_plan("build a linen store", "linen store")
    tools = [s["tool"] for s in plan]
    build_i = tools.index("build_web_app")
    push_i = tools.index("push_to_github")
    deploy_i = tools.index("deploy_render")
    assert build_i < push_i < deploy_i
    # The launch steps are optional: a missing credential holds them, not the task.
    assert plan[push_i].get("optional") is True
    assert plan[deploy_i].get("optional") is True
    assert not plan[build_i].get("optional")


def test_blocked_step_is_not_a_failure():
    """A step waiting on a credential must not fail the task or block dependents."""
    from app.tools.base import Tool, ToolContext, ToolResult
    from app.gateway import ModelGateway
    from app.orchestrator import Orchestrator

    class NeedsCreds(Tool):
        name = "needs_creds"
        description = "reports a missing credential"
        input_schema = {"type": "object", "properties": {}}
        effects = True
        default_enabled = False
        timeout = 5

        async def run(self, args, ctx):
            return ToolResult(ok=False, error="needs SOME_TOKEN",
                              output={"done": False, "missing_credential": "SOME_TOKEN"},
                              summary="needs_creds: SOME_TOKEN not configured")

    s, store, _, gw = _fresh()
    reg = Registry()
    reg._tools["needs_creds"] = NeedsCreds()
    db_perms = {t.name: True for t in reg.all()}
    store.db.set_setting("tool_permissions", db_perms)
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "need", "tool": "needs_creds", "args": {},
                                  "depends_on": [], "optional": False}])
    store.set_task_state(t["id"], "running")

    async def _flow():
        await orch.run_task(t["id"])
        assert orch.approve(t["id"])["ok"]   # approve the effectful gate
        await orch.run_task(t["id"])

    asyncio.run(_flow())
    step = store.list_steps(t["id"])[0]
    assert step["status"] == "blocked", step["status"]
    assert not store.required_step_failed(t["id"])
    assert store.all_steps_terminal(t["id"])
    task = store.get_task(t["id"])
    assert task["state"] == "completed"
    assert "waiting on you" in task["result_summary"]


def test_launch_steps_stay_visible_when_tools_are_disabled():
    """The operator must see that going live is the next step, not a plan that
    silently stops at 'here is a folder'."""
    from app.planner import build_plan
    reg = Registry()
    plan, _ = build_plan("build a website for selling linen shirts", "web_build",
                         reg, {}, 12)  # nothing enabled beyond defaults
    tools = [s["tool"] for s in plan]
    assert "push_to_github" in tools
    assert "deploy_render" in tools


def test_disabled_effectful_tool_is_held_not_run():
    """A disabled tool must never execute; the step is held and the operator is told."""
    from app.orchestrator import Orchestrator
    s, store, reg, gw = _fresh()
    # push_to_github is effectful and off by default. Force it on in the plan by
    # using the web_build template, which keeps effectful steps visible.
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "build a website for selling linen shirts", kind="web_build")

    async def _run_until_held():
        # Run a bounded number of steps; stop as soon as a blocked step appears.
        for _ in range(40):
            await orch.run_task(t["id"])
            if store.blocked_steps(t["id"]):
                break

    asyncio.run(_run_until_held())
    blocked = store.blocked_steps(t["id"])
    assert blocked, "expected a held step for the disabled launch tool"
    held_tools = {b["tool"] for b in blocked}
    assert "push_to_github" in held_tools, held_tools
    # Every held step must name what to do about it.
    titles = {a["title"] for a in store.list_human_actions(project_id=p["id"])}
    assert any("push_to_github" in x for x in titles), titles
