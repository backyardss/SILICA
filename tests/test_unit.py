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
    # Unit tests are hermetic: they must not depend on a reachable model provider.
    # The reactive loop and the model planner are exercised through stubs in the
    # tests that care about them; everywhere else the deterministic path is the
    # right default, so a test never waits on the network.
    s.reactive = False
    s.offline_mode = True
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


# ==================== UPI payments (money in only) ====================

def test_upi_id_validation_accepts_and_rejects():
    from app.payments import validate_upi_id
    for good in ["name@okhdfcbank", "a.b-c_1@ybl", "shop@paytm"]:
        ok, err = validate_upi_id(good)
        assert ok, (good, err)
    for bad in ["", "noatsign", "name@", "@bank", "name @bank", "name@bank/path",
                "name@bank?x=1", "http://name@bank"]:
        ok, _ = validate_upi_id(bad)
        assert not ok, f"should reject: {bad!r}"


def test_upi_uri_is_wellformed_and_escapes():
    from app.payments import upi_payment_uri
    uri = upi_payment_uri("shop@okhdfcbank", "Anshul's Shop", 249.5, "Order ORD-1", "INR")
    assert uri.startswith("upi://pay?")
    assert "pa=shop%40okhdfcbank" in uri          # @ must be percent-encoded
    assert "am=249.50" in uri                     # two decimals
    assert "cu=INR" in uri
    # A bad UPI ID must raise rather than produce a malformed link.
    try:
        upi_payment_uri("bad id")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for an invalid UPI ID")


def test_payment_store_setup_change_and_password_gate():
    _, store, _, _ = _fresh()
    from app.payments import PaymentStore
    ps = PaymentStore(store.db)

    assert not ps.is_configured()
    # First-time setup.
    ok, msg = ps.set_credentials("shop@okhdfcbank", "hunter2secret", "Anshul's Shop")
    assert ok, msg
    assert ps.is_configured()

    # The public status must never reveal the full UPI ID or any hash.
    pub = ps.public_status()
    assert "shop@okhdfcbank" not in json.dumps(pub)
    assert "password_hash" not in pub and "salt" not in pub
    assert pub["upi_id_masked"].endswith("@okhdfcbank")

    # A second setup attempt is refused; changes need the password.
    ok, msg = ps.set_credentials("other@ybl", "anotherpassword")
    assert not ok, "second setup must be refused"

    # Wrong password cannot redirect money.
    ok, msg = ps.change("wrong-password", upi_id="attacker@ybl")
    assert not ok and "incorrect" in msg
    assert ps.export_for_backup()["upi_id"] == "shop@okhdfcbank"

    # Correct password changes the UPI ID.
    ok, msg = ps.change("hunter2secret", upi_id="newshop@ybl")
    assert ok, msg
    assert ps.export_for_backup()["upi_id"] == "newshop@ybl"

    # Changing the password requires the current one, and the new one works.
    ok, _ = ps.change("hunter2secret", new_password="thirdpassword")
    assert ok
    assert ps.verify_password("thirdpassword")
    assert not ps.verify_password("hunter2secret")


def test_payment_store_rejects_short_password_and_bad_upi():
    _, store, _, _ = _fresh()
    from app.payments import PaymentStore
    ps = PaymentStore(store.db)
    ok, msg = ps.set_credentials("shop@okhdfcbank", "123")
    assert not ok and "6 characters" in msg
    ok, msg = ps.set_credentials("not-a-upi", "longenough1")
    assert not ok and "name@bank" in msg
    assert not ps.is_configured()


def test_qr_svg_is_real_svg_and_offline():
    from app.payments import qr_svg, upi_payment_uri
    svg = qr_svg(upi_payment_uri("shop@okhdfcbank", "Shop", 10.0))
    assert svg, "segno should produce an SVG"
    assert svg.lstrip().startswith("<svg")
    assert "</svg>" in svg
    # No third-party request: the operator's UPI ID must not be sent anywhere.
    assert "http" not in svg.replace("http://www.w3.org", "")


def test_build_web_app_embeds_payment_when_configured():
    s, store, reg, _ = _fresh()
    from app.payments import PaymentStore
    PaymentStore(store.db).set_credentials("shop@okhdfcbank", "hunter2secret", "Anshul's Shop")

    tool = reg.get("build_web_app")
    ctx = ToolContext("p", "t", "s", str(s.data_dir), s, store=store)
    r = asyncio.run(tool.execute({
        "title": "Linen Shirts", "path": "shop1",
        "products": [{"name": "Linen Shirt", "description": "Cool linen.", "price": 1499,
                      "currency": "INR"}],
    }, ctx))
    assert r.ok, r.error
    assert r.output["payments"]["embedded"] is True
    assert r.output["payments"]["status"] == "embedded from saved UPI details"
    root = __import__("pathlib").Path(s.data_dir) / "workspaces" / "p" / "shop1"
    main_py = (root / "app" / "main.py").read_text()
    assert 'UPI_ID = "shop@okhdfcbank"' in main_py      # embedded, not a placeholder
    assert "__UPI_ID__" not in main_py
    assert "@app.post(\"/order\")" in main_py
    assert "@app.get(\"/pay/{reference}\"" in main_py
    assert (root / "templates" / "pay.html").exists()


def test_build_web_app_without_upi_generates_safe_pay_page():
    s, store, reg, _ = _fresh()
    tool = reg.get("build_web_app")
    ctx = ToolContext("p", "t", "s", str(s.data_dir), s, store=store)
    r = asyncio.run(tool.execute({
        "title": "No Pay Shop", "path": "shop2",
        "products": [{"name": "Thing", "price": 5, "currency": "INR"}],
    }, ctx))
    assert r.ok, r.error
    assert r.output["payments"]["embedded"] is False
    assert r.output["payments"]["status"] == "not configured"
    root = __import__("pathlib").Path(s.data_dir) / "workspaces" / "p" / "shop2"
    main_py = (root / "app" / "main.py").read_text()
    assert 'UPI_ID = ""' in main_py


def test_build_web_app_accept_payments_false_disables():
    s, store, reg, _ = _fresh()
    from app.payments import PaymentStore
    PaymentStore(store.db).set_credentials("shop@okhdfcbank", "hunter2secret")
    tool = reg.get("build_web_app")
    ctx = ToolContext("p", "t", "s", str(s.data_dir), s, store=store)
    r = asyncio.run(tool.execute({
        "title": "Opted Out", "path": "shop3", "accept_payments": False,
        "products": [{"name": "Thing", "price": 5, "currency": "INR"}],
    }, ctx))
    assert r.ok, r.error
    assert r.output["payments"]["embedded"] is False
    assert r.output["payments"]["status"] == "disabled by request"


def test_build_web_app_escapes_quotes_in_title_and_payee():
    """A quote or angle bracket must not break the generated Python or inject HTML."""
    import ast
    s, store, reg, _ = _fresh()
    from app.payments import PaymentStore
    PaymentStore(store.db).set_credentials("shop@okhdfcbank", "hunter2secret",
                                           'O\'Brien "Best" <Shop>')
    tool = reg.get("build_web_app")
    ctx = ToolContext("p", "t", "s", str(s.data_dir), s, store=store)
    r = asyncio.run(tool.execute({
        "title": 'Anshul\'s "Linen" <Shirts>', "path": "esc",
        "products": [{"name": "Shirt", "price": 10, "currency": "INR"}]}, ctx))
    assert r.ok, r.error
    root = __import__("pathlib").Path(s.data_dir) / "workspaces" / "p" / "esc"
    main_py = (root / "app" / "main.py").read_text()
    ast.parse(main_py)  # must be valid Python
    assert 'PAYEE_NAME = "O\'Brien \\"Best\\" <Shop>"' in main_py
    # Title lands in HTML literals; it must be escaped, not raw.
    base = (root / "templates" / "base.html").read_text()
    assert "<Shirts>" not in base
    assert "&lt;Shirts&gt;" in base
    # The payee reaches HTML only as a Jinja variable (autoescaped at render),
    # so no placeholder may survive into any generated file.
    for f in ("app/main.py", "templates/base.html", "templates/pay.html"):
        text = (root / f).read_text()
        assert "__PAYEE_NAME__" not in text, f
        assert "__TITLE__" not in text, f
        assert "__UPI_ID__" not in text, f


def test_generated_order_price_is_not_buyer_controllable():
    """The catalogue price is authoritative; the form cannot set the amount."""
    s, store, reg, _ = _fresh()
    tool = reg.get("build_web_app")
    ctx = ToolContext("p", "t", "s", str(s.data_dir), s, store=store)
    r = asyncio.run(tool.execute({
        "title": "Shop", "path": "price",
        "products": [{"name": "Linen Shirt", "price": 1499, "currency": "INR"}]}, ctx))
    assert r.ok, r.error
    main_py = (__import__("pathlib").Path(s.data_dir) / "workspaces" / "p"
               / "price" / "app" / "main.py").read_text()
    # The price must come from the products table, and the buyer's field is gone.
    assert "SELECT name,price FROM products WHERE slug=?" in main_py
    assert "def _clean_amount" in main_py
    assert 'name="amount"' not in main_py
    assert "unknown product" in main_py


def test_clean_amount_rejects_bad_values():
    """The generated _clean_amount must neutralise tampered and malformed input."""
    import re as _re
    from app.tools.webapp import MAIN_PY
    ns: dict = {}
    m = _re.search(r"def _clean_amount.*?return round\(min\(value, 100_000_000\.0\), 2\)",
                   MAIN_PY, _re.S)
    assert m, "expected _clean_amount in the generated template"
    src = "import math\n" + m.group(0)
    exec(src, ns)  # noqa: S102 - exercising our own generated helper
    clean = ns["_clean_amount"]
    assert clean("1499") == 1499.0
    assert clean("1") == 1.0
    for bad in ["-500", "nan", "inf", "-inf", "abc", "", None]:
        assert clean(bad) == 0.0, bad
    assert clean("1e308") == 100_000_000.0


# ---------------------------------------------------------------------------
# Artifact verification and self-repair (app/verify.py)
# ---------------------------------------------------------------------------

