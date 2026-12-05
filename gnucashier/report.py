"""Human-readable dry-run rendering of an import plan (no GnuCash bindings)."""
from __future__ import annotations

from .model import Report
from .planner import Plan


def format_dry_run(reports: list[Report], plan: Plan,
                   isin_fillable=(), isin_unfillable=(), broker_name: str = "Broker") -> str:
    lines = []
    add = lines.append
    add("=" * 70)
    add("DRY RUN - Broker report import")
    add("=" * 70)
    for r in reports:
        add(f"  {r.path}")
        counts = f"{len(r.trades)} trades, {len(r.coupons)} coupons"
        if r.amortizations:
            counts += f", {len(r.amortizations)} amortizations"
        if r.redemptions:
            counts += f", {len(r.redemptions)} redemptions"
        if r.transfers:
            counts += f", {len(r.transfers)} deposits/withdrawals"
        if r.taxes:
            counts += f", {len(r.taxes)} tax payments"
        add(f"    account {r.account}  period {r.period}  {counts}")
    add("")

    if plan.commodities:
        add(f"Commodities to create ({len(plan.commodities)}):")
        for c in plan.commodities:
            add(f"  • {c.namespace}:{c.mnemonic}  [ISIN {c.isin}, fraction {c.fraction}]")
        add("")
    if plan.accounts:
        add(f"Accounts to create ({len(plan.accounts)}):")
        for a in plan.accounts:
            add(f"  • [{a.acct_type}] {a.path}")
        add("")
    if isin_fillable:
        add(f"⛔ {broker_name} commodities missing ISINs — fillable from these reports "
            f"({len(isin_fillable)}):")
        for key, name, isin in isin_fillable:
            add(f"  • {key[0]}:{name}  ← {isin}")
        add("  Run `python -m broker.backfill` before importing (prevents duplicates).")
        add("")
    if isin_unfillable:
        add(f"{broker_name} commodities missing ISINs — not in these reports "
            f"({len(isin_unfillable)}):")
        for key, name, _isin in isin_unfillable:
            add(f"  • {key[0]}:{name}")
        add("")
    if plan.skipped:
        add(f"⛔ Report activity NOT imported ({len(plan.skipped)}) — "
            f"the book will not reconcile to the broker's totals:")
        for s in plan.skipped:
            add(f"  • {s}")
        add("")
    if plan.already_booked:
        add(f"Already in the book — not imported again ({len(plan.already_booked)}):")
        for b in plan.already_booked:
            add(f"  • {b.date.date()} {b.amount:.2f} {b.description}")
            add(f"      matches {b.booked_as}")
        add("")
    if plan.warnings:
        add(f"⚠ Warnings ({len(plan.warnings)}):")
        for w in plan.warnings:
            add(f"  • {w}")
        add("")

    add("=" * 70)
    add("SUMMARY")
    add("=" * 70)
    add(f"Commodities to create:      {len(plan.commodities)}")
    add(f"Accounts to create:         {len(plan.accounts)}")
    add(f"Transactions to import:     {len(plan.transactions)}")
    add(f"Prices to add:              {len(plan.prices)}")
    add(f"Commodities w/o ISIN:       {len(isin_fillable)} fillable, {len(isin_unfillable)} other")
    add(f"Already in the book:        {len(plan.already_booked)}")
    add(f"Not imported:               {len(plan.skipped)}")
    add(f"Warnings:                   {len(plan.warnings)}")
    add("")
    return "\n".join(lines)
