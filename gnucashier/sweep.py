"""One-time sweep of unbooked realized P&L on already-closed positions.

Before the importer booked realized gains, a disposal took the *proceeds* out of
the security account rather than the cost basis. The difference stayed behind:
every fully-sold position is left at zero units but non-zero value, and because
GnuCash values a security account as units × price, that residual shows as an
empty account and never reaches the income statement.

This posts one correcting transaction per such account, moving the residual to
the realized-P&L account for its category and leaving the position truly empty.

    gnucashier sweep-gains [--broker <name>] <book.gnucash>
"""
from __future__ import annotations

from decimal import Decimal


def _category_of(path: str) -> str:
    """'…:RUB 123:Bonds:Some Bond' -> 'Bonds' (the sub-account it sits under)."""
    parts = path.split(":")
    return parts[-2] if len(parts) >= 2 else "Other"


def run(book_file: str, broker, confirm: bool = True):
    from gnucash import Session, SessionOpenMode, Account, Transaction, Split
    from gnucash.gnucash_core_c import ACCT_TYPE_INCOME

    from .importer import _balance_of, _num

    session = Session(book_file, SessionOpenMode.SESSION_NORMAL_OPEN)
    try:
        book = session.book
        root = book.get_root_account()

        def by_path(path):
            acc = root
            for part in path.split(":"):
                acc = acc.lookup_by_name(part)
                if acc is None:
                    return None
            return acc

        def path_of(acc):
            parts, cur = [], acc
            while cur:
                name = cur.GetName()
                if name and name != "Root Account":
                    parts.insert(0, name)
                cur = cur.get_parent()
            return ":".join(parts)

        def currency_of(acc):
            """Nearest currency-denominated ancestor — the transaction currency."""
            cur = acc.get_parent()
            while cur:
                cm = cur.GetCommodity()
                if cm is not None and cm.get_namespace() == "CURRENCY":
                    return cm
                cur = cur.get_parent()
            return book.get_table().lookup("CURRENCY", "RUB")

        # Collect closed positions straight from the session, so the figures are
        # the book's own rather than a re-parse of the file.
        planned, mixed = [], []
        prefix = broker.broker_root + ":"

        def walk(acc):
            cm = acc.GetCommodity()
            path = path_of(acc)
            if (cm is not None and cm.get_namespace() != "CURRENCY"
                    and path.startswith(prefix)):
                bal = _balance_of(acc)
                if bal.qty == 0 and bal.value != 0:
                    # Split values are in their own transaction's currency, so
                    # a position bought in one and sold in another has a residual
                    # that is a sum of unlike units — not a P&L figure. Booking
                    # it would be inventing an FX rate.
                    (planned if bal.currency else mixed).append((acc, path, bal))
            for child in acc.get_children():
                walk(child)

        walk(root)
        planned.sort(key=lambda p: p[1])
        mixed.sort(key=lambda p: p[1])

        print("=" * 78)
        print(f"Unbooked realized P&L on closed positions ({broker.name}) — "
              f"{len(planned)} account(s)")
        print("=" * 78)
        if mixed:
            print(f"\n⛔ Skipped — mixed-currency history, book these by hand "
                  f"({len(mixed)}):")
            for _acc, path, bal in mixed:
                rel = path[len(prefix):] if path.startswith(prefix) else path
                print(f"  {rel}  [{', '.join(sorted(bal.currencies))}]")
            print()
        if not planned:
            print("Nothing to sweep — every closed position is already clean.")
            return
        total = Decimal(0)
        by_dest: dict[str, Decimal] = {}
        for _acc, path, bal in planned:
            # Residual is basis − proceeds: positive means the proceeds fell
            # short of the basis, i.e. a loss.
            kind = "loss" if bal.value > 0 else "gain"
            total += -bal.value
            dest = f"{broker.realised_gains_account}:{_category_of(path)}"
            by_dest[dest] = by_dest.get(dest, Decimal(0)) - bal.value
            # Relative to the broker root, so the two sub-accounts that hold the
            # same bond under different brokerage accounts stay distinguishable.
            rel = path[len(prefix):] if path.startswith(prefix) else path
            print(f"  {bal.last_dt.date()}  {kind:4} {abs(bal.value):>12,.2f}  {rel}")
        print(f"\n  net realized P&L to book: {total:>12,.2f}")
        for dest, amount in sorted(by_dest.items()):
            print(f"    → {dest:44} {amount:>12,.2f}")

        if confirm:
            print("\nPost these corrections? (yes/no): ", end="")
            if input().strip().lower() not in ("yes", "y"):
                print("Cancelled.")
                return

        table = book.get_table()
        created, posted = set(), 0
        for acc, path, bal in planned:
            gains_path = f"{broker.realised_gains_account}:{_category_of(path)}"
            gains = by_path(gains_path)
            if gains is None:
                parent_path, _, leaf = gains_path.rpartition(":")
                parent = by_path(parent_path)
                if parent is None:
                    raise RuntimeError(
                        f"{parent_path} does not exist — create it, then re-run.")
                gains = Account(book)
                gains.SetName(leaf)
                gains.SetType(ACCT_TYPE_INCOME)
                gains.SetCommodity(table.lookup("CURRENCY", bal.currency))
                parent.append_child(gains)
                created.add(gains_path)
                print(f"  ✓ created {gains_path} ({bal.currency})")

            # Posting a RUB residual into, say, a EUR income account would need
            # an FX rate this has no business inventing.
            dest_currency = gains.GetCommodity().get_mnemonic()
            if dest_currency != bal.currency:
                print(f"  ⚠ skipped {path.split(':')[-1]}: residual is "
                      f"{bal.currency} but {gains_path} is {dest_currency}")
                continue

            currency = table.lookup("CURRENCY", bal.currency) or currency_of(acc)
            frac = currency.get_fraction()
            d = bal.last_dt
            kind = "loss" if bal.value > 0 else "gain"
            trans = Transaction(book)
            trans.BeginEdit()
            trans.SetCurrency(currency)
            trans.SetDescription(f"Realized {kind} on {acc.GetName()} (closed position)")
            trans.SetDate(d.day, d.month, d.year)
            for target, value in ((acc, -bal.value), (gains, bal.value)):
                split = Split(book)
                split.SetParent(trans)
                split.SetAccount(target)
                split.SetValue(_num(value, frac))
                # Zero units: the position is already empty, only value moves.
                split.SetAmount(_num(value if target is gains else Decimal(0),
                                     target.GetCommodity().get_fraction()))
                split.SetMemo("Unbooked realized P&L swept from the security account")
            trans.CommitEdit()
            posted += 1

        print(f"\n✓ Posted {posted} correcting transaction(s)"
              + (f", created {len(created)} account(s)" if created else ""))
        print("Saving book...")
        session.save()
        print("✓ Saved")
    finally:
        session.end()
        session.destroy()
