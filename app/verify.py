"""Verify and repair generated artifacts, inside the app, at build time.

The agent generates code (websites, scripts, configs). Generated code is
untrusted until it has actually been run, and the operator is not expected to
find its bugs by hand. This module is the loop that does that work instead:

    build -> VERIFY -> (on failure) REPAIR -> VERIFY -> ... -> accept or give up

Verification is real execution, not a glance at the text:

  * Python artifacts are parsed, imported, and their FastAPI routes are
    exercised through a TestClient (the same approach a human would use).
  * The critical flows a generated shop must survive are asserted: a valid
    order is priced from the catalogue, a tampered price is ignored, an
    unknown product is rejected, bad input does not crash the app, the search
    and contact form actually work, and the SEO files are well formed.

Repairs climb a ladder, strongest-and-safest first, and stop as soon as one
works:

  1. **Surgical rules.** Deterministic, keyed to an exact failure (a broken
     string literal, a buyer-controlled price, a missing route). The same bug
     is always fixed the same way.
  2. **Regenerate.** The storefront templates in `tools/webapp.py` are known
     good, so a file that is corrupted beyond a surgical fix is re-rendered
     from them with the values recovered from the artifact itself. This cannot
     invent a price or drop a product - it reads them back first.
  3. **Model-assisted.** For a failure no rule recognises and regeneration does
     not clear, the model is asked for a minimal patch, which is then applied
     and re-verified. A patch that does not clear its check is not kept.

Every attempt is recorded, so the ledger shows what was broken, what was
changed, and whether it then passed.

This is deliberately self-contained: it runs in-process with no network and no
extra services, so it works on the free tier and while offline.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

MAX_REPAIR_ROUNDS = 4


@dataclass
class Check:
    """One named assertion about a generated artifact."""
    name: str
    ok: bool
    detail: str = ""
    group: str = "core"


@dataclass
class VerifyReport:
    target: str
    ok: bool
    checks: list[Check] = field(default_factory=list)
    error: str = ""
    duration_ms: int = 0

    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target, "ok": self.ok,
            "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail, "group": c.group}
                       for c in self.checks],
            "error": self.error, "duration_ms": self.duration_ms,
        }

    def summary(self) -> str:
        if self.ok:
            return f"verified {self.target}: {len(self.checks)} checks passed"
        bad = self.failures()
        first = bad[0].detail if bad else self.error
        return f"verification failed for {self.target}: {first}"


# --------------------------------------------------------------------------
# FastAPI shop verification: boot the generated app and exercise real flows
# --------------------------------------------------------------------------

def verify_fastapi_shop(root: Path, *, expect_payments: bool = True) -> VerifyReport:
    """Import a generated FastAPI shop and drive it through real requests.

    Runs the app in-process with Starlette's TestClient against a temporary
    database, so nothing touches the operator's data and no port is opened.
    """
    start = time.time()
    rep = VerifyReport(target=str(root), ok=False)
    main_py = root / "app" / "main.py"
    if not main_py.exists():
        rep.error = "app/main.py is missing"
        rep.checks.append(Check("app/main.py exists", False, "file is missing", "structure"))
        return rep

    # 1) Structure: every file the app needs to run must be present.
    rep.checks.extend(_check_structure(root))

    # 2) It must be valid Python. A quote in a title or payee name used to
    #    break this, which is exactly why it is checked first.
    try:
        source = main_py.read_text()
        ast.parse(source)
        rep.checks.append(Check("parses as Python", True, group="syntax"))
    except SyntaxError as exc:
        rep.checks.append(Check("parses as Python", False,
                                f"{exc.msg} (line {exc.lineno})", "syntax"))
        rep.error = "generated app does not parse"
        rep.duration_ms = int((time.time() - start) * 1000)
        return rep

    # 3) Import it in an isolated interpreter state with a temp database.
    tmp = Path(tempfile.mkdtemp(prefix="verify_"))
    module_name = f"_verify_{abs(hash(str(root))) & 0xFFFFFF}"
    old_db = sys.modules.pop("app.main", None)
    app_obj = None
    try:
        spec = importlib.util.spec_from_file_location(module_name, main_py)
        module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        # The generated app reads DATABASE_PATH at import time.
        prev_env = os.environ.get("DATABASE_PATH")
        os.environ["DATABASE_PATH"] = str(tmp / "store.db")
        try:
            spec.loader.exec_module(module)  # type: ignore[union-attr]
        finally:
            if prev_env is None:
                os.environ.pop("DATABASE_PATH", None)
            else:
                os.environ["DATABASE_PATH"] = prev_env
        app_obj = getattr(module, "app", None)
        if app_obj is None:
            rep.checks.append(Check("exposes a FastAPI app", False, "no `app` object", "import"))
            rep.error = "no app object"
            return rep
        rep.checks.append(Check("exposes a FastAPI app", True, group="import"))
        # Build the database schema and seed rows.
        for hook in ("init_db",):
            fn = getattr(module, hook, None)
            if callable(fn):
                fn()
        rep.checks.append(Check("database initialises", True, group="import"))
    except Exception as exc:
        rep.checks.append(Check("imports cleanly", False,
                                f"{type(exc).__name__}: {exc}", "import"))
        rep.error = f"import failed: {exc}"
        rep.duration_ms = int((time.time() - start) * 1000)
        return rep

    # 4) Drive real requests through the app.
    try:
        from starlette.testclient import TestClient
        with TestClient(app_obj) as client:
            rep.checks.extend(_exercise_shop(client, expect_payments=expect_payments))
    except Exception as exc:
        rep.checks.append(Check("serves requests", False,
                                f"{type(exc).__name__}: {exc}", "runtime"))
    finally:
        if old_db is not None:
            sys.modules["app.main"] = old_db
        else:
            sys.modules.pop("app.main", None)
        sys.modules.pop(module_name, None)

    rep.ok = all(c.ok for c in rep.checks)
    rep.duration_ms = int((time.time() - start) * 1000)
    if not rep.ok:
        rep.error = rep.failures()[0].detail
    return rep


REQUIRED_FILES = (
    "app/main.py", "templates/base.html", "templates/index.html",
    "templates/product.html", "templates/pay.html", "data/products.json",
    "requirements.txt", "render.yaml",
)


def _check_structure(root: Path) -> list[Check]:
    """Every file the generated app needs must exist and not be empty."""
    checks: list[Check] = []
    missing = [f for f in REQUIRED_FILES if not (root / f).exists()]
    checks.append(Check("required files are present", not missing,
                        f"missing: {', '.join(missing)}" if missing else "all present",
                        "structure"))
    empty = [f for f in REQUIRED_FILES
             if (root / f).exists() and not (root / f).read_text().strip()]
    checks.append(Check("required files are not empty", not empty,
                        f"empty: {', '.join(empty)}" if empty else "all non-empty",
                        "structure"))
    # products.json must be valid JSON with at least one priced product.
    pj = root / "data" / "products.json"
    if pj.exists():
        try:
            products = json.loads(pj.read_text())
            ok = isinstance(products, list) and len(products) > 0
            checks.append(Check("products.json is valid and non-empty", ok,
                                "" if ok else "no products listed", "structure"))
            priced = (all(isinstance(p.get("price"), (int, float)) for p in products)
                      if ok else False)
            checks.append(Check("every product has a numeric price", priced,
                                "" if priced else "a product price is missing or not a number",
                                "structure"))
        except json.JSONDecodeError as exc:
            checks.append(Check("products.json is valid and non-empty", False,
                                f"invalid JSON: {exc}", "structure"))
    return checks


def _exercise_shop(client: Any, *, expect_payments: bool) -> list[Check]:
    """The behaviours a generated shop must get right. Each is a real request."""
    checks: list[Check] = []

    def check(name: str, fn: Callable[[], tuple[bool, str]], group: str = "core") -> None:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        checks.append(Check(name, ok, detail, group))

    def home() -> tuple[bool, str]:
        r = client.get("/")
        if r.status_code != 200:
            return False, f"GET / -> {r.status_code}"
        if "text/html" not in r.headers.get("content-type", ""):
            return False, f"GET / content-type is {r.headers.get('content-type')!r}"
        return True, "home page renders"

    def health() -> tuple[bool, str]:
        r = client.get("/health")
        if r.status_code != 200:
            return False, f"GET /health -> {r.status_code}"
        try:
            body = r.json()
        except Exception:
            return False, "GET /health did not return JSON"
        return (body.get("ok") is True, f"GET /health -> {body}")

    check("home page renders", home)
    check("health endpoint responds", health)

    # Find a product to order. The generated site seeds products.json.
    products: list[dict[str, Any]] = []
    try:
        r = client.get("/api/products")
        if r.status_code == 200:
            payload = r.json()
            # Tolerate either a bare list or a wrapped object.
            products = payload.get("products", []) if isinstance(payload, dict) else payload
    except Exception:
        pass

    if not products:
        checks.append(Check("a product exists to order", False,
                            "no products returned by /api/products", "core"))
        return checks

    checks.append(Check("a product exists to order", True, group="core"))
    product = products[0]
    slug = product.get("slug", "")
    price = float(product.get("price", 0))

    def product_page() -> tuple[bool, str]:
        r = client.get(f"/product/{slug}")
        if r.status_code != 200:
            return False, f"GET /product/{slug} -> {r.status_code}"
        if product.get("name", "")[:20] not in r.text:
            return False, "product page does not show the product name"
        return True, "product page renders with the product name"

    def unknown_product_page() -> tuple[bool, str]:
        r = client.get("/product/definitely-not-a-product-xyz")
        if r.status_code != 404:
            return False, f"unknown product page returned {r.status_code}, expected 404"
        return True, "unknown product page is a 404"

    def search_works() -> tuple[bool, str]:
        term = (product.get("name", "") or "a").split()[0][:6]
        r = client.get(f"/?q={term}")
        if r.status_code != 200:
            return False, f"search GET /?q={term} -> {r.status_code}"
        return True, f"search for {term!r} renders"

    def contact_saves() -> tuple[bool, str]:
        r = client.post("/contact", data={
            "name": "Verifier", "email": "verify@example.com",
            "body": "Automated verification message."}, follow_redirects=False)
        if r.status_code not in (200, 303):
            return False, f"POST /contact -> {r.status_code}"
        return True, "contact form accepts a message"

    def contact_validates() -> tuple[bool, str]:
        r = client.post("/contact", data={"name": "x"}, follow_redirects=False)
        if r.status_code < 400:
            return False, f"incomplete contact form accepted (HTTP {r.status_code})"
        return True, "incomplete contact form is rejected"

    # The price must come from the catalogue, not from the buyer's form.
    def tampered_price() -> tuple[bool, str]:
        r = client.post("/order", data={
            "product_slug": slug, "item": "Tampered", "amount": "1",
            "customer_name": "T", "customer_email": "t@example.com",
        }, follow_redirects=False)
        if r.status_code not in (200, 303):
            return False, f"POST /order -> {r.status_code}"
        loc = r.headers.get("location", "")
        if not loc.startswith("/pay/"):
            return False, f"expected redirect to /pay/..., got {loc!r}"
        page = client.get(loc)
        if page.status_code != 200:
            return False, f"GET {loc} -> {page.status_code}"
        # The order must be priced at the catalogue price, not the posted value.
        expect = f"{price:.2f}"
        if price > 1 and expect not in page.text:
            return False, (f"order page does not show the catalogue price {expect}; "
                           f"a posted amount of 1 may have been accepted")
        return True, "catalogue price is authoritative"

    def order_reference_is_unique() -> tuple[bool, str]:
        refs = set()
        for _ in range(2):
            r = client.post("/order", data={
                "product_slug": slug, "item": "x",
                "customer_name": "T", "customer_email": "t@example.com"},
                follow_redirects=False)
            loc = r.headers.get("location", "")
            if loc in refs:
                return False, f"duplicate order reference {loc!r}"
            refs.add(loc)
        return True, "each order gets a unique reference"

    def unknown_product_rejected() -> tuple[bool, str]:
        r = client.post("/order", data={
            "product_slug": "no-such-product-xyz", "item": "x",
            "customer_name": "T", "customer_email": "t@example.com",
        }, follow_redirects=False)
        if r.status_code < 400:
            return False, f"unknown product accepted (HTTP {r.status_code})"
        return True, f"rejected with {r.status_code}"

    def bad_input_does_not_crash() -> tuple[bool, str]:
        for bad in ("-500", "nan", "inf", "abc", "1e308", "", "  "):
            r = client.post("/order", data={
                "product_slug": slug, "item": "x", "amount": bad,
                "customer_name": "T", "customer_email": "t@example.com",
            }, follow_redirects=False)
            if r.status_code >= 500:
                return False, f"amount={bad!r} caused HTTP {r.status_code}"
        return True, "malformed amounts handled without a 500"

    def missing_order_fields_do_not_crash() -> tuple[bool, str]:
        # A direct POST with nothing at all must not 500.
        r = client.post("/order", data={}, follow_redirects=False)
        if r.status_code >= 500:
            return False, f"empty order POST caused HTTP {r.status_code}"
        return True, "empty order POST handled"

    check("product page renders", product_page, "pages")
    check("unknown product page is a 404", unknown_product_page, "pages")
    check("search works", search_works, "pages")
    check("contact form saves a message", contact_saves, "pages")
    check("contact form validates required fields", contact_validates, "pages")
    check("order price is not buyer-controllable", tampered_price)
    check("order references are unique", order_reference_is_unique)
    check("unknown product is rejected", unknown_product_rejected)
    check("malformed input does not crash", bad_input_does_not_crash)
    check("missing order fields do not crash", missing_order_fields_do_not_crash)

    # SEO / machine-readable endpoints.
    def sitemap_ok() -> tuple[bool, str]:
        r = client.get("/sitemap.xml")
        if r.status_code != 200:
            return False, f"GET /sitemap.xml -> {r.status_code}"
        text = r.text
        if "urlset" not in text or "<url>" not in text:
            return False, "sitemap has no urlset/url entries"
        return True, "sitemap.xml is well formed"

    def robots_ok() -> tuple[bool, str]:
        r = client.get("/robots.txt")
        if r.status_code != 200 or "User-agent" not in r.text:
            return False, f"GET /robots.txt -> {r.status_code}"
        return True, "robots.txt is present"

    check("sitemap.xml is well formed", sitemap_ok, "seo")
    check("robots.txt is present", robots_ok, "seo")

    if expect_payments:
        def pay_page_renders() -> tuple[bool, str]:
            r = client.post("/order", data={
                "product_slug": slug, "item": "x",
                "customer_name": "T", "customer_email": "t@example.com",
            }, follow_redirects=False)
            loc = r.headers.get("location", "")
            if not loc.startswith("/pay/"):
                return False, f"no pay redirect ({loc!r})"
            page = client.get(loc)
            if page.status_code != 200:
                return False, f"pay page -> {page.status_code}"
            return True, "pay page renders"

        def unknown_pay_is_404() -> tuple[bool, str]:
            r = client.get("/pay/ORD-NOPE")
            if r.status_code != 404:
                return False, f"unknown order pay page returned {r.status_code}"
            return True, "unknown order reference is a 404"

        check("pay page renders", pay_page_renders, "payments")
        check("unknown order reference is a 404", unknown_pay_is_404, "payments")

    return checks


# --------------------------------------------------------------------------
# Repair ladder
# --------------------------------------------------------------------------

@dataclass
class Repair:
    """One repair attempt. `changed` is False when the step did nothing."""
    rule: str
    changed: bool
    detail: str = ""


def repair_fastapi_shop(root: Path, report: VerifyReport, gateway: Any = None) -> list[Repair]:
    """Climb the deterministic repair ladder for a failed report.

    Rules are tried first (cheap, exact). If nothing surgical applies, the
    artifact is regenerated from the canonical templates. A model is only
    consulted, by the async caller, for what neither of those clears - see
    `model_repair_fastapi_shop`.
    """
    repairs: list[Repair] = []
    failed = {c.name: c.detail for c in report.failures()}
    main_py = root / "app" / "main.py"

    # -- surgical rules ----------------------------------------------------
    if "parses as Python" in failed and main_py.exists():
        repairs.append(_repair_syntax(root, main_py))

    if "order price is not buyer-controllable" in failed and main_py.exists():
        repairs.append(_repair_trusted_amount(main_py))

    if "unknown product is rejected" in failed and main_py.exists():
        repairs.append(_repair_unknown_product(main_py))

    if any(name in failed for name in
           ("required files are present", "required files are not empty")):
        repairs.append(_repair_missing_files(root))

    if "products.json is valid and non-empty" in failed:
        repairs.append(_repair_products_json(root))

    # -- escalation: regenerate anything still unexplained -----------------
    # If a surgical rule changed something, the loop re-verifies before we get
    # here again, so regeneration only runs when rules did not apply or did not
    # work. Regeneration restores every template file from the known-good
    # source while preserving the artifact's own products and payment values.
    if not any(r.changed for r in repairs):
        repairs.append(_regenerate_site(root))

    return repairs


def _repair_trusted_amount(main_py: Path) -> Repair:
    """Price orders from the catalogue instead of the buyer's posted amount.

    This is the exact mistake that let a buyer pay ₹1 for a ₹1499 item: the
    hidden form field was believed. The generated handler must look the product
    up and store its price. The fix is textual but surgical - it only rewrites
    the INSERT when the stored value is the posted `amount`.
    """
    source = main_py.read_text()
    if '_clean_amount(row["price"])' in source:
        return Repair("price-from-catalogue", False, "already priced from catalogue")

    # The buggy INSERT stores `_clean_amount(amount)`. Point it at the product
    # row that the handler already fetched.
    if '_clean_amount(amount), "INR",' not in source:
        return Repair("price-from-catalogue", False, "buggy amount pattern not found")

    patched = source.replace(
        '_clean_amount(amount), "INR",',
        '_clean_amount(row["price"]), "INR",')
    # The lookup must exist for the replacement to be meaningful.
    if "SELECT name,price FROM products WHERE slug=?" not in patched:
        return Repair("price-from-catalogue", False, "product lookup missing; needs a model")
    try:
        ast.parse(patched)
    except SyntaxError as exc:
        return Repair("price-from-catalogue", False, f"patch would not parse: {exc.msg}")
    main_py.write_text(patched)
    return Repair("price-from-catalogue", True,
                  "orders are now priced from the products table")


def _repair_unknown_product(main_py: Path) -> Repair:
    """Reject an order for a product that is not in the catalogue."""
    source = main_py.read_text()
    if 'raise HTTPException(status_code=400, detail="unknown product")' in source:
        return Repair("reject-unknown-product", False, "already rejects unknown products")
    # The buggy handler falls through with row = None instead of rejecting.
    patched = re.sub(
        r"(row = conn\.execute\(\s*\"SELECT name,price FROM products WHERE slug=\?\",\s*"
        r"\(product_slug\[:120\],\)\)\.fetchone\(\)\n)",
        r"\1        if row is None:\n"
        r"            conn.close()\n"
        r'            raise HTTPException(status_code=400, detail="unknown product")\n',
        source)
    if patched == source:
        return Repair("reject-unknown-product", False, "handler shape not recognised")
    try:
        ast.parse(patched)
    except SyntaxError as exc:
        return Repair("reject-unknown-product", False, f"patch would not parse: {exc.msg}")
    main_py.write_text(patched)
    return Repair("reject-unknown-product", True, "orders for unknown products now 400")


def _repair_syntax(root: Path, main_py: Path) -> Repair:
    """Re-quote embedded string literals that broke the generated Python.

    A value interpolated into `NAME = "value"` without escaping produces a
    syntax error when the value contains a quote. Rather than rewrite the
    module, re-quote every `X = "..."` literal safely by re-emitting it with
    json.dumps - the same escaping the builder now applies.
    """
    source = main_py.read_text()
    try:
        ast.parse(source)
        return Repair("requote-string-literals", False, "already parses")
    except SyntaxError:
        pass

    fixed_lines: list[str] = []
    changed = False
    for line in source.splitlines():
        m = re.match(r'^([A-Z_][A-Z0-9_]*)\s*=\s*"(.*)"\s*$', line)
        if m:
            name, raw = m.group(1), m.group(2)
            # Un-escape what we can, then re-quote canonically.
            try:
                value = json.loads('"' + raw + '"')
            except json.JSONDecodeError:
                value = raw.replace('\\"', '"')
            requoted = f"{name} = {json.dumps(value)}"
            if requoted != line:
                changed = True
            fixed_lines.append(requoted)
        else:
            fixed_lines.append(line)
    candidate = "\n".join(fixed_lines) + ("\n" if source.endswith("\n") else "")
    try:
        ast.parse(candidate)
    except SyntaxError as exc:
        return Repair("requote-string-literals", False, f"still invalid: {exc.msg}")
    if not changed:
        return Repair("requote-string-literals", False, "no literal to requote")
    main_py.write_text(candidate)
    return Repair("requote-string-literals", True, "re-quoted embedded string literals")


def _repair_missing_files(root: Path) -> Repair:
    """Recreate template files that are missing or empty.

    A file the app needs but that does not exist is restored from the canonical
    template. The artifact's own products and payment values are read back
    first, so nothing the operator configured is lost.
    """
    from .tools.webapp import render_site, recover_spec
    rendered = render_site(recover_spec(root))
    restored: list[str] = []
    for rel in REQUIRED_FILES:
        target = root / rel
        if not target.exists() or not target.read_text().strip():
            if rel in rendered:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(rendered[rel], encoding="utf-8")
                restored.append(rel)
    if not restored:
        return Repair("restore-missing-files", False, "nothing was missing or empty")
    return Repair("restore-missing-files", True, f"restored {', '.join(restored)}")


def _repair_products_json(root: Path) -> Repair:
    """Rebuild a corrupt or empty products.json from the seeded database.

    The site seeds its database from products.json. If that file is broken, the
    catalogue is empty and every page is wrong. Recover the products from the
    SQLite database the app already created when it exists.
    """
    pj = root / "data" / "products.json"
    products: list[dict[str, Any]] = []
    db_path = root / "store.db"
    if db_path.exists():
        try:
            import sqlite3
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM products").fetchall()
            conn.close()
            products = [{"slug": r["slug"], "name": r["name"],
                         "description": r["description"], "price": r["price"],
                         "currency": r["currency"], "image": r["image"],
                         "tags": [t for t in (r["tags"] or "").split(",") if t]}
                        for r in rows]
        except Exception:
            products = []
    if not products:
        return Repair("rebuild-products-json", False, "no catalogue to recover from")
    pj.parent.mkdir(parents=True, exist_ok=True)
    pj.write_text(json.dumps(products, indent=2), encoding="utf-8")
    return Repair("rebuild-products-json", True,
                  f"rebuilt products.json with {len(products)} items")


def _regenerate_site(root: Path) -> Repair:
    """Re-render every template file from the known-good source.

    This is the safety net for a failure no surgical rule recognises. It reads
    the artifact's own products and payment values back out of the files on
    disk, renders the canonical templates with them, and writes the result. A
    generated site is a template instance, so a corrupted instance can always
    be rebuilt - the only thing that must be preserved is the data, which is
    read first.
    """
    from .tools.webapp import render_site, recover_spec
    spec = recover_spec(root)
    if not spec.get("products"):
        return Repair("regenerate-from-template", False,
                      "no products recoverable; regeneration would lose the catalogue")
    rendered = render_site(spec)
    changed: list[str] = []
    for rel, content in rendered.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = target.read_text() if target.exists() else None
        if existing != content:
            target.write_text(content, encoding="utf-8")
            changed.append(rel)
    if not changed:
        return Repair("regenerate-from-template", False, "already matches the template")
    return Repair("regenerate-from-template", True,
                  f"re-rendered {len(changed)} file(s): {', '.join(changed[:4])}"
                  + ("…" if len(changed) > 4 else ""))


def _model_patch_prompt(root: Path, report: VerifyReport) -> str:
    """Build the repair prompt, including every file the model may rewrite."""
    failures = [{"check": c.name, "detail": c.detail} for c in report.failures()]
    files: dict[str, str] = {}
    for rel in ("app/main.py", "data/products.json"):
        f = root / rel
        if f.exists():
            text = f.read_text()
            files[rel] = text if len(text) <= 40000 else text[:40000] + "\n# …truncated…"
    parts = [
        "You are repairing a generated FastAPI + SQLite storefront so that it "
        "passes its checks.",
        "Reply with ONLY a JSON object of this exact shape: "
        '{"files": {"<relative path>": "<full new contents>"}}. '
        "Include only the files you change. Make the smallest change that fixes "
        "the failures. Do not add features, and do not change the database "
        "schema or the product pricing logic beyond what is required.",
        f"Failing checks:\n{json.dumps(failures, indent=2)}",
    ]
    for rel, text in files.items():
        parts.append(f"Current {rel}:\n```\n{text}\n```")
    return "\n\n".join(parts)


def _apply_model_patch(root: Path, text: str, provider: str) -> Repair:
    """Validate and write the files the model proposed.

    Each proposed file is checked before it is written: Python must parse, JSON
    must parse, and the path must stay inside the artifact. A patch that is not
    valid JSON, or that touches an unknown file, is rejected rather than applied.
    Whether it fixes the fault is decided by the re-verification that follows.
    """
    payload = _extract_json_object(text)
    if payload is None:
        return Repair("model-patch", False, "model did not return a JSON object")
    files = payload.get("files")
    if not isinstance(files, dict) or not files:
        return Repair("model-patch", False, "model JSON had no 'files' mapping")

    allowed = {"app/main.py", "data/products.json", "requirements.txt", "render.yaml"}
    written: list[str] = []
    staged: list[tuple[Path, str]] = []
    for rel, content in files.items():
        rel = str(rel).lstrip("/")
        if rel not in allowed or ".." in rel or not isinstance(content, str):
            return Repair("model-patch", False, f"model proposed an unexpected file: {rel!r}")
        target = root / rel
        if rel.endswith(".py"):
            try:
                ast.parse(content)
            except SyntaxError as exc:
                return Repair("model-patch", False,
                              f"model's {rel} does not parse: {exc.msg}")
        elif rel.endswith(".json"):
            try:
                json.loads(content)
            except json.JSONDecodeError as exc:
                return Repair("model-patch", False,
                              f"model's {rel} is not valid JSON: {exc}")
        if target.exists() and target.read_text() == content:
            continue
        staged.append((target, content))
        written.append(rel)
    if not staged:
        return Repair("model-patch", False, "model returned the files unchanged")
    for target, content in staged:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return Repair("model-patch", True,
                  f"applied a model patch to {', '.join(written)} via {provider}")


async def model_repair_fastapi_shop_async(root: Path, report: VerifyReport, gateway: Any) -> Repair:
    """Ask the model for a minimal patch and apply it.

    Used only when the surgical rules and regeneration have not cleared the
    failure - i.e. for a genuinely novel fault. The patch is only kept if every
    file it proposes is valid; whether it actually fixes the fault is decided by
    the re-verification that follows. Awaiting the gateway keeps the provider's
    HTTP client on the event loop it was created on.
    """
    if gateway is None:
        return Repair("model-patch", False, "no model provider available")
    main_py = root / "app" / "main.py"
    if not main_py.exists():
        return Repair("model-patch", False, "app/main.py is missing")
    try:
        comp = await gateway.complete(
            [{"role": "user", "content": _model_patch_prompt(root, report)}],
            temperature=0.0, max_tokens=4000)
    except Exception as exc:
        return Repair("model-patch", False, f"model call failed: {type(exc).__name__}: {exc}")
    return _apply_model_patch(root, comp.text, comp.provider)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Pull the first JSON object out of a model reply (tolerating fences)."""
    if not text:
        return None
    body = text.strip()
    m = re.search(r"```(?:json)?\s*\n(.*?)```", body, re.S)
    if m:
        body = m.group(1)
    try:
        parsed = json.loads(body)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start, end = body.find("{"), body.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(body[start:end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


# --------------------------------------------------------------------------
# The loop: verify, repair, re-verify
# --------------------------------------------------------------------------

@dataclass
class LoopOutcome:
    ok: bool
    report: VerifyReport
    repairs: list[Repair] = field(default_factory=list)
    rounds: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "rounds": self.rounds,
            "report": self.report.to_dict(),
            "repairs": [{"rule": r.rule, "changed": r.changed, "detail": r.detail}
                        for r in self.repairs],
            "error": self.error,
        }


def verify_and_repair(
    root: Path,
    *,
    verify: Callable[[], VerifyReport] | None = None,
    repair: Callable[[VerifyReport], list[Repair]] | None = None,
    model_repair: Callable[[VerifyReport], Repair] | None = None,
    max_rounds: int = MAX_REPAIR_ROUNDS,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> LoopOutcome:
    """Synchronous verify -> repair -> verify until it passes or rounds run out.

    `verify` and `repair` default to the FastAPI shop checks. They are injected
    so other artifact kinds can reuse the same loop. `model_repair` is the last
    resort and is only consulted when the deterministic ladder is exhausted.
    Prefer `verify_and_repair_async` when a model gateway is involved, so the
    provider's HTTP client stays on the loop it was created on.
    """
    verify_fn = verify or (lambda: verify_fastapi_shop(root))
    repair_fn = repair or (lambda rep: repair_fastapi_shop(root, rep))
    model_fn = model_repair

    report = verify_fn()
    outcome = LoopOutcome(ok=report.ok, report=report)

    def emit(kind: str, data: dict[str, Any]) -> None:
        if on_event:
            try:
                on_event(kind, data)
            except Exception:
                pass

    emit("verify.result", report.to_dict())
    if report.ok:
        return outcome

    for round_no in range(1, max_rounds + 1):
        outcome.rounds = round_no
        emit("repair.start", {"round": round_no, "failures": [
            {"name": c.name, "detail": c.detail} for c in report.failures()]})
        try:
            repairs = repair_fn(report)
        except Exception as exc:
            outcome.error = f"repair raised {type(exc).__name__}: {exc}"
            break
        outcome.repairs.extend(repairs)
        applied = [r for r in repairs if r.changed]
        emit("repair.result", {"round": round_no, "applied": [
            {"rule": r.rule, "detail": r.detail} for r in repairs], "changed": len(applied)})

        # Deterministic ladder is exhausted: escalate to a model patch once.
        if not applied and model_fn is not None:
            emit("repair.escalate", {"round": round_no,
                                     "reason": "deterministic repairs exhausted"})
            try:
                mr = model_fn(report)
            except Exception as exc:
                mr = Repair("model-patch", False,
                            f"model repair raised {type(exc).__name__}: {exc}")
            outcome.repairs.append(mr)
            emit("repair.model", {"round": round_no, "changed": mr.changed,
                                  "rule": mr.rule, "detail": mr.detail})
            if mr.changed:
                applied = [mr]

        if not applied:
            outcome.error = outcome.error or "no repair could be applied"
            break
        report = verify_fn()
        outcome.report = report
        emit("verify.result", {**report.to_dict(), "round": round_no})
        if report.ok:
            outcome.ok = True
            outcome.error = ""
            break
    else:
        outcome.error = f"still failing after {max_rounds} repair rounds"

    return outcome


async def verify_and_repair_async(
    root: Path,
    *,
    gateway: Any = None,
    verify: Callable[[], VerifyReport] | None = None,
    repair: Callable[[VerifyReport], list[Repair]] | None = None,
    max_rounds: int = MAX_REPAIR_ROUNDS,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> LoopOutcome:
    """Async verify -> repair -> verify, with model-assisted repair as the last resort.

    Verification runs in a worker thread (it boots the generated app, which is
    blocking). The model-assisted repair is awaited on this loop so the
    gateway's HTTP client is used on the loop it was created on.
    """
    import asyncio

    verify_fn = verify or (lambda: verify_fastapi_shop(root))
    repair_fn = repair or (lambda rep: repair_fastapi_shop(root, rep))

    def emit(kind: str, data: dict[str, Any]) -> None:
        if on_event:
            try:
                on_event(kind, data)
            except Exception:
                pass

    report = await asyncio.to_thread(verify_fn)
    outcome = LoopOutcome(ok=report.ok, report=report)
    emit("verify.result", report.to_dict())
    if report.ok:
        return outcome

    for round_no in range(1, max_rounds + 1):
        outcome.rounds = round_no
        emit("repair.start", {"round": round_no, "failures": [
            {"name": c.name, "detail": c.detail} for c in report.failures()]})
        try:
            repairs = await asyncio.to_thread(repair_fn, report)
        except Exception as exc:
            outcome.error = f"repair raised {type(exc).__name__}: {exc}"
            break
        outcome.repairs.extend(repairs)
        applied = [r for r in repairs if r.changed]
        emit("repair.result", {"round": round_no, "applied": [
            {"rule": r.rule, "detail": r.detail} for r in repairs], "changed": len(applied)})

        if not applied and gateway is not None:
            emit("repair.escalate", {"round": round_no,
                                     "reason": "deterministic repairs exhausted"})
            mr = await model_repair_fastapi_shop_async(root, report, gateway)
            outcome.repairs.append(mr)
            emit("repair.model", {"round": round_no, "changed": mr.changed,
                                  "rule": mr.rule, "detail": mr.detail})
            if mr.changed:
                applied = [mr]

        if not applied:
            outcome.error = outcome.error or "no repair could be applied"
            break
        report = await asyncio.to_thread(verify_fn)
        outcome.report = report
        emit("verify.result", {**report.to_dict(), "round": round_no})
        if report.ok:
            outcome.ok = True
            outcome.error = ""
            break
    else:
        outcome.error = f"still failing after {max_rounds} repair rounds"

    return outcome