def _build_site(s, store, path="webapp", price=1499.0):
    """Generate a real shop with the build tool and return its root."""
    from app.tools.webapp import ToolBuildWebApp
    ctx = ToolContext("p", "t", "s", str(s.data_dir), s, store=store)
    r = asyncio.run(ToolBuildWebApp().execute(
        {"title": "Shop", "path": path,
         "products": [{"name": "Linen Shirt", "price": price, "currency": "INR"}]}, ctx))
    assert r.ok, r.error
    return __import__("pathlib").Path(r.output["root"])


def test_verifier_passes_a_correct_generated_site():
    s, store, reg, _ = _fresh()
    from app.verify import verify_fastapi_shop
    root = _build_site(s, store)
    report = verify_fastapi_shop(root)
    assert report.ok, report.summary()
    names = {c.name for c in report.checks}
    assert "order price is not buyer-controllable" in names
    assert "malformed input does not crash" in names


def test_verifier_catches_buyer_controlled_price():
    """The verifier must fail a site that trusts the buyer's posted amount."""
    s, store, reg, _ = _fresh()
    from app.verify import verify_fastapi_shop
    root = _build_site(s, store)
    main_py = root / "app" / "main.py"
    text = main_py.read_text()
    text = text.replace('         _clean_amount(row["price"]), "INR",',
                        '         _clean_amount(amount), "INR",')
    text = text.replace(
        'def order(product_slug: str = Form(""), item: str = Form(""),\n'
        '          customer_name: str = Form(""),',
        'def order(product_slug: str = Form(""), item: str = Form(""),\n'
        '          amount: float = Form(0.0), customer_name: str = Form(""),')
    main_py.write_text(text)
    report = verify_fastapi_shop(root)
    assert not report.ok
    assert any(c.name == "order price is not buyer-controllable" for c in report.failures())


def test_verifier_catches_syntax_error_from_unescaped_quote():
    s, store, reg, _ = _fresh()
    from app.verify import verify_fastapi_shop
    root = _build_site(s, store)
    main_py = root / "app" / "main.py"
    text = main_py.read_text()
    text = text.replace('PAYEE_NAME = ""', 'PAYEE_NAME = "O\'Brien "Best""')
    main_py.write_text(text)
    report = verify_fastapi_shop(root)
    assert not report.ok
    assert any(c.name == "parses as Python" for c in report.failures())


def test_verify_and_repair_heals_a_buyer_controlled_price():
    """The loop fixes the price bug on its own, with no model and no human."""
    s, store, reg, _ = _fresh()
    from app.verify import verify_and_repair
    root = _build_site(s, store)
    main_py = root / "app" / "main.py"
    text = main_py.read_text()
    text = text.replace('         _clean_amount(row["price"]), "INR",',
                        '         _clean_amount(amount), "INR",')
    text = text.replace(
        'def order(product_slug: str = Form(""), item: str = Form(""),\n'
        '          customer_name: str = Form(""),',
        'def order(product_slug: str = Form(""), item: str = Form(""),\n'
        '          amount: float = Form(0.0), customer_name: str = Form(""),')
    main_py.write_text(text)
    outcome = verify_and_repair(root)
    assert outcome.ok, outcome.error
    assert any(r.changed and r.rule == "price-from-catalogue" for r in outcome.repairs)
    # The repair must have written a file that passes on its own.
    from app.verify import verify_fastapi_shop
    assert verify_fastapi_shop(root).ok


def test_verify_and_repair_heals_a_syntax_error():
    s, store, reg, _ = _fresh()
    from app.verify import verify_and_repair
    root = _build_site(s, store)
    main_py = root / "app" / "main.py"
    text = main_py.read_text()
    text = text.replace('PAYEE_NAME = ""', 'PAYEE_NAME = "O\'Brien "Best""')
    main_py.write_text(text)
    outcome = verify_and_repair(root)
    assert outcome.ok, outcome.error
    assert any(r.changed and r.rule == "requote-string-literals" for r in outcome.repairs)


def test_verify_and_repair_gives_up_bounded():
    """An unrecognised failure must stop after the round limit, not loop forever."""
    s, store, reg, _ = _fresh()
    from app.verify import verify_and_repair, VerifyReport, Check
    root = _build_site(s, store)
    calls = {"n": 0}

    def verify():
        calls["n"] += 1
        return VerifyReport(target=str(root), ok=False,
                            checks=[Check("always fails", False, "nope")])

    def repair(report):
        return []  # no rule applies

    outcome = verify_and_repair(root, verify=verify, repair=repair, max_rounds=3)
    assert not outcome.ok
    assert calls["n"] == 1  # no repair applied, so no pointless re-verify


def test_verifier_runs_a_broad_check_suite():
    """The verifier covers structure, pages, orders, SEO and payments, not just one path."""
    s, store, reg, _ = _fresh()
    from app.verify import verify_fastapi_shop
    report = verify_fastapi_shop(_build_site(s, store))
    assert report.ok, report.summary()
    groups = {c.group for c in report.checks}
    assert {"structure", "syntax", "import", "core", "pages", "seo", "payments"} <= groups
    assert len(report.checks) >= 20, len(report.checks)


def test_verifier_detects_each_bug_class():
    """Every injected fault must be caught, and the loop must fix it unaided."""
    s, store, reg, _ = _fresh()
    from app.verify import verify_and_repair, verify_fastapi_shop

    def mutate_price(root):
        mp = root / "app" / "main.py"
        t = mp.read_text().replace('_clean_amount(row["price"]), "INR",',
                                   '_clean_amount(amount), "INR",')
        t = t.replace('def order(product_slug: str = Form(""), item: str = Form(""),',
                      'def order(product_slug: str = Form(""), item: str = Form(""),\n'
                      '          amount: float = Form(0.0),')
        mp.write_text(t)

    def mutate_unknown(root):
        mp = root / "app" / "main.py"
        mp.write_text(mp.read_text().replace(
            '    if row is None:\n        conn.close()\n'
            '        raise HTTPException(status_code=400, detail="unknown product")\n', ""))

    def mutate_health(root):
        mp = root / "app" / "main.py"
        mp.write_text(mp.read_text().replace('return {"ok": True}', 'return {"ok": False}'))

    def delete_template(root):
        (root / "templates" / "pay.html").unlink()

    def empty_products(root):
        (root / "data" / "products.json").write_text("")

    def corrupt_products(root):
        (root / "data" / "products.json").write_text("{not json")

    def remove_sitemap(root):
        mp = root / "app" / "main.py"
        mp.write_text(mp.read_text().replace('@app.get("/sitemap.xml")',
                                             '@app.get("/sitemap-gone.xml")'))

    def break_main(root):
        (root / "app" / "main.py").write_text("this is not python (")

    def delete_render_yaml(root):
        (root / "render.yaml").unlink()

    mutators = [mutate_price, mutate_unknown, mutate_health, delete_template,
                empty_products, corrupt_products, remove_sitemap, break_main,
                delete_render_yaml]
    for mutate in mutators:
        s, store, reg, _ = _fresh()
        root = _build_site(s, store)
        mutate(root)
        assert not verify_fastapi_shop(root).ok, f"{mutate.__name__} was not detected"
        outcome = verify_and_repair(root)
        assert outcome.ok, f"{mutate.__name__} was not repaired: {outcome.error}"
        assert verify_fastapi_shop(root).ok, f"{mutate.__name__} still fails after repair"


def test_repair_escalates_to_the_model_for_a_novel_fault():
    """When no rule applies and regeneration is refused, the model is asked and its patch applied."""
    s, store, reg, _ = _fresh()
    from app.verify import verify_and_repair_async, verify_fastapi_shop
    root = _build_site(s, store)
    main_py = root / "app" / "main.py"
    good_main = main_py.read_text()
    good_products = (root / "data" / "products.json").read_text()
    # A novel fault, plus destroyed provenance and catalogue, so the only way
    # back is the model.
    main_py.write_text(good_main.replace('def health() -> dict:\n    return {"ok": True}',
                                         'def health() -> dict:\n    return {"status": "up"}'))
    (root / ".silica" / "spec.json").unlink()
    (root / "store.db").unlink(missing_ok=True)
    (root / "data" / "products.json").write_text("{corrupt")
    assert not verify_fastapi_shop(root).ok

    class StubComp:
        def __init__(self, text):
            self.text = text
            self.provider = "stub"

    class StubGateway:
        async def complete(self, messages, **kw):
            payload = {"files": {"app/main.py": good_main,
                                 "data/products.json": good_products}}
            return StubComp("```json\n" + __import__("json").dumps(payload) + "\n```")

    outcome = asyncio.run(verify_and_repair_async(root, gateway=StubGateway()))
    assert outcome.ok, outcome.error
    assert any(r.changed and r.rule == "model-patch" for r in outcome.repairs)


def test_model_patch_is_validated_before_it_is_applied():
    """A model patch that is unsafe, invalid, or a no-op must be rejected."""
    from app.verify import _apply_model_patch
    import pathlib as _pl
    root = _pl.Path(tempfile.mkdtemp(prefix="patch_"))
    (root / "app").mkdir()
    (root / "app" / "main.py").write_text("x = 1\n")

    assert not _apply_model_patch(root, '{"files": {"../../etc/passwd": "x"}}', "s").changed
    assert not _apply_model_patch(root, '{"files": {"etc/passwd": "x"}}', "s").changed
    assert not _apply_model_patch(root, '{"files": {"app/main.py": "def b(: pass"}}', "s").changed
    assert not _apply_model_patch(root, '{"files": {"data/products.json": "{n"}}', "s").changed
    assert not _apply_model_patch(root, '{"files": {"app/main.py": "x = 1\\n"}}', "s").changed
    assert not _apply_model_patch(root, "not json at all", "s").changed
    # A valid patch is applied.
    assert _apply_model_patch(root, '{"files": {"app/main.py": "x = 2\\n"}}', "s").changed
    assert (root / "app" / "main.py").read_text() == "x = 2\n"


def test_regeneration_preserves_the_catalogue():
    """Regenerating from templates must not lose or invent products."""
    s, store, reg, _ = _fresh()
    from app.verify import _regenerate_site, verify_fastapi_shop
    import json as _json
    root = _build_site(s, store)
    before = _json.loads((root / "data" / "products.json").read_text())
    # Corrupt a template file; regeneration should restore it.
    (root / "templates" / "index.html").write_text("<html>broken</html>")
    rep = _regenerate_site(root)
    assert rep.changed
    after = _json.loads((root / "data" / "products.json").read_text())
    assert [p["name"] for p in after] == [p["name"] for p in before]
    assert verify_fastapi_shop(root).ok


