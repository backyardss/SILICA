"""Analysis tools.

All arithmetic is deterministic Python - never a model - so numbers in reports
are reproducible and auditable. Every tool returns the formula steps alongside
the numbers so the report can show its working.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .base import Tool, ToolContext, ToolResult


def _safe_eval(expr: str) -> float:
    """Evaluate a restricted arithmetic expression. No names, no calls, no attributes."""
    if not re.fullmatch(r"[0-9eE+\-*/().,%\s]+", expr or ""):
        raise ValueError("expression contains characters that are not allowed")
    cleaned = expr.replace("%", "/100")
    # Only digits and operators remain, so eval cannot reach the builtins we need to block.
    allowed = {"__builtins__": {}}
    return float(eval(cleaned, allowed))  # noqa: S307 (input is strictly filtered above)


class ToolCalc(Tool):
    name = "calc"
    description = ("Evaluate a list of named arithmetic expressions deterministically. "
                   "Use for margins, break-even, cash-flow and unit economics.")
    input_schema = {
        "type": "object",
        "properties": {
            "expressions": {"type": "object"},
            "notes": {"type": "string"},
        },
        "required": ["expressions"],
    }
    timeout = 10
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        exprs = args.get("expressions") or {}
        if not isinstance(exprs, dict) or not exprs:
            return ToolResult(ok=False, error="expressions must be a non-empty object",
                              summary="calc: no expressions")
        results: dict[str, Any] = {}
        steps: list[dict[str, Any]] = []
        for name, expr in exprs.items():
            if not isinstance(expr, str):
                results[name] = {"error": "expression must be a string"}
                continue
            try:
                value = _safe_eval(expr)
                results[name] = round(value, 6)
                steps.append({"name": name, "expression": expr, "value": round(value, 6)})
            except Exception as exc:  # noqa: BLE001
                results[name] = {"error": str(exc)}
        ok = any(isinstance(v, (int, float)) for v in results.values())
        return ToolResult(
            ok=ok, output={"results": results, "steps": steps,
                           "notes": args.get("notes", "")},
            summary=f"calc: computed {len(steps)}/{len(exprs)} expressions",
            verified=ok,
            error=None if ok else "no expression could be evaluated")


class ToolTable(Tool):
    name = "table"
    description = ("Build a comparison table from rows of data and compute per-row derived "
                   "columns such as margin, with the formula shown.")
    input_schema = {
        "type": "object",
        "properties": {
            "columns": {"type": "array"},
            "rows": {"type": "array"},
            "derived": {"type": "object"},
        },
        "required": ["columns", "rows"],
    }
    timeout = 15
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        columns = args["columns"]
        rows = args["rows"]
        derived = args.get("derived") or {}
        if not isinstance(columns, list) or not isinstance(rows, list):
            return ToolResult(ok=False, error="columns and rows must be arrays",
                              summary="table: bad input")
        out_rows = []
        errors: list[str] = []
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            computed = dict(row)
            for name, expr in derived.items():
                if not isinstance(expr, str):
                    continue
                local = re.sub(r"[^A-Za-z0-9_+\-*/().,%\s]", "", expr)
                try:
                    for k, v in row.items():
                        if isinstance(v, (int, float)) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                            local = re.sub(rf"\b{re.escape(k)}\b", repr(float(v)), local)
                    computed[name] = round(_safe_eval(local), 6)
                except Exception as exc:  # noqa: BLE001
                    computed[name] = None
                    errors.append(f"row {i} {name}: {exc}")
            out_rows.append(computed)
        all_cols = list(columns) + [c for c in derived if c not in columns]
        return ToolResult(
            ok=bool(out_rows),
            output={"columns": all_cols, "rows": out_rows,
                    "formulas": derived, "errors": errors},
            summary=f"table: {len(out_rows)} rows x {len(all_cols)} columns",
            verified=bool(out_rows))


class ToolCompare(Tool):
    name = "compare"
    description = ("Rank options against weighted criteria and return a transparent score "
                   "with the weights shown.")
    input_schema = {
        "type": "object",
        "properties": {
            "criteria": {"type": "array"},
            "options": {"type": "array"},
        },
        "required": ["criteria", "options"],
    }
    timeout = 15
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        criteria = args["criteria"]  # [{"name":..,"weight":..}]
        options = args["options"]    # [{"name":..,"scores":{"criterion":1-5}}]
        if not isinstance(criteria, list) or not isinstance(options, list) or not criteria:
            return ToolResult(ok=False, error="criteria and options must be non-empty arrays",
                              summary="compare: bad input")
        total_weight = sum(float(c.get("weight", 1)) for c in criteria) or 1.0
        scored = []
        for opt in options:
            scores = opt.get("scores", {}) or {}
            weighted = 0.0
            breakdown = {}
            for c in criteria:
                w = float(c.get("weight", 1)) / total_weight
                s = float(scores.get(c["name"], 0))
                contribution = w * s
                weighted += contribution
                breakdown[c["name"]] = {"score": s, "weight": round(w, 4),
                                        "contribution": round(contribution, 4)}
            scored.append({"name": opt.get("name", "?"), "weighted_score": round(weighted, 4),
                           "breakdown": breakdown})
        scored.sort(key=lambda x: x["weighted_score"], reverse=True)
        for rank, item in enumerate(scored, 1):
            item["rank"] = rank
        return ToolResult(
            ok=True, output={"ranking": scored, "normalised_weights": {
                c["name"]: round(float(c.get("weight", 1)) / total_weight, 4) for c in criteria}},
            summary=f"compare: ranked {len(scored)} options",
            verified=True)


class ToolSupplierCost(Tool):
    name = "supplier_cost"
    description = ("Compute landed cost per unit and gross margin for a supplier quote, "
                   "including shipping, duty and defect allowance.")
    input_schema = {
        "type": "object",
        "properties": {
            "unit_cost": {"type": "number"},
            "quantity": {"type": "integer"},
            "shipping_total": {"type": "number"},
            "duty_rate": {"type": "number"},
            "defect_rate": {"type": "number"},
            "sell_price": {"type": "number"},
        },
        "required": ["unit_cost", "quantity"],
    }
    timeout = 10
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        unit = float(args["unit_cost"])
        qty = int(args["quantity"])
        ship = float(args.get("shipping_total", 0.0))
        duty = float(args.get("duty_rate", 0.0))       # e.g. 0.12 for 12%
        defect = float(args.get("defect_rate", 0.0))   # e.g. 0.03 for 3%
        price = args.get("sell_price")

        goods = unit * qty
        shipping_per_unit = ship / qty if qty else 0.0
        duty_per_unit = unit * duty
        effective_unit = (unit + shipping_per_unit + duty_per_unit)
        if defect > 0:
            effective_unit = effective_unit / (1 - defect)  # cost of replacing defects

        out: dict[str, Any] = {
            "goods_cost": round(goods, 2),
            "shipping_per_unit": round(shipping_per_unit, 4),
            "duty_per_unit": round(duty_per_unit, 4),
            "defect_adjusted_unit_cost": round(effective_unit, 4),
            "landed_cost_total": round(effective_unit * qty, 2),
            "steps": [
                f"goods cost = unit_cost x quantity = {unit} x {qty} = {round(goods, 2)}",
                f"shipping per unit = shipping_total / quantity = {ship} / {qty} = {round(shipping_per_unit, 4)}",
                f"duty per unit = unit_cost x duty_rate = {unit} x {duty} = {round(duty_per_unit, 4)}",
                f"defect adjustment = (unit + shipping + duty) / (1 - defect_rate) "
                f"= {round(unit + shipping_per_unit + duty_per_unit, 4)} / {round(1 - defect, 4)} "
                f"= {round(effective_unit, 4)}",
                f"landed cost total = defect-adjusted unit cost x quantity = {round(effective_unit * qty, 2)}",
            ],
        }
        if price is not None:
            price = float(price)
            gross_profit = price - effective_unit
            out["sell_price"] = round(price, 2)
            out["gross_profit_per_unit"] = round(gross_profit, 4)
            out["gross_margin_pct"] = round((gross_profit / price * 100) if price else 0.0, 2)
            out["break_even_units"] = (round(ship / gross_profit, 1)
                                       if gross_profit > 0 and ship > 0 else 0)
            out["steps"].append(
                f"gross profit per unit = sell_price - landed unit cost = {price} - "
                f"{round(effective_unit, 4)} = {round(gross_profit, 4)}")
            out["steps"].append(
                f"gross margin = gross profit / sell_price = "
                f"{round((gross_profit / price * 100) if price else 0.0, 2)}%")
        return ToolResult(ok=True, output=out,
                          summary=f"supplier_cost: landed unit cost {round(effective_unit, 2)}",
                          verified=True)
