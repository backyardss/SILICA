"""Business operations tools.

The business model tool is fully deterministic: it computes unit economics,
contribution margin, break-even and cash-flow need, and returns every formula
step so the report can show its working. Draft communications are prepared but
NEVER sent - sending is a consequential external action that requires explicit
human approval.
"""
from __future__ import annotations

import math
from typing import Any

from .base import Tool, ToolContext, ToolResult


class ToolBusinessModel(Tool):
    name = "business_model"
    description = ("Compute a full unit-economics model: gross profit, contribution margin, "
                   "fixed costs, break-even units/revenue, and initial cash requirement. "
                   "Deterministic; shows every formula.")
    input_schema = {
        "type": "object",
        "properties": {
            "sell_price": {"type": "number"},
            "unit_cost": {"type": "number"},
            "variable_cost_per_unit": {"type": "number"},
            "fixed_costs_monthly": {"type": "number"},
            "monthly_units_expected": {"type": "integer"},
            "initial_inventory_units": {"type": "integer"},
            "one_off_costs": {"type": "number"},
        },
        "required": ["sell_price", "unit_cost"],
    }
    timeout = 15
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        price = float(args["sell_price"])
        unit_cost = float(args["unit_cost"])
        var = float(args.get("variable_cost_per_unit", 0.0))
        fixed = float(args.get("fixed_costs_monthly", 0.0))
        units = int(args.get("monthly_units_expected", 0))
        inv = int(args.get("initial_inventory_units", 0))
        one_off = float(args.get("one_off_costs", 0.0))

        if price <= 0:
            return ToolResult(ok=False, error="sell_price must be positive",
                              summary="business_model: invalid price")

        gross_profit = price - unit_cost
        gross_margin = gross_profit / price
        contribution = price - unit_cost - var
        cm_ratio = contribution / price
        break_even_units = (fixed / contribution) if contribution > 0 else math.inf
        break_even_revenue = break_even_units * price if contribution > 0 else math.inf
        monthly_contribution = contribution * units
        monthly_operating_profit = monthly_contribution - fixed
        initial_cash = unit_cost * inv + one_off

        steps = [
            f"gross profit per unit = sell_price - unit_cost = {price} - {unit_cost} = {round(gross_profit, 4)}",
            f"gross margin = gross profit / sell_price = {round(gross_profit, 4)} / {price} = {round(gross_margin * 100, 2)}%",
            f"contribution per unit = sell_price - unit_cost - variable cost = {price} - {unit_cost} - {var} = {round(contribution, 4)}",
            f"contribution margin ratio = contribution / sell_price = {round(cm_ratio * 100, 2)}%",
        ]
        if contribution > 0:
            steps.append(
                f"break-even units = fixed costs / contribution per unit = {fixed} / "
                f"{round(contribution, 4)} = {round(break_even_units, 1)} units per month")
            steps.append(
                f"break-even revenue = break-even units x sell_price = "
                f"{round(break_even_units, 1)} x {price} = {round(break_even_revenue, 2)}")
        else:
            steps.append("contribution per unit is zero or negative: no break-even point exists")
        if units:
            steps.append(
                f"monthly contribution = contribution per unit x expected units = "
                f"{round(contribution, 4)} x {units} = {round(monthly_contribution, 2)}")
            steps.append(
                f"monthly operating profit = monthly contribution - fixed costs = "
                f"{round(monthly_contribution, 2)} - {fixed} = {round(monthly_operating_profit, 2)}")
        if inv or one_off:
            steps.append(
                f"initial cash requirement = unit cost x initial inventory + one-off costs = "
                f"{unit_cost} x {inv} + {one_off} = {round(initial_cash, 2)}")

        risk_flags = []
        if gross_margin < 0.3:
            risk_flags.append(f"Gross margin is low at {round(gross_margin * 100, 1)}%; "
                              "marketing and returns may consume it entirely.")
        if contribution <= 0:
            risk_flags.append("Contribution per unit is not positive; every sale loses money.")
        if units and monthly_operating_profit < 0:
            risk_flags.append(f"At the expected {units} units/month the business still loses "
                              f"{round(-monthly_operating_profit, 2)} per month.")

        return ToolResult(
            ok=True,
            output={
                "gross_profit_per_unit": round(gross_profit, 4),
                "gross_margin_pct": round(gross_margin * 100, 2),
                "contribution_per_unit": round(contribution, 4),
                "contribution_margin_pct": round(cm_ratio * 100, 2),
                "break_even_units_monthly": (None if math.isinf(break_even_units)
                                             else round(break_even_units, 1)),
                "break_even_revenue_monthly": (None if math.isinf(break_even_revenue)
                                               else round(break_even_revenue, 2)),
                "monthly_contribution": round(monthly_contribution, 2),
                "monthly_operating_profit": round(monthly_operating_profit, 2),
                "initial_cash_requirement": round(initial_cash, 2),
                "risk_flags": risk_flags,
                "steps": steps,
            },
            summary=(f"business_model: gross margin {round(gross_margin * 100, 1)}%, "
                     f"contribution {round(contribution, 2)}/unit, "
                     f"break-even {round(break_even_units, 1) if contribution > 0 else 'n/a'} units"),
            verified=True)


