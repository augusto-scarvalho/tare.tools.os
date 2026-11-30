"""Validate relay/subscription_plans.json and print a search-assisted PR refresh checklist.

Subscription plan fees are public information maintained in version control so routing never depends on fragile
runtime HTML scraping. Run `--check` in CI/local checks or `--refresh-brief` when preparing a pricing update PR.
"""
from __future__ import annotations

import argparse
from datetime import date
import json
import math
from pathlib import Path
import sys

PLANS_PATH = Path(__file__).resolve().parents[2] / "relay" / "subscription_plans.json"
EXPECTED_SCHEMA = "tare.tools/subscription-plans/1"
MAX_AGE_DAYS = 90


def validate_plans(path: Path = PLANS_PATH, *, today: date | None = None) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for the versioned subscription plan fee table."""
    errors: list[str] = []
    warnings: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"cannot read {path}: {exc}"], warnings
    if not isinstance(data, dict):
        return ["root must be a JSON object"], warnings
    if data.get("schema") != EXPECTED_SCHEMA:
        errors.append(f"schema must be {EXPECTED_SCHEMA!r}")
    if data.get("currency") != "USD":
        errors.append("currency must be 'USD'")
    as_of = data.get("as_of")
    try:
        observed = date.fromisoformat(as_of) if isinstance(as_of, str) else None
    except ValueError:
        observed = None
    if observed is None:
        errors.append("as_of must be an ISO YYYY-MM-DD date")
    else:
        ref = date.today() if today is None else today
        age = (ref - observed).days
        if age > MAX_AGE_DAYS:
            warnings.append(f"subscription_plans.json is {age} days old (as_of={as_of}); refresh via search-assisted PR")
    accounts = data.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        errors.append("accounts must be a non-empty object")
        return errors, warnings
    for account, plans in accounts.items():
        if not isinstance(plans, dict) or not plans:
            errors.append(f"account {account!r} must map to a non-empty object of plans")
            continue
        seen_keys: set[str] = set()
        for plan_id, entry in plans.items():
            if not isinstance(entry, dict):
                errors.append(f"{account}.{plan_id}: entry must be an object")
                continue
            price = entry.get("monthly_usd")
            if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
                errors.append(f"{account}.{plan_id}: monthly_usd must be a positive finite number")
            for field in ("label", "source"):
                val = entry.get(field)
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{account}.{plan_id}: {field} must be a non-empty string")
            aliases = entry.get("aliases", [])
            if not isinstance(aliases, list) or not all(isinstance(a, str) and a.strip() for a in aliases):
                errors.append(f"{account}.{plan_id}: aliases must be a list of non-empty strings")
                aliases = []
            for key in [plan_id, *aliases]:
                norm = " ".join(key.strip().lower().split())
                if norm in seen_keys:
                    errors.append(f"{account}: duplicate plan/alias key {norm!r}")
                seen_keys.add(norm)
    return errors, warnings


def refresh_brief(path: Path = PLANS_PATH) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    lines = [
        f"Subscription plans refresh checklist (current as_of={data.get('as_of')}):",
        "Verify current individual monthly USD prices via web search (do not scrape vendor HTML at runtime) and update relay/subscription_plans.json in a PR:",
    ]
    for account, plans in (data.get("accounts") or {}).items():
        items = ", ".join(f"{pid} ({row.get('label')}: ${row.get('monthly_usd'):g}/mo)" for pid, row in plans.items())
        lines.append(f"- {account}: {items}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate or prepare a search-assisted refresh of relay/subscription_plans.json.")
    parser.add_argument("--check", action="store_true", help="validate schema, positive fees, unique aliases, and staleness")
    parser.add_argument("--refresh-brief", action="store_true", help="print the search-assisted PR refresh checklist")
    args = parser.parse_args(argv)
    if args.refresh_brief:
        print(refresh_brief())
        return 0
    errors, warnings = validate_plans()
    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)
    if errors:
        return 1
    print(f"OK: {PLANS_PATH.name} valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