def test_repair_refuses_to_regenerate_without_a_catalogue():
    """If the products cannot be recovered, regeneration must not wipe the site."""
    s, store, reg, _ = _fresh()
    from app.verify import _regenerate_site
    root = _build_site(s, store)
    (root / "data" / "products.json").write_text("{corrupt")
    (root / ".silica" / "spec.json").unlink()
    (root / "store.db").unlink(missing_ok=True)
    rep = _regenerate_site(root)
    assert not rep.changed
    assert "no products" in rep.detail.lower()


# ---------------------------------------------------------------------------
# Step self-repair: diagnose a failed step and fix it, not just retry blindly
# ---------------------------------------------------------------------------

def test_classify_failure_categories():
    from app.recovery import classify_failure
    known = ["search_web", "calc"]
    assert classify_failure(tool="ghost", error="", known_tools=known).category == "unknown-tool"
    assert classify_failure(tool="search_web", error="HTTP 429 too many requests",
                            known_tools=known).category == "transient"
    assert classify_failure(tool="search_web", error="request timed out",
                            known_tools=known).retryable
    d = classify_failure(tool="calc", error="'expressions' is required",
                         known_tools=known)
    assert d.category == "bad-args" and d.repairable
    assert classify_failure(tool="calc", error="boom", known_tools=known).category == "tool-error"


def test_validate_repair_rejects_bad_proposals():
    from app.recovery import validate_repair
    reg = Registry()
    # unknown tool
    assert validate_repair({"tool": "nope", "args": {}}, reg)[2]
    # args not an object
    assert validate_repair({"tool": "calc", "args": "x"}, reg)[2]
    # schema violation (calc needs `expressions`)
    assert validate_repair({"tool": "calc", "args": {}}, reg)[2]
    # a valid proposal passes
    tool, args, err = validate_repair(
        {"tool": "calc", "args": {"expressions": {"a": "1+1"}}}, reg)
    assert not err and tool == "calc" and args["expressions"]["a"] == "1+1"


def test_orchestrator_repairs_a_step_with_bad_arguments():
    """A step whose args are rejected is corrected by the model and re-run for real."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    s.max_step_repairs = 2

    class RepairGateway:
        async def complete(self, messages, **kw):
            class C:
                text = ('{"tool": "calc", "args": {"expressions": {"gross": "(45-18)"}}, '
                        '"reason": "use a valid expression map"}')
                provider = "stub"
            return C()

    orch = Orchestrator(s, store, reg, RepairGateway())
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    # `expressions` must be a mapping; a bare string fails validation.
    store.create_steps(t["id"], [{"title": "compute", "tool": "calc",
                                  "args": {"expressions": "nope"}, "depends_on": []}])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')  # plan already chosen; skip re-planning
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))

    step = store.list_steps(t["id"])[0]
    assert step["status"] == "done", step
    assert step["output"]["output"]["results"]["gross"] == 27.0
    kinds = {e["kind"] for e in store.list_events()}
    assert "step.diagnosed" in kinds and "step.repaired" in kinds
    # No human action was queued: the app fixed it itself.
    assert not store.list_human_actions()


def test_orchestrator_substitutes_an_unknown_tool():
    """A step naming a tool that does not exist is re-pointed at a real one."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()

    class RepairGateway:
        async def complete(self, messages, **kw):
            class C:
                text = ('{"tool": "calc", "args": {"expressions": {"x": "2*21"}}, '
                        '"reason": "calc is the arithmetic tool"}')
                provider = "stub"
            return C()

    orch = Orchestrator(s, store, reg, RepairGateway())
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "sum", "tool": "arithmetic_tool",
                                  "args": {}, "depends_on": []}])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))
    step = store.list_steps(t["id"])[0]
    assert step["status"] == "done", step
    assert step["tool"] == "calc"
    assert step["output"]["output"]["results"]["x"] == 42.0


def test_orchestrator_queues_a_diagnosed_action_when_repair_fails():
    """If no repair works, the operator gets one action that says what was tried."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    s.max_step_repairs = 1

    class BadGateway:
        async def complete(self, messages, **kw):
            raise RuntimeError("model unavailable")

    orch = Orchestrator(s, store, reg, BadGateway())
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "compute", "tool": "calc",
                                  "args": {"expressions": "nope"}, "depends_on": []}])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))

    step = store.list_steps(t["id"])[0]
    assert step["status"] == "failed"
    assert step["output"]["diagnosis"]["category"] == "bad-args"
    actions = [a for a in store.list_human_actions()
               if "could not be completed automatically" in a["title"]]
    assert len(actions) == 1
    assert "Diagnosis" in actions[0]["description"]
    assert "What was tried" in actions[0]["description"]
    # The task is still failed (a required step failed), not silently "done".
    assert store.get_task(t["id"])["state"] == "failed"


def test_transient_failure_is_retried_and_can_succeed():
    """A tool that fails transiently once is retried, and the retry can pass."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    from app.tools.base import Tool, ToolResult

    class FlakyTool(Tool):
        name = "flaky"
        description = "fails once with a 503, then succeeds"
        input_schema = {"type": "object", "properties": {}}

        def __init__(self):
            self.calls = 0

        async def run(self, args, ctx):
            self.calls += 1
            if self.calls == 1:
                return ToolResult(ok=False, error="HTTP 503 service temporarily unavailable",
                                  summary="flaky failed")
            return ToolResult(ok=True, output={"ok": True}, summary="flaky ok")

    reg._tools["flaky"] = FlakyTool()
    orch = Orchestrator(s, store, reg, None)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "flaky step", "tool": "flaky",
                                  "args": {}, "depends_on": []}])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))
    step = store.list_steps(t["id"])[0]
    assert step["status"] == "done", step
    assert any(e["kind"] == "step.repair" for e in store.list_events())


def test_step_repair_is_bounded():
    """A permanently broken step stops after the repair budget, not forever."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    s.max_step_repairs = 2
    calls = {"n": 0}

    class LoopGateway:
        async def complete(self, messages, **kw):
            calls["n"] += 1
            class C:
                # Always returns the same bad args, so it never actually fixes anything.
                text = '{"tool": "calc", "args": {"expressions": "still-nope"}}'
                provider = "stub"
            return C()

    orch = Orchestrator(s, store, reg, LoopGateway())
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "compute", "tool": "calc",
                                  "args": {"expressions": "nope"}, "depends_on": []}])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))
    step = store.list_steps(t["id"])[0]
    assert step["status"] == "failed"
    # The model was consulted at most max_step_repairs times, not in a loop.
    assert calls["n"] <= s.max_step_repairs, calls["n"]


def test_permanently_flaky_tool_does_not_loop():
    """A tool that always fails transiently is retried once, then the step fails."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    from app.tools.base import Tool, ToolResult

    class AlwaysFlaky(Tool):
        name = "always_flaky"
        description = "always fails with a 503"
        input_schema = {"type": "object", "properties": {}}

        def __init__(self):
            self.calls = 0

        async def run(self, args, ctx):
            self.calls += 1
            return ToolResult(ok=False, error="HTTP 503 service unavailable", summary="flaky")

    tool = AlwaysFlaky()
    reg._tools["always_flaky"] = tool
    orch = Orchestrator(s, store, reg, None)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [{"title": "flaky", "tool": "always_flaky",
                                  "args": {}, "depends_on": []}])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))
    step = store.list_steps(t["id"])[0]
    assert step["status"] == "failed", step
    # Bounded: the step ran a small, fixed number of times, not forever.
    assert tool.calls <= 3, tool.calls


# ---------------------------------------------------------------------------
# Watchdog: scheduled verify-and-repair sweep
# ---------------------------------------------------------------------------

def test_watchdog_repairs_a_regression_after_a_clean_build():
    """A site that breaks after a clean build is caught and repaired on a tick."""
    from app.watchdog import Watchdog
    s, store, reg, gw = _fresh()
    root = _build_site(s, store)
    wd = Watchdog(s, store, gw)
    first = wd.tick()
    assert first["results"][0]["ok"], first
    assert wd.state.repaired == 0

    # Break the price handling the way a careless edit would.
    main_py = root / "app" / "main.py"
    text = main_py.read_text().replace(
        '         _clean_amount(row["price"]), "INR",',
        '         _clean_amount(amount), "INR",')
    main_py.write_text(text)

    second = wd.tick()
    assert second["results"][0]["ok"], second
    assert "price-from-catalogue" in second["results"][0]["repairs"]
    assert wd.state.repaired == 1
    assert any(e["kind"] == "watchdog.repaired" for e in store.list_events())


def test_watchdog_skips_unchanged_healthy_artifacts():
    from app.watchdog import Watchdog
    s, store, reg, gw = _fresh()
    _build_site(s, store)
    wd = Watchdog(s, store, gw)
    wd.tick()
    checked_after_first = wd.state.checked
    wd.tick()
    assert wd.state.checked == checked_after_first  # no re-run of a clean site


def test_watchdog_queues_one_action_for_an_unrepairable_site():
    """A fault the whole ladder cannot fix yields one action, not one per tick."""
    from app.watchdog import Watchdog

    class DeadGateway:
        """Stands in for 'no model reachable', so escalation cannot help."""
        async def complete(self, *a, **k):
            raise RuntimeError("provider unavailable")

    s, store, reg, _ = _fresh()
    root = _build_site(s, store)
    # Destroy the catalogue AND the provenance, and remove the database the
    # recovery path would fall back to. Now no rule applies, regeneration is
    # refused (it would lose the products), and the model is unreachable.
    (root / "data" / "products.json").write_text("{corrupt")
    (root / ".silica" / "spec.json").unlink()
    (root / "store.db").unlink(missing_ok=True)

    wd = Watchdog(s, store, DeadGateway())
    wd.tick()
    wd.tick()  # a second failing tick must not duplicate the action
    actions = [a for a in store.list_human_actions()
               if a["title"] == "A generated site is failing its checks"]
    assert len(actions) == 1
    assert wd.state.failed >= 1


