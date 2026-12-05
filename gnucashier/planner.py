"""Turn parsed broker reports into a book-neutral import plan.

The plan (commodities/accounts to create and fully-formed transactions with
balanced splits) is executed by broker/importer.py against a live GnuCash
session. Kept free of the GnuCash bindings so it runs on the Mac.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from .bookindex import BookIndex, CommodityKey, Posting
from .brokers import Broker
from .model import Report, Trade, Coupon, Amortization, Redemption, Transfer, Tax

# How far apart the report's date and an entry already in the book may be and
# still be the same deposit, withdrawal or tax payment: a transfer booked from
# the bank side often lands a day or two off the broker's timestamp.
MATCH_DAYS = 3


def _qty(d: Decimal) -> str:
    """Render a quantity without trailing zeros ('196.000000' -> '196')."""
    return f"{d:f}".rstrip("0").rstrip(".") if "." in f"{d:f}" else f"{d:f}"


@dataclass
class CommoditySpec:
    namespace: str
    mnemonic: str
    fullname: str
    isin: str
    fraction: int


@dataclass
class AccountSpec:
    path: str
    acct_type: str                 # 'STOCK' | 'MUTUAL' | 'INCOME'
    commodity_key: CommodityKey | None   # None for currency-denominated accounts
    currency: str = ""             # used when commodity_key is None


@dataclass
class SplitSpec:
    account_path: str
    value: Decimal                 # in the transaction currency
    quantity: Decimal              # in the account's commodity (== value for cash)
    memo: str = ""


@dataclass
class TransactionSpec:
    date: datetime
    description: str
    num: str
    currency: str
    splits: list[SplitSpec]

    def imbalance(self) -> Decimal:
        return sum((s.value for s in self.splits), Decimal(0))


@dataclass
class PriceSpec:
    commodity_key: CommodityKey
    currency: str
    date: datetime
    price: Decimal                 # clean per-unit price in `currency`


@dataclass
class BookedOp:
    """Report activity the book already records, so it is not imported again."""
    account_path: str              # the brokerage cash account it moved
    date: datetime                 # as the report has it
    amount: Decimal                # signed, as it moved that account
    description: str               # the report's
    booked_as: str                 # the book entry it was matched to


@dataclass
class Plan:
    commodities: list[CommoditySpec] = field(default_factory=list)
    accounts: list[AccountSpec] = field(default_factory=list)
    transactions: list[TransactionSpec] = field(default_factory=list)
    prices: list[PriceSpec] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Report activity the plan deliberately leaves out (as opposed to `warnings`,
    # which flag things to review about what *is* being imported). Anything here
    # means the book will not reconcile to the broker's totals.
    skipped: list[str] = field(default_factory=list)
    # Deposits, withdrawals and tax payments found already booked (typically by
    # hand, from the bank side). They moved the broker's cash all the same, so
    # `validate` counts them; they are just not posted a second time.
    already_booked: list[BookedOp] = field(default_factory=list)


class _Planner:
    def __init__(self, idx: BookIndex, broker: Broker):
        self.idx = idx
        self.broker = broker
        self.plan = Plan()
        self._new_commodities: dict[CommodityKey, CommoditySpec] = {}
        self._new_accounts: dict[str, AccountSpec] = {}
        # latest trade price per commodity, so GnuCash can value the holding
        self._latest_price: dict[CommodityKey, tuple[datetime, Decimal, str]] = {}
        # running [units, book value, currency] per security account, seeded
        # from the book and updated as the plan is built — a disposal's cost
        # basis has to account for everything earlier in the same import, not
        # just what the book already had.
        self._positions: dict[str, list] = {}
        # (account path, posting index) of book entries already matched to a
        # report row, so two equal transfers can't both claim the same one.
        self._claimed: set[tuple[str, int]] = set()

    # ---- instrument resolution ----
    def _category(self, report: Report, trade: Trade) -> str:
        cat = report.category_by_isin.get(trade.isin)
        if cat in ("Bonds", "Funds", "Stocks"):
            return cat
        return "Bonds" if trade.nkd > 0 else "Stocks"

    def _resolve_commodity(self, isin: str, asset: str, category: str) -> CommodityKey:
        # ISIN backfill on existing commodities is a separate one-time step
        # (broker/backfill.py); here we only match and, if unknown, create.
        key = self.idx.commodity_by_isin(isin) or self.idx.commodity_by_name(asset)
        if key:
            return key
        # brand new
        key = (self.broker.commodity_namespace, asset)
        if key not in self._new_commodities:
            spec = CommoditySpec(
                namespace=self.broker.commodity_namespace,
                mnemonic=asset,
                fullname=asset,
                isin=isin,
                fraction=(self.broker.bond_fraction if category == "Bonds"
                          else self.broker.default_fraction),
            )
            self._new_commodities[key] = spec
            self.plan.commodities.append(spec)
        return key

    def _held_start_qty(self, report: Report, isin: str) -> Decimal:
        for h in report.holdings:
            if h.isin == isin:
                return h.start_qty
        return Decimal(0)

    def _resolve_security_account(self, base: str, category: str, key: CommodityKey,
                                  report: Report, trade: Trade) -> str:
        existing = self.idx.find_security_account(base, key)
        if existing:
            return existing
        # already planned in this run?
        for path, spec in self._new_accounts.items():
            if spec.commodity_key == key and path.startswith(base + ":"):
                return path
        path = f"{base}:{category}:{key[1]}"
        acct_type = "MUTUAL" if category == "Funds" else "STOCK"
        spec = AccountSpec(path, acct_type, key)
        self._new_accounts[path] = spec
        self.plan.accounts.append(spec)
        # A position held at the start of the period landing in a brand-new account
        # means only this period's activity posts here (no opening balance) — the
        # instrument is probably already held under a different account/commodity.
        held = self._held_start_qty(report, trade.isin)
        if held:
            qty = _qty(held)
            self.plan.warnings.append(
                f"[{report.account}] new account for a position held at period start "
                f"(start qty {qty}): {trade.asset} — reconcile: you likely already "
                f"hold it under a different account/commodity, or its opening balance "
                f"is missing."
            )
        return path

    def _existing_security_account(self, base: str, isin: str, asset: str) -> str | None:
        """Find the account already holding this instrument — never create one.

        Used for corporate actions on an existing position: booking one against
        an account we'd have to invent says nothing useful (there'd be no
        position to adjust), so the caller reports it instead.
        """
        key = self.idx.commodity_by_isin(isin) or self.idx.commodity_by_name(asset)
        if key is None:
            return None
        existing = self.idx.find_security_account(base, key)
        if existing:
            return existing
        for path, spec in self._new_accounts.items():
            if spec.commodity_key == key and path.startswith(base + ":"):
                return path
        return None

    # ---- positions and realized P&L ----
    def _position(self, path: str) -> list:
        """Mutable [units, book value, value's currency or None if mixed]."""
        if path not in self._positions:
            bal = self.idx.balance(path)
            self._positions[path] = [bal.qty, bal.value, bal.currency]
        return self._positions[path]

    def _gains_account(self, category: str, currency: str) -> str:
        """The realized-P&L account for an instrument category, created if new."""
        path = f"{self.broker.realised_gains_account}:{category}"
        if not self.idx.account_exists(path) and path not in self._new_accounts:
            spec = AccountSpec(path, "INCOME", None, currency)
            self._new_accounts[path] = spec
            self.plan.accounts.append(spec)
        return path

    def _pl_split(self, category: str, currency: str, amount: Decimal,
                  asset: str) -> SplitSpec:
        """Realized-P&L split; `amount` is basis − proceeds (positive == loss).

        Income accounts are credited with negative values, so a gain (proceeds
        above basis) naturally lands as a credit and a loss as a debit against
        the same account.
        """
        acct = self._gains_account(category, currency)
        label = "loss" if amount > 0 else "gain"
        return SplitSpec(acct, value=amount, quantity=amount,
                         memo=f"Realized {label} {asset}")

    def _closing_disposal(self, sec_acct: str, units: Decimal,
                          currency: str) -> tuple[Decimal | None, str]:
        """(cost basis, reason it was refused) for a position-emptying disposal.

        Realized P&L is only booked when the whole position goes — then the
        basis is exactly what the account still carries, with no cost-flow
        assumption (average vs FIFO) to get wrong. A partial sale keeps the
        current behaviour of taking proceeds out, which parks that slice of the
        P&L in the account until the position finally closes and this picks it
        up in full.

        A non-empty reason means this *was* a closing disposal whose basis
        couldn't be trusted — the caller should say so rather than stay quiet.
        """
        held, value, cur = self._position(sec_acct)
        if held <= 0 or units != held:
            return None, ""
        if cur is None and value != 0:
            return None, ("its history mixes currencies, so the summed book "
                          "value isn't a cost basis")
        if cur is not None and cur != currency:
            return None, f"its cost basis is in {cur}, not {currency}"
        return value, ""

    def _require_account(self, path: str):
        if not self.idx.account_exists(path) and path not in self._new_accounts:
            self.plan.warnings.append(
                f"Target account does not exist and must be created manually: {path}"
            )

    # ---- transactions ----
    def _trade_txn(self, report: Report, trade: Trade) -> TransactionSpec:
        base = self.broker.subtree_base(report.account, trade.currency)
        category = self._category(report, trade)
        key = self._resolve_commodity(trade.isin, trade.asset, category)
        sec_acct = self._resolve_security_account(base, category, key, report, trade)
        cash_acct = f"{base}:{self.broker.cash_leaf}"
        self._require_account(cash_acct)

        # Record the clean per-unit price so GnuCash can value the holding
        # (it prices portfolios from the price DB, which the report doesn't fill).
        prev = self._latest_price.get(key)
        if prev is None or trade.trade_dt >= prev[0]:
            self._latest_price[key] = (trade.trade_dt, trade.unit_price, trade.currency)

        sign = Decimal(1) if trade.is_buy else Decimal(-1)
        principal, nkd, comm = trade.principal, trade.nkd, trade.commission

        # A sell of the entire position releases the book's cost basis instead
        # of the proceeds, and the difference is realized P&L.
        basis, refused = ((None, "") if trade.is_buy else
                          self._closing_disposal(sec_acct, -trade.qty, trade.currency))
        sec_value = sign * principal if basis is None else -basis
        held = self._position(sec_acct)[0]
        if refused:
            self.plan.warnings.append(
                f"[{report.account}] {trade.asset}: position closed but no realized "
                f"P&L booked — {refused}. The proceeds go out instead; book the "
                f"gain/loss by hand."
            )
        elif not trade.is_buy and -trade.qty > held:
            self.plan.warnings.append(
                f"[{report.account}] {trade.asset}: selling {_qty(-trade.qty)} units "
                f"but the book holds {_qty(held)} — the position will go negative. "
                f"An earlier buy is probably missing or sits under another account."
            )

        splits = [
            SplitSpec(sec_acct, value=sec_value, quantity=trade.qty,
                      memo=f"{trade.trade_id} @ {trade.price}"),
            SplitSpec(cash_acct, value=-(sign * (principal + nkd)) - comm,
                      quantity=-(sign * (principal + nkd)) - comm, memo=trade.trade_id),
        ]
        if basis is not None and basis != principal:
            splits.append(self._pl_split(category, trade.currency,
                                         basis - principal, trade.asset))
        if comm > 0:
            self._require_account(self.broker.commission_account)
            splits.append(SplitSpec(self.broker.commission_account, value=comm, quantity=comm,
                                    memo=f"Commission {trade.asset}"))
        if nkd > 0:
            self._require_account(self.broker.coupon_account)
            splits.append(SplitSpec(self.broker.coupon_account, value=sign * nkd,
                                    quantity=sign * nkd, memo=f"НКД {trade.asset}"))

        pos = self._position(sec_acct)
        pos[0] += trade.qty
        pos[1] += sec_value

        action = "Buy" if trade.is_buy else "Sell"
        desc = f"{action} {abs(trade.qty):f} {trade.asset}".replace(".000000", "")
        return TransactionSpec(
            date=trade.trade_dt, description=desc, num=trade.trade_id,
            currency=trade.currency, splits=splits,
        )

    def _coupon_txn(self, report: Report, coupon: Coupon) -> TransactionSpec:
        base = self.broker.subtree_base(report.account, coupon.currency)
        cash_acct = f"{base}:{self.broker.cash_leaf}"
        self._require_account(cash_acct)
        self._require_account(self.broker.coupon_account)
        return TransactionSpec(
            date=coupon.op_dt,
            description=coupon.comment,
            num="",
            currency=coupon.currency,
            splits=[
                SplitSpec(cash_acct, value=coupon.amount, quantity=coupon.amount),
                SplitSpec(self.broker.coupon_account, value=-coupon.amount,
                          quantity=-coupon.amount),
            ],
        )

    def _amortization_txn(self, report: Report,
                          amort: Amortization) -> TransactionSpec | None:
        """Return of capital: cash up, book value down, quantity unchanged.

        A partial repayment of face value is not income — it hands back part of
        the principal, so it reduces the cost basis of the position rather than
        touching any income account. The security split therefore carries value
        but **zero quantity**: the holder still owns the same number of units,
        each now worth less.
        """
        base = self.broker.subtree_base(report.account, amort.currency)
        sec_acct = self._existing_security_account(base, amort.isin, amort.asset)
        if sec_acct is None:
            self.plan.skipped.append(
                f"[{report.account}] amortization {amort.op_dt.date()} {amort.amount:.2f} "
                f"{amort.currency} for {amort.asset} [{amort.isin}]: no account under "
                f"{base} holds it. Add the position, then re-import."
            )
            return None
        cash_acct = f"{base}:{self.broker.cash_leaf}"
        self._require_account(cash_acct)

        memo = f"Return of capital {amort.regcode}".strip()
        if amort.qty:
            memo += f" ({amort.amount / amort.qty:.2f} × {_qty(amort.qty)})"
        # The price DB still holds the pre-amortization quote, which now
        # overstates the position by roughly the repaid amount until refreshed.
        self.plan.warnings.append(
            f"[{report.account}] {amort.asset}: face value amortized by "
            f"{amort.amount:.2f} {amort.currency} — refresh its price "
            f"(Finance::Quote) so the holding isn't overvalued."
        )
        # Basis drops with no change in units, so a later disposal of this
        # position must measure its gain against the reduced figure.
        self._position(sec_acct)[1] -= amort.amount
        return TransactionSpec(
            date=amort.op_dt,
            description=amort.comment,
            num="",
            currency=amort.currency,
            splits=[
                SplitSpec(cash_acct, value=amort.amount, quantity=amort.amount,
                          memo=memo),
                SplitSpec(sec_acct, value=-amort.amount, quantity=Decimal(0),
                          memo=memo),
            ],
        )

    def _redemption_txn(self, report: Report,
                        red: Redemption) -> TransactionSpec | None:
        """Maturity: the issuer buys the whole position back at par.

        Economically a sell at face value, so it is booked like one — the
        security split carries both the value and the **full quantity**, taking
        the holding to zero, and the spread between par and the book's cost
        basis is realized P&L.
        """
        base = self.broker.subtree_base(report.account, red.currency)
        sec_acct = self._existing_security_account(base, red.isin, red.asset)
        if sec_acct is None:
            self.plan.skipped.append(
                f"[{report.account}] redemption {red.op_dt.date()} {red.amount:.2f} "
                f"{red.currency} for {red.asset} [{red.isin}]: no account under "
                f"{base} holds it. Add the position, then re-import."
            )
            return None
        cash_acct = f"{base}:{self.broker.cash_leaf}"
        self._require_account(cash_acct)

        memo = f"Redemption at maturity {red.regcode}".strip()
        if red.qty:
            memo += f" ({red.amount / red.qty:.2f} × {_qty(red.qty)})"

        basis, refused = self._closing_disposal(sec_acct, red.qty, red.currency)
        splits = [
            SplitSpec(cash_acct, value=red.amount, quantity=red.amount, memo=memo),
            SplitSpec(sec_acct, value=-(red.amount if basis is None else basis),
                      quantity=-red.qty, memo=memo),
        ]
        if basis is None:
            # Either the book doesn't hold what the report says was redeemed
            # (position split across accounts, never imported, already closed)
            # or its basis isn't usable — take the proceeds out and say so
            # rather than invent a figure.
            why = refused or (f"the book holds "
                              f"{_qty(self._position(sec_acct)[0])} of the "
                              f"{_qty(red.qty)} units redeemed")
            self.plan.warnings.append(
                f"[{report.account}] {red.asset}: redeemed at maturity but no "
                f"realized P&L booked — {why}. Reconcile the position by hand."
            )
        elif basis != red.amount:
            category = report.category_by_isin.get(red.isin, "Bonds")
            splits.append(self._pl_split(category, red.currency,
                                         basis - red.amount, red.asset))

        pos = self._position(sec_acct)
        pos[0] -= red.qty
        pos[1] -= red.amount if basis is None else basis

        return TransactionSpec(
            date=red.op_dt,
            description=red.comment,
            num="",
            currency=red.currency,
            splits=splits,
        )

    def _find_booking(self, cash_acct: str, op_dt: datetime,
                      amount: Decimal) -> Posting | None:
        """Claim the book entry that already records this cash movement, if any.

        Same account, exact amount, within MATCH_DAYS — the closest such entry
        wins. Entries touching a security or the coupon account are passed
        over: those are trades, repayments or coupons, never a transfer or a
        tax payment that merely matches one in size.
        """
        best: tuple[int, int, Posting] | None = None
        for i, p in enumerate(self.idx.postings(cash_acct)):
            if p.value != amount or (cash_acct, i) in self._claimed:
                continue
            gap = abs((p.date - op_dt.date()).days)
            if gap > MATCH_DAYS:
                continue
            if any(self.idx.is_security_account(o) or o == self.broker.coupon_account
                   for o in p.others):
                continue
            if best is None or gap < best[0]:
                best = (gap, i, p)
        if best is None:
            return None
        self._claimed.add((cash_acct, best[1]))
        return best[2]

    def _cash_op_txn(self, report: Report, op: Transfer | Tax, what: str,
                     counter: str | None, setting: str) -> TransactionSpec | None:
        """A cash-only operation: matched to the book, posted, or reported.

        The other side of a deposit or withdrawal is a bank account the book
        usually records already (booked by hand or imported from the bank), so
        an existing entry is matched first and posting a second copy is the
        fallback — and only when the config names the account to post against.
        """
        base = self.broker.subtree_base(report.account, op.currency)
        cash_acct = f"{base}:{self.broker.cash_leaf}"
        hit = self._find_booking(cash_acct, op.op_dt, op.amount)
        if hit is not None:
            label = f" {hit.description!r}" if hit.description else ""
            self.plan.already_booked.append(BookedOp(
                account_path=cash_acct, date=op.op_dt, amount=op.amount,
                description=f"{what}: {op.comment}",
                booked_as=f"{hit.date}{label} ↔ {', '.join(hit.others)}",
            ))
            return None
        if counter is None:
            self.plan.skipped.append(
                f"[{report.account}] {what} {op.op_dt.date()} {op.amount:.2f} "
                f"{op.currency} {op.comment!r}: not in the book. Book it by hand, "
                f"or set {setting} in the config to have it imported."
            )
            return None
        self._require_account(cash_acct)
        self._require_account(counter)
        return TransactionSpec(
            date=op.op_dt,
            description=op.comment,
            num="",
            currency=op.currency,
            splits=[
                SplitSpec(cash_acct, value=op.amount, quantity=op.amount, memo=what),
                SplitSpec(counter, value=-op.amount, quantity=-op.amount, memo=what),
            ],
        )

    def _transfer_txn(self, report: Report, t: Transfer) -> TransactionSpec | None:
        return self._cash_op_txn(report, t, "deposit" if t.is_deposit else "withdrawal",
                                 self.broker.transfer_account, "transfer_account")

    def _tax_txn(self, report: Report, t: Tax) -> TransactionSpec | None:
        return self._cash_op_txn(report, t, "НДФЛ" if t.amount < 0 else "НДФЛ refund",
                                 self.broker.tax_account, "tax_account")

    def _report_txns(self, report: Report):
        """Every transaction a report yields, in the order the events happened."""
        events = (
            [(t.trade_dt, self._trade_txn, t) for t in report.trades]
            + [(c.op_dt, self._coupon_txn, c) for c in report.coupons]
            + [(a.op_dt, self._amortization_txn, a) for a in report.amortizations]
            + [(r.op_dt, self._redemption_txn, r) for r in report.redemptions]
            + [(t.op_dt, self._transfer_txn, t) for t in report.transfers]
            + [(t.op_dt, self._tax_txn, t) for t in report.taxes]
        )
        events.sort(key=lambda e: e[0])
        for _dt, build, item in events:
            txn = build(report, item)
            if txn is None:          # reported in plan.skipped by the builder
                continue
            if txn.imbalance() != 0:
                self.plan.warnings.append(
                    f"[{report.account}] {txn.description!r} unbalanced by "
                    f"{txn.imbalance()}"
                )
            yield txn

    def run(self, reports: list[Report]) -> Plan:
        for report in reports:
            for u in report.unknown_ops:
                why = f" [{u.note}]" if u.note else ""
                self.plan.warnings.append(
                    f"[{report.account}] unhandled cash operation {u.op_dt.date()} "
                    f"{u.name!r} {u.comment!r} {u.amount} — NOT imported{why}"
                )
            # Chronological, because each event shifts the position a later
            # disposal measures its cost basis against: an amortization that
            # precedes a sale must already have reduced the basis when the sale
            # is planned.
            for txn in self._report_txns(report):
                self.plan.transactions.append(txn)
        self.plan.prices = [PriceSpec(key, cur, dt, price)
                            for key, (dt, price, cur) in self._latest_price.items()]
        return self.plan


def build_plan(reports: list[Report], idx: BookIndex, broker: Broker) -> Plan:
    return _Planner(idx, broker).run(reports)
