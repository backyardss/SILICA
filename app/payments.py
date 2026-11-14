"""Operator payment details (UPI), stored server-side and gated by a password.

Money flows one way here: IN. The operator enters a UPI ID once, in Settings,
behind a password. The agent may then *read* it to embed a payment link or a
QR code in a generated site so customers can pay. The agent can never change
it, and nothing here can move money out.

Why a separate password:
  * The UPI ID is the one setting that can cause money to be misdirected, so a
    change to it requires re-entering a password even inside an authenticated
    session. A stolen session cookie alone is not enough to redirect payments.
  * Reading is allowed without the password so the agent can use it in a site.

Storage: the password is stored only as a PBKDF2-HMAC-SHA256 hash with a random
salt. The UPI ID itself is stored in plain text because it is not a secret in
the same sense - it is printed on every invoice - but it is never returned to
the client except as a masked value, and never written to logs.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import quote, urlencode

PBKDF2_ITERATIONS = 200_000
_SALT_BYTES = 16

# A UPI ID is `<handle>@<psp>`, e.g. `name@okhdfcbank`. Keep it strict: no spaces,
# no scheme, no path. This value goes into a payee field, so anything odd is rejected.
_UPI_RE = re.compile(r"^[a-zA-Z0-9._-]{2,64}@[a-zA-Z]{2,32}$")
# UPI's own scheme: a VPA may carry these characters in the handle.
_PAYEE_NAME_MAX = 80


def validate_upi_id(value: str) -> tuple[bool, str]:
    value = (value or "").strip()
    if not value:
        return False, "UPI ID is empty"
    if not _UPI_RE.match(value):
        return False, ("UPI ID must look like name@bank (letters, digits, dot, "
                       "underscore or hyphen before the @)")
    return True, ""


def _hash_password(password: str, salt: bytes) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return dk.hex()


def _now() -> float:
    return time.time()


def upi_payment_uri(upi_id: str, payee_name: str = "", amount: float | None = None,
                    note: str = "", currency: str = "INR") -> str:
    """Build a UPI deep link a payment app understands.

    Format per NPCI's UPI linking spec: upi://pay?pa=<vpa>&pn=<name>&am=<amount>
    &cu=<currency>&tn=<note>. Only pa is mandatory. Amounts are formatted with
    two decimals; an absent amount lets the payer choose.
    """
    ok, err = validate_upi_id(upi_id)
    if not ok:
        raise ValueError(err)
    params: list[tuple[str, str]] = [("pa", upi_id.strip())]
    if payee_name:
        params.append(("pn", payee_name[:_PAYEE_NAME_MAX]))
    if amount is not None:
        params.append(("am", f"{float(amount):.2f}"))
    params.append(("cu", (currency or "INR").upper()[:3]))
    if note:
        params.append(("tn", note[:50]))
    return "upi://pay?" + urlencode(params, quote_via=quote)


def qr_svg(data: str, scale: int = 4, border: int = 2) -> str:
    """Return an inline SVG QR code, or '' if the QR library is unavailable.

    Inline SVG (not a PNG) keeps the generated site self-contained and sharp on
    any screen, and avoids a request to a third-party QR service, which would
    leak the operator's UPI ID to that service.
    """
    try:
        import segno  # pure-python, MIT
    except Exception:
        return ""
    try:
        qr = segno.make(data, error="m")
        import io
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=scale, border=border, xmldecl=False,
                svgns=True, nl=False)
        svg = buf.getvalue().decode("utf-8")
        # Make it scale to its container rather than a fixed pixel size.
        svg = svg.replace("<svg ", '<svg style="width:100%;height:auto;max-width:220px" ', 1)
        return svg
    except Exception:
        return ""


class PaymentStore:
    """Payment settings backed by the app's settings store (db.get_setting/set_setting)."""

    KEY = "payments"

    def __init__(self, db: Any):
        self.db = db

    # ---- raw record -----------------------------------------------------
    def _load(self) -> dict[str, Any]:
        raw = self.db.get_setting(self.KEY) or {}
        return raw if isinstance(raw, dict) else {}

    def _save(self, rec: dict[str, Any]) -> None:
        self.db.set_setting(self.KEY, rec)

    # ---- status ---------------------------------------------------------
    def is_configured(self) -> bool:
        rec = self._load()
        return bool(rec.get("upi_id")) and bool(rec.get("password_hash"))

    def public_status(self) -> dict[str, Any]:
        """Never returns the UPI ID in full and never returns the hash."""
        rec = self._load()
        upi = rec.get("upi_id") or ""
        return {
            "configured": self.is_configured(),
            "upi_id_masked": _mask_upi(upi) if upi else "",
            "payee_name": rec.get("payee_name", ""),
            "currency": rec.get("currency", "INR"),
            "updated_at": rec.get("updated_at"),
        }

    # ---- password gate --------------------------------------------------
    def verify_password(self, password: str) -> bool:
        rec = self._load()
        stored = rec.get("password_hash")
        salt = rec.get("salt")
        if not stored or not salt:
            return False
        try:
            salt_b = bytes.fromhex(salt)
        except ValueError:
            return False
        candidate = _hash_password(password or "", salt_b)
        return hmac.compare_digest(candidate, stored)

    def set_credentials(self, upi_id: str, password: str,
                        payee_name: str = "", currency: str = "INR") -> tuple[bool, str]:
        """First-time setup. Fails if a password already exists - use change()."""
        if self.is_configured():
            return False, "payments are already set up; use change (requires the current password)"
        return self._write(upi_id, password, payee_name, currency, require_current=None)

    def change(self, current_password: str, new_password: str | None = None,
               upi_id: str | None = None, payee_name: str | None = None,
               currency: str | None = None) -> tuple[bool, str]:
        """Change the UPI ID and/or the password. Always requires the current password."""
        if not self.is_configured():
            return False, "payments are not set up yet"
        return self._write(upi_id, new_password, payee_name, currency,
                           require_current=current_password)

    def _write(self, upi_id: str | None, password: str | None, payee_name: str | None,
               currency: str | None, require_current: str | None) -> tuple[bool, str]:
        rec = self._load()
        if require_current is not None:
            if not self.verify_password(require_current):
                return False, "current password is incorrect"
        if upi_id is not None:
            ok, err = validate_upi_id(upi_id)
            if not ok:
                return False, err
            rec["upi_id"] = upi_id.strip()
        if password:
            if len(password) < 6:
                return False, "password must be at least 6 characters"
            salt = secrets.token_bytes(_SALT_BYTES)
            rec["salt"] = salt.hex()
            rec["password_hash"] = _hash_password(password, salt)
        if payee_name is not None:
            rec["payee_name"] = payee_name.strip()[: _PAYEE_NAME_MAX]
        if currency:
            rec["currency"] = currency.upper()[:3]
        if not rec.get("upi_id") or not rec.get("password_hash"):
            return False, "both a UPI ID and a password are required"
        rec["updated_at"] = _now()
        self._save(rec)
        return True, "saved"

    # ---- read path used by tools (no password needed) -------------------
    def payment_link(self, amount: float | None = None, note: str = "") -> dict[str, Any]:
        """What a tool needs to embed a payment inlet. No secrets returned."""
        if not self.is_configured():
            return {"configured": False}
        rec = self._load()
        uri = upi_payment_uri(rec["upi_id"], rec.get("payee_name", ""), amount, note,
                              rec.get("currency", "INR"))
        return {
            "configured": True,
            "upi_uri": uri,
            "upi_id_masked": _mask_upi(rec["upi_id"]),
            "payee_name": rec.get("payee_name", ""),
            "currency": rec.get("currency", "INR"),
            "qr_svg": qr_svg(uri),
        }

    # ---- export (for backup) -------------------------------------------
    def export_for_backup(self) -> dict[str, Any]:
        """The UPI ID only, never the password hash, for a local backup file."""
        rec = self._load()
        return {"upi_id": rec.get("upi_id", ""), "payee_name": rec.get("payee_name", ""),
                "currency": rec.get("currency", "INR")}


def _mask_upi(upi: str) -> str:
    """Show the PSP but hide most of the handle: `ab•••@okhdfcbank`."""
    if "@" not in upi:
        return "•" * len(upi)
    handle, psp = upi.split("@", 1)
    keep = handle[:2]
    return f"{keep}{'•' * max(3, len(handle) - 2)}@{psp}"