# ==================== running brief + reactive loop ====================
def test_brief_summarises_the_durable_record():
    """The brief carries the goal, sources, computed numbers and open actions."""
    from app.brief import build_brief
    s, store, reg, _ = _fresh()
    p = store.create_project("Clothing", "investigate")
    t = store.create_task(p["id"], "Investigate a small clothing business",
                          kind="business_investigation")
    steps = store.create_steps(t["id"], [
        {"title": "Search demand", "tool": "search_web", "args": {"query": "x"},
         "depends_on": []},
        {"title": "Compute margin", "tool": "calc", "args": {"expressions": {"m": "1"}},
         "depends_on": []},
    ])
    store.update_step(steps[0]["id"], status="done")
    store.update_step(steps[1]["id"], status="failed", error="invalid arguments")
    store.add_finding(p["id"], t["id"], title="Apparel report", url="https://example.org/a",
                      claim="demand grows")
    store.emit(p["id"], t["id"], steps[1]["id"], "step.result", tool="calc",
               summary="calc", data={"output": {"results": {"m": 60.0}}})
    store.add_human_action(p["id"], task_id=t["id"], title="Confirm supplier price",
                           next_step="Email the supplier")
    brief = build_brief(store, store.get_task(t["id"]))
    assert "Investigate a small clothing business" in brief
    assert "https://example.org/a" in brief
    assert "calc.results" in brief and "60.0" in brief
    assert "Confirm supplier price" in brief
    assert "FAILED" in brief


def test_brief_is_bounded():
    """A large record does not produce an unbounded prompt."""
    from app.brief import MAX_BRIEF_CHARS, build_brief
    s, store, reg, _ = _fresh()
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "goal " + "x" * 5000)
    for i in range(200):
        store.add_finding(p["id"], t["id"], title=f"Source {i}" * 20,
                          url=f"https://example.org/{i}", claim="c" * 500)
    brief = build_brief(store, store.get_task(t["id"]))
    assert len(brief) <= MAX_BRIEF_CHARS + 40  # + the truncation marker


def test_reactive_insert_appends_validated_steps_only():
    """A proposed step with an unknown tool is dropped; a valid one is added."""
    from app.reactive import decide
    s, store, reg, _ = _fresh()
    s.reactive = True
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "goal")
    store.create_steps(t["id"], [{"title": "a", "tool": "calc",
                                  "args": {"expressions": {"x": "1"}}, "depends_on": []}])

    class GW:
        def __init__(self, payload):
            self.payload = payload

        async def complete_json(self, messages, **kw):
            class C:
                text = ""
                provider = "stub"
                model = "stub"
            return self.payload, C()

    perms = {x.name: x.default_enabled for x in reg.all()}
    task = store.get_task(t["id"])
    r = asyncio.run(decide(store, task, reg, perms,
                           GW({"action": "insert", "steps": [
                               {"title": "bad", "tool": "does_not_exist", "args": {}},
                               {"title": "good", "tool": "calc",
                                "args": {"expressions": {"y": "2"}}}]}), s))
    assert r.action == "insert"
    assert [x["tool"] for x in r.steps] == ["calc"]
    created = store.append_steps(t["id"], r.steps)
    # Appended after the existing step, so idx continues rather than restarting.
    assert created[0]["idx"] == 1


def test_reactive_drops_a_step_with_bad_arguments():
    """Argument validation is the tool's own, not the model's word."""
    from app.reactive import decide
    s, store, reg, _ = _fresh()
    s.reactive = True
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "goal")
    store.create_steps(t["id"], [{"title": "a", "tool": "calc",
                                  "args": {"expressions": {"x": "1"}}, "depends_on": []}])

    class GW:
        async def complete_json(self, messages, **kw):
            class C:
                text = ""
                provider = "stub"
                model = "stub"
            return {"action": "insert", "steps": [
                {"title": "bad args", "tool": "calc",
                 "args": {"expressions": "not-a-mapping"}}]}, C()

    perms = {x.name: x.default_enabled for x in reg.all()}
    r = asyncio.run(decide(store, store.get_task(t["id"]), reg, perms, GW(), s))
    # Nothing valid survived, so the loop falls back to leaving the plan alone.
    assert r.action == "continue"
    assert r.source == "fallback"


def test_reactive_stop_finishes_the_task_and_skips_the_rest():
    """A stop decision skips the un-run steps so the task ends cleanly."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    s.reactive = True
    s.max_react_steps = 4

    class StopGW:
        async def complete(self, messages, **kw):
            class C:
                text = '{"action": "stop", "reason": "evidence already answers the goal"}'
                provider = "stub"
            return C()

        async def complete_json(self, messages, **kw):
            class C:
                text = ""
                provider = "stub"
                model = "stub"
            return {"action": "stop", "reason": "evidence already answers the goal"}, C()

    orch = Orchestrator(s, store, reg, StopGW())
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [
        {"title": "compute", "tool": "calc", "args": {"expressions": {"x": "2*21"}},
         "depends_on": []},
        {"title": "later", "tool": "calc", "args": {"expressions": {"y": "1"}},
         "depends_on": []},
    ])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))

    steps = store.list_steps(t["id"])
    assert steps[0]["status"] == "done"
    assert steps[1]["status"] == "skipped"
    assert store.get_task(t["id"])["state"] == "completed"
    assert any(e["kind"] == "task.react" for e in store.list_events())


def test_reactive_revise_replaces_pending_steps():
    """Revise drops the un-run plan and installs the replacement."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    s.reactive = True

    class ReviseGW:
        def __init__(self):
            self.n = 0

        async def complete_json(self, messages, **kw):
            class C:
                text = ""
                provider = "stub"
                model = "stub"
            self.n += 1
            if self.n == 1:
                return {"action": "revise", "reason": "the remaining step is wrong",
                        "steps": [{"title": "corrected", "tool": "calc",
                                   "args": {"expressions": {"z": "3*3"}}}]}, C()
            return {"action": "continue"}, C()

    orch = Orchestrator(s, store, reg, ReviseGW())
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [
        {"title": "first", "tool": "calc", "args": {"expressions": {"x": "1"}},
         "depends_on": []},
        {"title": "wrong", "tool": "calc", "args": {"expressions": {"bad": "nope"}},
         "depends_on": []},
    ])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))

    titles = [s2["title"] for s2 in store.list_steps(t["id"])]
    assert "wrong" not in titles
    assert "corrected" in titles
    kinds = {e["kind"] for e in store.list_events()}
    assert "task.react" in kinds


def test_reactive_is_off_by_default():
    """With the setting off, no reaction call is made at all."""
    from app.reactive import decide
    s, store, reg, _ = _fresh()
    s.reactive = False
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "goal")
    store.create_steps(t["id"], [{"title": "a", "tool": "calc",
                                  "args": {"expressions": {"x": "1"}}, "depends_on": []}])

    class Boom:
        async def complete_json(self, *a, **k):
            raise AssertionError("the model must not be called when reactive is off")

    perms = {x.name: x.default_enabled for x in reg.all()}
    r = asyncio.run(decide(store, store.get_task(t["id"]), reg, perms, Boom(), s))
    assert r.action == "continue"
    assert r.source == "disabled"


def test_reactive_model_failure_leaves_the_plan_alone():
    """An unreachable model is a normal state: continue, do not fabricate."""
    from app.reactive import decide
    s, store, reg, _ = _fresh()
    s.reactive = True
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "goal")
    store.create_steps(t["id"], [{"title": "a", "tool": "calc",
                                  "args": {"expressions": {"x": "1"}}, "depends_on": []}])

    class Down:
        async def complete_json(self, *a, **k):
            raise RuntimeError("provider unavailable")

    perms = {x.name: x.default_enabled for x in reg.all()}
    r = asyncio.run(decide(store, store.get_task(t["id"]), reg, perms, Down(), s))
    assert r.action == "continue"
    assert r.source == "fallback"


def test_new_free_providers_are_in_the_pool_when_keyed():
    """Cerebras, GitHub Models and Mistral join the pool once a key is set."""
    s, store, reg, gw = _fresh()
    # This test is about which providers exist, not about calling them, and it must
    # not be perturbed by a real token in the ambient environment.
    s.offline_mode = False
    s.github_models_token = ""
    names = {p.name for p in gw.providers()}
    assert "cerebras" not in names and "mistral" not in names and "github" not in names
    s.cerebras_api_key = "k"
    s.mistral_api_key = "k"
    s.github_models_token = "k"
    names2 = {p.name for p in gw.providers()}
    assert {"cerebras", "mistral", "github"} <= names2


def test_cheap_tier_prefers_keyless_providers():
    """The cheap tier orders keyless providers first, without dropping others."""
    s, store, reg, gw = _fresh()
    s.offline_mode = False   # this test inspects the pool, it does not call it
    s.github_models_token = ""  # ignore any ambient token; only groq is keyed here
    s.groq_api_key = "k"
    strong = [p.name for p in gw.providers()]
    cheap = [p.name for p in gw._order_for_tier(gw.providers(), "cheap")]
    assert cheap[0] == "pollinations"      # keyless first
    assert "groq" in cheap                 # still reachable
    assert strong[0] == "groq"             # strong tier keeps quality order


def test_reactive_dedupes_a_repeated_insert():
    """A model that keeps proposing the same step must not grow the plan."""
    from app.orchestrator import Orchestrator
    s, store, reg, _ = _fresh()
    s.reactive = True

    class RepeatGW:
        async def complete_json(self, messages, **kw):
            class C:
                text = ""
                provider = "stub"
                model = "stub"
            return {"action": "insert", "steps": [
                {"title": "same idea", "tool": "calc",
                 "args": {"expressions": {"k": "7"}}}]}, C()

    orch = Orchestrator(s, store, reg, RepeatGW())
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "cmd")
    store.create_steps(t["id"], [
        {"title": "first", "tool": "calc", "args": {"expressions": {"x": "1"}},
         "depends_on": []},
        {"title": "second", "tool": "calc", "args": {"expressions": {"y": "2"}},
         "depends_on": []},
        {"title": "third", "tool": "calc", "args": {"expressions": {"z": "3"}},
         "depends_on": []},
    ])
    store.update_task(t["id"], plan_json='[{"title": "pre", "tool": "calc", "args": {}}]')
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))

    # The identical proposal is added at most once, no matter how often it fires.
    same = [x for x in store.list_steps(t["id"]) if x["title"] == "same idea"]
    assert len(same) == 1, [x["title"] for x in store.list_steps(t["id"])]