class ToolDraftCommunication(Tool):
    name = "draft_communication"
    description = ("Draft an email or message (supplier enquiry, customer outreach). "
                   "Produces a DRAFT ONLY; nothing is ever sent.")
    input_schema = {
        "type": "object",
        "properties": {
            "recipient_type": {"type": "string", "enum": ["supplier", "customer", "other"]},
            "purpose": {"type": "string"},
            "details": {"type": "string"},
            "tone": {"type": "string"},
        },
        "required": ["recipient_type", "purpose"],
    }
    timeout = 45
    effects = False  # drafting has no external effect; sending would, and is a human action
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        recipient = args["recipient_type"]
        purpose = args["purpose"]
        details = args.get("details", "")
        tone = args.get("tone", "professional and concise")
        fallback = (
            f"Subject: {purpose}\n\n"
            f"Hello,\n\nI am enquiring about {purpose.lower()}. {details}\n\n"
            "Could you please confirm:\n"
            "1. Your minimum order quantity and unit price at that quantity.\n"
            "2. Production and shipping lead times.\n"
            "3. Available quality documentation or samples.\n"
            "4. Payment terms and any tooling or setup fees.\n\n"
            "Thank you,\n[your name]"
        )
        draft = fallback
        provider_used = "deterministic_template"
        if ctx.gateway is not None:
            try:
                comp = await ctx.gateway.complete([
                    {"role": "system", "content":
                     "You draft short, specific business correspondence. Never invent facts, "
                     "prices, certifications or dates that were not supplied. Output only the "
                     "message body with a subject line. Keep it under 200 words."},
                    {"role": "user", "content":
                     f"Recipient: {recipient}\nPurpose: {purpose}\nKnown details: {details}\n"
                     f"Tone: {tone}"},
                ], max_tokens=600, temperature=0.4, retries=2)
                if comp.text.strip():
                    draft = comp.text.strip()
                    provider_used = f"{comp.provider}:{comp.model}"
            except Exception:  # noqa: BLE001
                pass  # fall back to the deterministic template; never fail the step
        return ToolResult(
            ok=True,
            output={"draft": draft, "sent": False, "generated_by": provider_used,
                    "note": "Draft only. Sending requires human approval."},
            summary=f"draft_communication: {recipient} draft prepared (not sent)",
            verified=True)


class ToolRequestHumanAction(Tool):
    name = "request_human_action"
    description = ("Add an item to the human-action queue: something only the operator can do "
                   "(confirm a quote, approve spending, supply a credential, make contact). "
                   "Never invent contacts, prices or deadlines.")
    input_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "description": {"type": "string"},
            "why": {"type": "string"},
            "evidence": {"type": "string"},
            "link": {"type": "string"},
            "next_step": {"type": "string"},
            "draft": {"type": "string"},
            "est_cost": {"type": "string"},
            "risk": {"type": "string"},
        },
        "required": ["title", "next_step"],
    }
    timeout = 10
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.store is None:
            return ToolResult(ok=False, error="no store available",
                              summary="request_human_action: no store")
        action = ctx.store.add_human_action(
            ctx.project_id, ctx.task_id,
            title=str(args["title"]), description=str(args.get("description", "")),
            why=str(args.get("why", "")), evidence=str(args.get("evidence", "")),
            link=str(args.get("link", "")), next_step=str(args["next_step"]),
            draft=str(args.get("draft", "")), est_cost=str(args.get("est_cost", "")),
            risk=str(args.get("risk", "")), requires_approval=True)
        return ToolResult(ok=True, output={"human_action_id": action["id"],
                                           "title": action["title"]},
                          summary=f"request_human_action: queued '{action['title']}'",
                          verified=True)


class ToolInventoryTrack(Tool):
    name = "inventory_track"
    description = ("Track a simple inventory table (units in, units out, remaining) and "
                   "compute reorder points. Stores a CSV in the project workspace.")
    input_schema = {
        "type": "object",
        "properties": {
            "items": {"type": "array"},
            "monthly_demand": {"type": "integer"},
            "lead_time_days": {"type": "integer"},
        },
        "required": ["items"],
    }
    timeout = 15
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        items = args["items"]
        if not isinstance(items, list):
            return ToolResult(ok=False, error="items must be an array",
                              summary="inventory_track: bad input")
        monthly_demand = int(args.get("monthly_demand", 0))
        lead_time = int(args.get("lead_time_days", 0))
        daily = monthly_demand / 30 if monthly_demand else 0
        reorder_point = math.ceil(daily * lead_time) if daily and lead_time else 0
        rows = []
        for it in items:
            if not isinstance(it, dict):
                continue
            in_units = float(it.get("in", it.get("units_in", 0)) or 0)
            out_units = float(it.get("out", it.get("units_out", 0)) or 0)
            remaining = in_units - out_units
            rows.append({
                "item": it.get("item", it.get("name", "?")),
                "units_in": in_units, "units_out": out_units, "remaining": remaining,
                "below_reorder_point": (remaining <= reorder_point) if reorder_point else None,
            })
        csv = "item,units_in,units_out,remaining,below_reorder_point\n" + "\n".join(
            f"{r['item']},{r['units_in']},{r['units_out']},{r['remaining']},{r['below_reorder_point']}"
            for r in rows)
        from pathlib import Path
        root = Path(ctx.data_dir) / "workspaces" / ctx.project_id
        root.mkdir(parents=True, exist_ok=True)
        path = root / "inventory.csv"
        path.write_text(csv, encoding="utf-8")
        return ToolResult(
            ok=True,
            output={"rows": rows, "reorder_point": reorder_point, "csv_path": "inventory.csv"},
            summary=f"inventory_track: {len(rows)} items, reorder point {reorder_point}",
            files=[{"path": "inventory.csv", "bytes": len(csv)}],
            verified=True)