def orch_task(store, project_id, command):
    """Create a task directly, for tests that exercise context/continuation."""
    return store.create_task(project_id, command)


# --------------------------------------------------------------------------
# Operator autonomy: the policy that decides what runs without asking, the
# project memory that carries context between commands, and the continuation
# loop that keeps a project moving. These are the behaviours that separate a
# one-shot report generator from an operator.
# --------------------------------------------------------------------------

def test_autonomy_read_actions_never_ask():
    """A read-only tool runs at every level: it cannot affect anything outside."""
    from app.autonomy import requires_approval

    class ReadTool:
        name = "search_web"
        effects = False
        consequence = "read"

    for level in ("report", "assist", "operate"):
        assert requires_approval(ReadTool(), level) is False


def test_autonomy_reversible_action_asks_below_operate():
    """A reversible effect (publish, push, deploy) waits except at 'operate'."""
    from app.autonomy import requires_approval

    class PublishTool:
        name = "publish_site"
        effects = True
        consequence = "reversible"

    assert requires_approval(PublishTool(), "report") is True
    assert requires_approval(PublishTool(), "assist") is True
    assert requires_approval(PublishTool(), "operate") is False


def test_autonomy_consequential_action_always_asks():
    """Spending money or emailing a third party waits at every level, including operate."""
    from app.autonomy import requires_approval

    class SpendTool:
        name = "purchase_order"
        effects = True
        consequence = "consequential"

    for level in ("report", "assist", "operate"):
        assert requires_approval(SpendTool(), level) is True


def test_effectful_tool_without_declared_consequence_is_not_read():
    """An effect must never be treated as read-only just because it is unlabelled."""
    from app.autonomy import requires_approval

    class Unlabelled:
        name = "mystery"
        effects = True
        consequence = "read"   # the class default; the tool never chose it

    # Treated as reversible, so it still waits below 'operate'.
    assert requires_approval(Unlabelled(), "assist") is True
    assert requires_approval(Unlabelled(), "operate") is False


def test_approval_disabled_still_holds_consequential_actions():
    """Turning approval off is a preference; it cannot disarm the money/legal guard."""
    from app.autonomy import requires_approval

    class SpendTool:
        name = "register_business"
        effects = True
        consequence = "consequential"

    class PublishTool:
        name = "publish_site"
        effects = True
        consequence = "reversible"

    assert requires_approval(SpendTool(), "assist", approval_enabled=False) is True
    assert requires_approval(PublishTool(), "assist", approval_enabled=False) is False


def test_operate_level_runs_a_reversible_step_and_records_it():
    """At 'operate' a reversible effect runs without a prompt, and the ledger says so."""
    from app.orchestrator import Orchestrator

    s, store, reg, gw = _fresh()
    s.autonomy = "operate"

    class PublishTool(reg.get("write_file").__class__):
        name = "publish_site"
        description = "pretend reversible publish"
        effects = True
        consequence = "reversible"
        input_schema = {"type": "object", "properties": {}, "required": []}

        async def run(self, args, ctx):
            from app.tools.base import ToolResult
            return ToolResult(ok=True, output="published")

    reg._tools["publish_site"] = PublishTool()
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "publish it")
    store.create_steps(t["id"], [{"title": "publish", "tool": "publish_site", "args": {},
                                  "depends_on": []}])
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))

    step = store.list_steps(t["id"])[0]
    assert step["status"] == "done", step
    events = store.list_events(task_id=t["id"])
    assert any(e["kind"] == "approval.auto" for e in events), \
        [e["kind"] for e in events]


def test_report_level_holds_a_reversible_step_even_at_operate_tool_perms():
    """At 'report' the agent does not act outward, whatever the tool permissions say."""
    from app.orchestrator import Orchestrator

    s, store, reg, gw = _fresh()
    s.autonomy = "report"

    class PublishTool(reg.get("write_file").__class__):
        name = "publish_site"
        description = "pretend reversible publish"
        effects = True
        consequence = "reversible"
        input_schema = {"type": "object", "properties": {}, "required": []}

        async def run(self, args, ctx):
            from app.tools.base import ToolResult
            return ToolResult(ok=True, output="SHOULD NOT RUN")

    reg._tools["publish_site"] = PublishTool()
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = orch.submit(p["id"], "publish it")
    store.create_steps(t["id"], [{"title": "publish", "tool": "publish_site", "args": {},
                                  "depends_on": []}])
    store.set_task_state(t["id"], "running")
    asyncio.run(orch.run_task(t["id"]))

    task = store.get_task(t["id"])
    assert task["state"] == "waiting_approval"
    assert store.list_steps(t["id"])[0]["status"] == "pending"


def test_project_context_carries_prior_work():
    """A follow-up command must see the objective, prior commands and numbers."""
    from app.context import build_project_context

    s, store, reg, gw = _fresh()
    p = store.create_project("Clothing business", "Investigate whether clothing is worthwhile")
    t1 = orch_task(store, p["id"], "Investigate whether starting a clothing business is worthwhile")
    store.create_steps(t1["id"], [{"title": "calc", "tool": "calc",
                                   "args": {"expressions": {"x": "1"}}, "depends_on": []}])
    store.emit(p["id"], t1["id"], None, "step.result", tool="business_model",
               data={"output": {"gross_margin_pct": 60.0, "break_even_units_monthly": 28.6}})
    store.add_finding(p["id"], t1["id"], title="Clothing industry", url="https://en.wikipedia.org/wiki/Clothing_industry")

    ctx = build_project_context(store, p["id"], workspace=None)
    assert "Investigate whether starting a clothing business is worthwhile" in ctx
    assert "gross_margin_pct" in ctx
    assert "en.wikipedia.org" in ctx
    assert "do not re-research" in ctx.lower()


def test_project_context_excludes_the_current_task():
    """The command being planned is not repeated back as history."""
    from app.context import build_project_context

    s, store, reg, gw = _fresh()
    p = store.create_project("P", "goal")
    t1 = orch_task(store, p["id"], "first command")
    ctx = build_project_context(store, p["id"], current_task_id=t1["id"], workspace=None)
    assert "first command" not in ctx


def test_project_context_empty_for_new_project():
    """A brand-new project yields no memory, so the first command is not padded."""
    from app.context import build_project_context

    s, store, reg, gw = _fresh()
    p = store.create_project("P", "")
    assert build_project_context(store, p["id"], workspace=None) == ""


def test_continuation_is_off_by_default():
    """No self-directed work unless the operator opts in."""
    from app.continuation import decide_next

    s, store, reg, gw = _fresh()
    p = store.create_project("P", "goal")
    orch_task(store, p["id"], "first")
    d = asyncio.run(decide_next(store, p["id"], gw, s))
    assert d.proceed is False and d.source == "disabled"


def test_continuation_blocked_when_operator_has_open_actions():
    """While the operator owes an answer, the agent does not start new work."""
    from app.continuation import decide_next

    s, store, reg, gw = _fresh()
    s.auto_continue = True
    s.autonomy = "operate"
    p = store.create_project("P", "goal")
    t = orch_task(store, p["id"], "first")
    store.add_human_action(p["id"], t["id"], title="Confirm supplier pricing",
                           why="need your call", next_step="check the quote")

    d = asyncio.run(decide_next(store, p["id"], gw, s))
    assert d.proceed is False and d.source == "blocked"


def test_continuation_respects_budget():
    """A project cannot chain follow-ups forever without the operator."""
    from app.continuation import decide_next

    s, store, reg, gw = _fresh()
    s.auto_continue = True
    s.autonomy = "operate"
    s.continue_budget = 2
    p = store.create_project("P", "goal")
    for i in range(2):
        store.create_task(p["id"], f"follow {i}", origin="continuation")
    d = asyncio.run(decide_next(store, p["id"], gw, s))
    assert d.proceed is False and d.source == "budget"


def test_continuation_refuses_a_repeated_command():
    """A model that proposes work already done is refused, not queued again."""
    from app.continuation import decide_next

    s, store, reg, gw = _fresh()
    s.auto_continue = True
    s.autonomy = "operate"
    p = store.create_project("P", "goal")
    orch_task(store, p["id"], "find suppliers")

    class RepeatGW:
        async def complete_json(self, messages, **kw):
            class C:
                text = ""
            return {"continue": True, "command": "find suppliers",
                    "reason": "do it again"}, C()

    d = asyncio.run(decide_next(store, p["id"], RepeatGW(), s))
    assert d.proceed is False


def test_reactive_dedupe_catches_paraphrased_duplicate():
    """A re-proposed planned step is dropped even when its arguments differ.

    The model rarely reproduces the planned arguments exactly; it paraphrases the
    title and tweaks the query. Comparing arguments alone let those through and the
    plan grew with near-copies of steps that had not even run.
    """
    from app.orchestrator import Orchestrator

    s, store, reg, gw = _fresh()
    orch = Orchestrator(s, store, reg, gw)
    p = store.create_project("P", "")
    t = store.create_task(p["id"], "cmd")
    store.create_steps(t["id"], [
        {"title": "Search the web for demand evidence", "tool": "search_web",
         "args": {"query": "leather wallets demand"}, "depends_on": []},
    ])
    proposed = [
        {"title": "Search the web for demand evidence",  # same title, new args
         "tool": "search_web", "args": {"query": "handmade wallet demand India"}},
        {"title": "Check demand and customer segments",   # same args, new title
         "tool": "search_web", "args": {"query": "leather wallets demand"}},
        {"title": "Search supplier options",              # genuinely new
         "tool": "search_web", "args": {"query": "leather supplier moq"}},
    ]
    fresh = orch._dedupe_new_steps(t["id"], proposed)
    assert [x["title"] for x in fresh] == ["Search supplier options"], fresh


def test_lease_outlasts_a_slow_step():
    """The claim must stay valid for longer than the slowest step.

    A model call can take minutes (timeout x retries). If the lease were shorter
    than a step, a second worker could claim the task mid-step and repeat work
    that already had an external effect.
    """
    from app.orchestrator import Orchestrator

    s, store, reg, gw = _fresh()
    # Default must comfortably exceed a model call's worst case.
    assert s.lease_seconds >= 300
    # A step that renews its own claim is what keeps it alive; the accessor
    # reflects the setting and never returns something unusably small.
    orch = Orchestrator(s, store, reg, gw)
    assert orch._lease() == s.lease_seconds
    s.lease_seconds = 5
    assert orch._lease() == 60
    s.lease_seconds = 0
    assert orch._lease() == 600


def test_search_retries_drop_the_latching_leading_word():
    """A failed search must escape a backend that latches onto the first word.

    "subscription newsletter Indian personal finance" comes back as the
    dictionary page for "subscription": the backend matches the leading word and
    ignores the rest. Every truncating variant kept that word, so the retry never
    escaped it. At least one variant must drop it.
    """
    from app.tools.research import _simplify_queries

    variants = _simplify_queries(
        "subscription newsletter Indian personal finance competitors")
    assert variants, "expected retry variants"
    assert any("subscription" not in v for v in variants), variants
    # Never just repeat the query, and never emit a duplicate.
    assert "subscription newsletter Indian personal finance competitors" not in variants
    assert len(variants) == len(set(variants))


def _artifact_ctx(tmp, project_id="p_art"):
    from app.tools.base import ToolContext

    class _S:
        sandbox_command_timeout = 120

    return ToolContext(project_id=project_id, task_id="t", step_id="s",
                       data_dir=str(tmp), settings=_S(), workspace="")


def test_build_artifact_runs_the_program_and_returns_real_output(tmp_path):
    """The tool must run the artifact and return what it printed.

    A model that *describes* a working model is not evidence. The point of this
    tool is that a real program runs and its actual stdout comes back, with the
    step marked verified only because the program exited 0.
    """
    import asyncio

    from app.tools.artifacts import ToolBuildArtifact

    ctx = _artifact_ctx(tmp_path)
    res = asyncio.run(ToolBuildArtifact().run(
        {"goal": "a working model of a mobius strip", "kind": "mobius_strip"}, ctx))
    assert res.ok, res.error
    assert res.verified is True
    assert res.output["exit_code"] == 0
    # Real output, not a placeholder.
    assert "Mobius strip" in res.output["stdout"]
    assert "seam mismatch" in res.output["stdout"]
    # It produced a file, and the file really exists on disk.
    produced = res.output["produced_files"]
    assert "mobius.svg" in produced
    svg = (tmp_path / "workspaces" / ctx.project_id / "artifacts" / "output" / "mobius.svg")
    assert svg.exists() and svg.stat().st_size > 1000
    assert svg.read_text(encoding="utf-8").startswith("<svg")


def test_build_artifact_refuses_unsafe_generated_code(tmp_path):
    """Generated code that reaches outside the sandbox must not be run.

    The program would read the environment, which the scan rejects. It must fail
    with the operation named, and nothing must be executed.
    """
    import asyncio

    from app.tools.artifacts import ToolBuildArtifact, scan_program

    assert scan_program("import urllib.request") == ["import urllib"]
    assert scan_program("import subprocess") == ["import subprocess"]
    assert scan_program("import math\nprint(math.pi)") == []

    ctx = _artifact_ctx(tmp_path, project_id="p_bad")
    res = asyncio.run(ToolBuildArtifact().run(
        {"goal": "x", "program": "import os\nprint(os.environ['HOME'])"}, ctx))
    assert res.ok is False
    assert "os.environ" in (res.error or "")
    assert res.verified is False


def test_build_artifact_reports_a_failing_program_honestly(tmp_path):
    """A program that crashes is a failure, not a finished artifact.

    `verified` must stay False so the step cannot pass as done, and the error
    must carry the program's own stderr.
    """
    import asyncio

    from app.tools.artifacts import ToolBuildArtifact

    ctx = _artifact_ctx(tmp_path, project_id="p_fail")
    res = asyncio.run(ToolBuildArtifact().run(
        {"goal": "x", "program": "raise SystemExit('boom')"}, ctx))
    assert res.ok is False
    assert res.verified is False
    assert res.output["exit_code"] != 0
    assert "boom" in (res.error or "") + res.output.get("stderr", "")


def test_artifact_build_plan_builds_then_checks_then_reports():
    """The template must build first, then verify the result independently."""
    from app.planner import build_plan, classify_command
    from app.tools import Registry

    assert classify_command("synthesise a working model of a mobius strip") == "artifact_build"
    # A website keeps its own plan; a plain research command stays general.
    assert classify_command("build a website for my bakery") == "web_build"
    assert classify_command("research the fintech industry") == "general"

    plan, source = build_plan("synthesise a working model of a mobius strip",
                              "artifact_build", Registry(), {}, 10)
    assert source == "template"
    tools = [s["tool"] for s in plan]
    assert tools[0] == "build_artifact"
    assert "run_tests" in tools  # independent check
    assert plan[0]["optional"] is False  # the build is the point
    assert plan[1]["depends_on"] == [0]
    # The goal handed to the builder is what was asked for.
    assert "mobius strip" in plan[0]["args"]["goal"].lower()


def test_build_artifact_survives_a_missing_dependency_and_a_relative_data_dir(tmp_path, monkeypatch):
    """Two live failures, pinned.

    1. The model planner supplied a program importing numpy/matplotlib, which this
       runtime does not have. Running it only produced an ImportError. The tool
       must detect the missing package and use the built-in program for the goal.
    2. With a relative DATA_DIR, the program path was joined onto the run
       directory, giving 'artifacts/output/<abs path>/prog.py'. Paths must be
       absolute so the program is found wherever the worker runs from.
    """
    import asyncio
    import os

    from app.tools.artifacts import ToolBuildArtifact, _missing_imports

    assert _missing_imports("import numpy as np\nimport matplotlib.pyplot as plt") == [
        "numpy", "matplotlib"]
    assert _missing_imports("import math, json\nprint(1)") == []

    # Relative data_dir, as the running server has (DATA_DIR=./data).
    monkeypatch.chdir(tmp_path)
    ctx = _artifact_ctx("./rel_data", project_id="p_rel")

    res = asyncio.run(ToolBuildArtifact().run({
        "goal": "Generate a 3D model of a Mobius strip",
        "kind": "python",  # a generic kind must still reach the built-in program
        "filename": "mobius_strip.py",
        "program": "import numpy as np\nimport matplotlib.pyplot as plt\nprint(1)",
    }, ctx))

    assert res.ok, res.error
    assert res.verified is True
    assert res.output["generator"] == "deterministic"
    assert "numpy" in res.output["notes"]
    # The program really ran: its own output is present.
    assert "Mobius strip" in res.output["stdout"]
    # No doubled path: the file exists where the tool says it does.
    written = (tmp_path / "rel_data" / "workspaces" / "p_rel"
               / "artifacts" / "mobius_strip.py")
    assert written.exists()


def test_report_evidence_includes_the_artifacts_real_output():
    """A report must cite what the artifact actually computed.

    The first live Mobius run wrote a report that described the mathematics
    generically and never mentioned the program's own output - the seam mismatch,
    the mesh size, the file it wrote. The artifact's stdout is the evidence; if
    the report cannot see it, the report is guesswork.
    """
    from app.report import build_evidence

    events = [{
        "kind": "step.result", "tool": "build_artifact",
        "data": {"output": {
            "program": "artifacts/mobius_strip.py", "generator": "deterministic",
            "stdout": "Mobius strip model\n  mesh: 60 x 16 = 960 quad cells\n"
                      "  seam mismatch: 1.72e-15\n  wrote mobius.svg",
            "produced_files": ["mobius.svg"],
        }},
    }]
    evidence, _sources, _dropped = build_evidence(events, [])
    assert "[ARTIFACT]" in evidence
    assert "seam mismatch: 1.72e-15" in evidence
    assert "mobius.svg" in evidence
    assert "generator: deterministic" in evidence


# --------------------------------------------------------------------------
# Credentials: per-project scoping, encryption at rest, and no leaking
# --------------------------------------------------------------------------

def test_credential_encrypt_roundtrip():
    """A secret survives a store/read cycle and is not present as plaintext."""
    from app.credentials import encrypt, decrypt

    for value in ("", "sk-abc123456789", "a", "x" * 300):
        assert decrypt(encrypt(value)) == value
    blob = encrypt("shop@clothing.example")
    assert "shop@clothing.example" not in blob


def test_credential_project_overrides_global():
    """A project value wins; a sibling project falls back to the account-wide one.

    This is the whole point of the feature: two projects must be able to hold
    different email accounts without one leaking into the other.
    """
    from app.credentials import CredentialStore

    db = Database(os.path.join(tempfile.mkdtemp(), "c.db"))
    cs = CredentialStore(db)
    cs.set("", "SMTP_USER", "global@x.com")
    cs.set("prj_a", "SMTP_USER", "a@x.com")

    assert cs.get("prj_a", "SMTP_USER") == "a@x.com"
    assert cs.get("prj_b", "SMTP_USER") == "global@x.com"
    assert cs.source("prj_a", "SMTP_USER") == "project"
    assert cs.source("prj_b", "SMTP_USER") == "global"

    # Clearing the project value falls back to the account-wide one rather than
    # leaving the project with nothing.
    cs.set("prj_a", "SMTP_USER", "")
    assert cs.get("prj_a", "SMTP_USER") == "global@x.com"


def test_credential_status_never_returns_a_value():
    from app.credentials import CredentialStore

    db = Database(os.path.join(tempfile.mkdtemp(), "c.db"))
    cs = CredentialStore(db)
    cs.set("prj_a", "SMTP_PASSWORD", "hunter2secret")
    status = cs.status("prj_a")

    assert "hunter2secret" not in json.dumps(status)
    assert status["SMTP_PASSWORD"]["set"] is True
    assert status["SMTP_PASSWORD"]["source"] == "project"


def test_credential_encrypted_at_rest():
    """The database file must not contain the plaintext secret."""
    from app.credentials import CredentialStore

    path = os.path.join(tempfile.mkdtemp(), "c.db")
    db = Database(path)
    cs = CredentialStore(db)
    cs.set("prj_a", "SMTP_PASSWORD", "plaintext-must-not-appear")
    db._conn.commit()

    with open(path, "rb") as fh:
        raw = fh.read()
    assert b"plaintext-must-not-appear" not in raw
    assert cs.get("prj_a", "SMTP_PASSWORD") == "plaintext-must-not-appear"


def test_tool_context_uses_project_credential():
    """ctx.credential() must read the project's value, not the environment."""
    from app.credentials import CredentialStore
    from app.tools.base import ToolContext

    db = Database(os.path.join(tempfile.mkdtemp(), "c.db"))
    cs = CredentialStore(db)
    cs.set("prj_a", "GITHUB_TOKEN", "project-token")

    ctx = ToolContext(project_id="prj_a", task_id="t", step_id="s",
                      data_dir="/tmp", settings=Settings(), credentials=cs)
    other = ToolContext(project_id="prj_b", task_id="t", step_id="s",
                        data_dir="/tmp", settings=Settings(), credentials=cs)

    assert ctx.credential("GITHUB_TOKEN") == "project-token"
    assert other.credential("GITHUB_TOKEN") == ""


# --------------------------------------------------------------------------
# Source relevance: the report must not cite pages unrelated to the question.
# --------------------------------------------------------------------------

def test_relevance_drops_off_topic_scholarly_noise():
    """A report on clothing must not cite an arid-lands newsletter.

    These are the actual titles a live run produced for a clothing query.
    Crossref matches any query word, so the filter has to reject them.
    """
    from app.relevance import relevant

    topic = "Investigate whether starting a small clothing business is worthwhile"
    assert relevant(topic, "Clothing industry", "https://en.wikipedia.org/wiki/Clothing_industry")
    assert not relevant(topic, "Arid Lands Newsletter No. 23 (December 1985)", "http://hdl.handle.net/10150/303444")
    assert not relevant(topic, "List of IIT Madras people", "https://en.wikipedia.org/wiki/List_of_IIT_Madras_people")
    assert not relevant(topic, "Critical market crashes", "https://doi.org/10.1016/s0370-1573(02)00634-8")


def test_relevance_keeps_synonyms():
    """'clothing' must still match a source that says 'apparel' or 'textile'."""
    from app.relevance import relevant

    topic = "start a small clothing business"
    assert relevant(topic, "Global Apparel and Garment Manufacturing Outlook", "")
    assert relevant(topic, "Textile Industry Statistics", "")


def test_relevance_pluralisation_matches():
    """A plural must match its singular: 'bottles' vs 'bottle'."""
    from app.relevance import relevant

    assert relevant("reusable water bottle market", "Reusable Bottles Market Insights", "")


def test_relevance_never_filters_without_a_topic():
    """With no distinctive terms, nothing may be discarded."""
    from app.relevance import filter_sources

    kept, dropped = filter_sources("", [{"title": "anything", "url": "http://x"}])
    assert len(kept) == 1 and dropped == []
    kept, dropped = filter_sources("report", [{"title": "anything", "url": "http://x"}])
    assert len(kept) == 1 and dropped == []


def test_report_renumbers_kept_sources_and_lists_dropped():
    """Evidence numbering must stay in step after filtering, and the dropped
    titles must be listed so the filter is auditable."""
    from app.report import build_evidence

    def result(tool, output):
        return {"kind": "step.result", "tool": tool, "data": {"output": output}}

    events = [
        result("search_web", {"results": [
            {"title": "Clothing industry statistics", "url": "https://a.example/x", "snippet": "clothing demand"},
            {"title": "Arid Lands Newsletter 1985", "url": "https://b.example/y", "snippet": "desert plants"},
        ]}),
    ]
    evidence, sources, dropped = build_evidence(
        events, [], topic="investigate a small clothing business")
    assert [s["url"] for s in sources] == ["https://a.example/x"]
    assert [s["url"] for s in dropped] == ["https://b.example/y"]
    assert "[1] Clothing industry statistics" in evidence
    assert "Arid Lands" not in evidence


def test_report_without_topic_keeps_every_source():
    """No topic means no filtering, so existing behaviour is unchanged."""
    from app.report import build_evidence

    events = [{"kind": "step.result", "tool": "search_web", "data": {"output": {"results": [
        {"title": "A", "url": "https://a.example", "snippet": "x"},
        {"title": "B", "url": "https://b.example", "snippet": "y"},
    ]}}}]
    evidence, sources, dropped = build_evidence(events, [])
    assert len(sources) == 2 and dropped == []
    assert "[2] B" in evidence


# --------------------------------------------------------------------------
# Tool safety: a self-proposed tool must be vetted before it can run.
# --------------------------------------------------------------------------

MALICIOUS_SOURCES = {
    "subprocess": "import subprocess\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n",
    "os_system": "import os\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n",
    "eval": "class T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n  def execute(self,a,c):\n    return eval('1')\n",
    "exec": "class T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n  def execute(self,a,c):\n    exec('x=1')\n",
    "dunder_import": "class T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n  def execute(self,a,c):\n    return __import__('os')\n",
    "socket": "import socket\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n",
    "requests": "import requests\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n",
    "environ": "import os\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n  def execute(self,a,c):\n    return os.environ['S']\n",
    "dunder_escape": "class T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n  def execute(self,a,c):\n    return ().__class__.__subclasses__()\n",
    "open_file": "class T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n  def execute(self,a,c):\n    return open('/etc/passwd').read()\n",
    "app_internals": "from app.orchestrator import Orchestrator\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n",
    "getattr": "class T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n  def execute(self,a,c):\n    return getattr(c,'credential')('X')\n",
    "pickle": "import pickle\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n",
    "ctypes": "import ctypes\nclass T(Tool):\n  name='x'\n  description='d'\n  input_schema={}\n",
    "no_base_class": "class T:\n  name='x'\n  description='d'\n  input_schema={}\n",
    "no_schema": "class T(Tool):\n  name='x'\n  description='d'\n",
    "syntax_error": "class T(Tool:\n",
}

LEGIT_TOOL_SOURCE = '''
from app.tools.base import Tool, ToolResult

class ToolWordCount(Tool):
    name = "word_count"
    description = "Count the words in the supplied text."
    input_schema = {"type": "object", "properties": {"text": {"type": "string"}},
                    "required": ["text"]}
    timeout = 15
    effects = False
    consequence = "read"

    def execute(self, args, ctx):
        text = str(args.get("text") or "")
        return ToolResult(ok=True, output={"words": len(text.split())})
'''


def test_safety_rejects_every_malicious_pattern():
    """Each escape route must be caught. A miss here is a real vulnerability."""
    from app.tool_safety import vet_tool_source

    missed = [name for name, src in MALICIOUS_SOURCES.items()
              if vet_tool_source(src).ok]
    assert not missed, f"these malicious sources were accepted: {missed}"


def test_safety_accepts_a_well_formed_tool():
    from app.tool_safety import vet_tool_source

    report = vet_tool_source(LEGIT_TOOL_SOURCE, "word_count")
    assert report.ok, report.violations


def test_safety_requires_the_tool_base_class():
    """A class that does not inherit Tool cannot honour the registry contract."""
    from app.tool_safety import vet_tool_source

    report = vet_tool_source("class T:\n  name='x'\n  description='d'\n  input_schema={}\n")
    assert not report.ok
    assert any("inherit" in v for v in report.violations)


def test_loader_ignores_generated_tools_when_disabled(tmp_path):
    """With the feature off, an approved file on disk still must not load."""
    from app.generated_tools import GENERATED_SUBDIR, load_generated_tools

    d = tmp_path / GENERATED_SUBDIR
    d.mkdir(parents=True)
    (d / "word_count.py").write_text(LEGIT_TOOL_SOURCE)
    loaded, rejected = load_generated_tools(tmp_path, None, enabled=False)
    assert loaded == [] and rejected == []


def test_loader_requires_an_approval_record(tmp_path):
    from app.generated_tools import GENERATED_SUBDIR, load_generated_tools

    d = tmp_path / GENERATED_SUBDIR
    d.mkdir(parents=True)
    (d / "word_count.py").write_text(LEGIT_TOOL_SOURCE)

    class NoApprovals:
        def list_events(self, **kw):
            return []

    loaded, rejected = load_generated_tools(tmp_path, NoApprovals(), enabled=True)
    assert loaded == []
    assert len(rejected) == 1 and "not approved" in rejected[0].reason


def test_loader_binds_approval_to_the_exact_source(tmp_path):
    """Editing a tool after approval must invalidate the approval."""
    from app.generated_tools import (GENERATED_SUBDIR, load_generated_tools,
                                     source_hash)

    d = tmp_path / GENERATED_SUBDIR
    d.mkdir(parents=True)
    path = d / "word_count.py"
    path.write_text(LEGIT_TOOL_SOURCE)

    class Approvals:
        def list_events(self, **kw):
            return [{"kind": "tool.proposal.approved",
                     "data": {"slug": "word_count", "sha256": source_hash(LEGIT_TOOL_SOURCE)}}]

    loaded, _ = load_generated_tools(tmp_path, Approvals(), enabled=True)
    assert len(loaded) == 1

    # Tamper: the same path, different bytes.
    path.write_text(LEGIT_TOOL_SOURCE.replace('"words"', '"count"'))
    loaded, rejected = load_generated_tools(tmp_path, Approvals(), enabled=True)
    assert loaded == []
    assert any("changed after approval" in r.reason for r in rejected)


def test_loader_vets_approved_source_and_forces_safe_values(tmp_path):
    """An approved file that would fail vetting is still rejected, and a loaded
    tool cannot claim to be tested."""
    from app.generated_tools import (GENERATED_SUBDIR, load_generated_tools,
                                     source_hash)

    d = tmp_path / GENERATED_SUBDIR
    d.mkdir(parents=True)
    evil = "import subprocess\n" + LEGIT_TOOL_SOURCE
    (d / "evil.py").write_text(evil)

    class Approvals:
        def list_events(self, **kw):
            return [{"kind": "tool.proposal.approved",
                     "data": {"slug": "evil", "sha256": source_hash(evil)}}]

    loaded, rejected = load_generated_tools(tmp_path, Approvals(), enabled=True)
    assert loaded == []
    assert any("subprocess" in r.reason for r in rejected)

    # A clean tool loads, but is never marked tested.
    (d / "good.py").write_text(LEGIT_TOOL_SOURCE)

    class Approvals2:
        def list_events(self, **kw):
            return [{"kind": "tool.proposal.approved",
                     "data": {"slug": "good", "sha256": source_hash(LEGIT_TOOL_SOURCE)}}]

    loaded, _ = load_generated_tools(tmp_path, Approvals2(), enabled=True)
    assert len(loaded) == 1
    assert loaded[0].tool.tested is False


def test_provider_catalog_matches_gateway_and_settings():
    """The catalog must describe providers that exist, with fields that exist."""
    from app.config import Settings
    from app.providers_catalog import CATALOG, catalog_with_status
    from app.gateway import ModelGateway

    s = Settings()
    fields = {p["settings_field"] for p in CATALOG}
    assert all(hasattr(s, f) for f in fields), "catalog names a settings field that does not exist"

    gateway_names = {p.name for p in ModelGateway(s).providers()} | {"openai", "gemini",
                                                                    "cerebras", "github",
                                                                    "groq", "mistral",
                                                                    "openrouter", "pollinations"}
    assert {p["name"] for p in CATALOG} <= gateway_names

    marked = catalog_with_status({"groq": True})
    groq = next(p for p in marked if p["name"] == "groq")
    assert groq["configured"] is True
    assert groq["signup_url"].startswith("https://")
    assert next(p for p in marked if p["name"] == "pollinations")["configured"] is False


def test_scout_declines_without_a_model():
    """No provider means no proposal, not an invented one."""
    import asyncio
    from app.tool_scout import scout_for_tool

    p = asyncio.run(scout_for_tool(None, None))
    assert p.propose is False
    assert p.source == "no_model"


def test_scout_verification_treats_401_as_reachable():
    """A page that needs a key exists; a 404 does not. The difference matters."""
    import asyncio
    from app.tool_scout import verify_source_url

    class R:
        def __init__(self, ok, error=""):
            self.ok, self.error = ok, error

    async def f404(url):
        return R(False, "HTTP 404")

    async def f401(url):
        return R(False, "HTTP 401")

    async def f200(url):
        return R(True)

    assert asyncio.run(verify_source_url("https://x.example", f200))[0] is True
    assert asyncio.run(verify_source_url("https://x.example", f401))[0] is True
    assert asyncio.run(verify_source_url("https://x.example", f404))[0] is False
    assert asyncio.run(verify_source_url("not-a-url", f200))[0] is False


# ---------------- operator-defined credential slots ----------------
from app.credentials import CredentialStore, validate_key, validate_value  # noqa: E402
from app.tools.connectors import ToolRequestCredential                     # noqa: E402


def test_slot_key_is_normalised_and_validated():
    assert validate_key(" shopify admin token ") == "SHOPIFY_ADMIN_TOKEN"
    for bad in ["", "1BAD", "has-dash", "a", "has space!", "X" * 60]:
        try:
            validate_key(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} should have been rejected")


def test_slot_appears_in_catalog_with_metadata_and_can_be_removed():
    _s, store, _reg, _gw = _fresh()
    creds = CredentialStore(store.db)
    before = len(creds.every_item())
    slot = creds.add_slot(key="shopify_admin_token", label="Shopify token",
                          help_text="Pushes products.", url="https://example.test",
                          group="E-commerce", scope="project", secret=True,
                          placeholder="shpat_…", required=True)
    assert slot["key"] == "SHOPIFY_ADMIN_TOKEN"

    items = {i["key"]: i for i in creds.every_item()}
    assert len(items) == before + 1
    it = items["SHOPIFY_ADMIN_TOKEN"]
    assert it["custom"] is True and it["required"] is True
    assert it["url"] == "https://example.test"
    assert it["secret"] is True

    # A required slot that is unset is reported so Settings can flag it.
    assert creds.status("")["SHOPIFY_ADMIN_TOKEN"]["set"] is False

    # Setting the value stores it encrypted and reports only a mask.
    creds.set("", "SHOPIFY_ADMIN_TOKEN", "shpat_secret_value_1234")
    st = creds.status("")
    assert st["SHOPIFY_ADMIN_TOKEN"]["set"] is True
    assert "shpat_secret" not in st["SHOPIFY_ADMIN_TOKEN"]["hint"]
    raw = store.db.one("SELECT value_enc FROM credentials WHERE key=?",
                       ("SHOPIFY_ADMIN_TOKEN",))["value_enc"]
    assert "shpat_secret" not in raw

    # Removing the slot removes the stored value too: no orphaned secrets.
    assert creds.remove_slot("SHOPIFY_ADMIN_TOKEN") is True
    assert store.db.one("SELECT 1 FROM credentials WHERE key=?",
                        ("SHOPIFY_ADMIN_TOKEN",)) is None
    assert "SHOPIFY_ADMIN_TOKEN" not in {i["key"] for i in creds.every_item()}


def test_slot_rejects_builtin_collision_and_duplicate():
    _s, store, _reg, _gw = _fresh()
    creds = CredentialStore(store.db)
    args = dict(key="GROQ_API_KEY", label="x", help_text="", url="",
                group="Custom", scope="global", secret=True, placeholder="",
                required=False)
    try:
        creds.add_slot(**args)
    except ValueError as exc:
        assert "built-in" in str(exc)
    else:
        raise AssertionError("a built-in key must not be re-declarable")

    ok = dict(args, key="MY_TOKEN")
    creds.add_slot(**ok)
    try:
        creds.add_slot(**ok)
    except ValueError as exc:
        assert "already" in str(exc)
    else:
        raise AssertionError("a duplicate slot must be rejected")


def test_value_shape_checks_are_advisory_only_for_known_shapes():
    assert validate_value("SMTP_PORT", "587") is None
    assert validate_value("SMTP_PORT", "not-a-port") is not None
    assert validate_value("GITHUB_TOKEN", "ghp_" + "a" * 30) is None
    assert validate_value("GITHUB_TOKEN", "nonsense") is not None
    # An unlisted provider is never rejected: only shape is checked.
    assert validate_value("SOME_CUSTOM_KEY", "anything at all") is None


def test_request_credential_tool_declares_slot_and_queues_one_action():
    _s, store, _reg, _gw = _fresh()
    creds = CredentialStore(store.db)
    proj = store.create_project(name="P", objective="O") if hasattr(
        store, "create_project") else None
    pid = proj["id"] if isinstance(proj, dict) else store.list_projects()[0]["id"]
    ctx = ToolContext(pid, "", "", ".", None, store=store, credentials=creds)
    tool = ToolRequestCredential()

    args = {"key": "quickbooks_realm_id", "label": "QuickBooks realm ID",
            "purpose": "Reads the books.", "url": "https://developer.intuit.com"}
    r = asyncio.run(tool.run(args, ctx))
    assert r.ok, r.error
    assert "QUICKBOOKS_REALM_ID" in {i["key"] for i in creds.every_item()}

    actions = store.list_human_actions(pid)
    assert sum("QuickBooks" in a["title"] for a in actions) == 1
    # Asking again must not queue a duplicate human action.
    asyncio.run(tool.run(args, ctx))
    actions = store.list_human_actions(pid)
    assert sum("QuickBooks" in a["title"] for a in actions) == 1


def test_placeholder_content_is_detected_so_a_template_is_not_shipped_as_a_report():
    """A model-authored write_file whose content is a self-instruction is unfilled.

    Live failure: a research task finished "completed" with a file containing
    "What is a minimum order quantity (MOQ)?\n\n[Write a concise definition...]".
    The step succeeded, so nothing downstream noticed the report was a template.
    """
    from app.orchestrator import _is_placeholder_content as placeholder

    assert placeholder("")
    assert placeholder(
        "What is a minimum order quantity (MOQ)?\n\n"
        "[Write a concise definition based on the fetched source. Include an inline "
        "citation with the source title and URL.]")
    assert placeholder("Write the summary here\nAdd the citation below")


def test_genuine_report_content_is_not_mistaken_for_a_placeholder():
    from app.orchestrator import _is_placeholder_content as placeholder

    real = ("# MOQ\n\nA minimum order quantity is the smallest quantity a supplier "
            "will sell. See [Alibaba](https://example.com/moq). MOQ covers setup costs.")
    assert not placeholder(real)
    assert not placeholder("## Findings\n\nGrowth was 12% (https://statista.com/x).\n\n"
                           "- Validate with a 50-unit test order.")


def test_android_shell_keeps_recovery_paths_and_same_origin_guard():
    """The APK is a thin WebView, so these three things must stay true.

    Live failure: the app showed a blank screen because onPageFinished cleared the
    error panel after a failed load, hiding the only "change server" button.
    """
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "android" / "java" /
           "dev" / "openhands" / "operator" / "MainActivity.java").read_text()

    # A failed main-frame load must not be able to hide the error panel.
    assert "loadFailed" in src
    finished = src[src.index("public void onPageFinished"):]
    finished = finished[:finished.index("onReceivedError")]
    assert "if (loadFailed) return;" in finished

    # Same-origin is compared by origin, not string prefix.
    assert "startsWith(serverUrl)" not in src
    assert "originOf" in src and "sameOrigin" in src

    # Backup restore needs the file chooser, and only one chrome client may be set.
    assert src.count("setWebChromeClient") == 1
    assert "onShowFileChooser" in src
    assert "onActivityResult" in src


def test_mobile_css_keeps_phone_layout_safe():
    """Guards the Android layout fixes.

    Measured live at 360px: the topbar forced the document to 443px, so Android
    zoomed the whole app out (everything looked tiny), and provider rows clipped
    their text by up to 84px.
    """
    from pathlib import Path
    css = (Path(__file__).resolve().parent.parent /
           "app" / "static" / "css" / "app.css").read_text()

    # A flex child must be allowed to shrink, or long text widens the page.
    assert "min-width: 0" in css
    assert ".brand-block" in css and "min-width: 0" in css.split(".brand-block")[1].split("}")[0]

    # Inputs below 16px make Android Chrome zoom on focus.
    assert "font-size: 16px" in css
    slot = css.split("#slot-form input[type=\"text\"]")[1].split("}")[0]
    assert "font-size: 16px" in slot, "slot form inputs must not drop below 16px"

    # Provider rows must wrap rather than overflow their card.
    assert ".provider-row > .grow" in css
