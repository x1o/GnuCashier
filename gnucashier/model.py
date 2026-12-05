"""Normalized model that every broker report parser produces.

Format-specific parsing lives in gnucashier/parsers/<broker>.py; the planner and
importer work only against these types, so adding a broker means writing a parser
that returns a `Report`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal


@dataclass
class Trade:
    trade_id: str          # exchange trade id (matches the cash-sheet legs)
    trade_dt: datetime     # trade date — used as the GnuCash posting date
    settle_dt: datetime
    isin: str
    asset: str             # broker's display name for the instrument
    qty: Decimal           # signed: + acquired (buy), - disposed (sell)
    price: Decimal         # as reported (% of par for bonds); informational
    amount: Decimal        # settlement amount incl. accrued interest, positive
    nkd: Decimal           # accrued coupon interest portion, always positive
    currency: str
    commission: Decimal    # always positive
    commission_currency: str

    @property
    def is_buy(self) -> bool:
        return self.qty > 0

    @property
    def principal(self) -> Decimal:
        """Clean amount without accrued interest."""
        return self.amount - self.nkd

    @property
    def unit_price(self) -> Decimal:
        """Currency per unit, derived from principal (robust to amortized bonds)."""
        return self.principal / abs(self.qty)


@dataclass
class Coupon:
    op_dt: datetime
    amount: Decimal        # positive; cash credited
    currency: str
    comment: str           # e.g. 'погашение купона <regcode> (облигации <issuer>) ...'
    subaccount: str


@dataclass
class Amortization:
    """Partial repayment of a bond's face value ('частичное погашение номинала').

    A return of capital, not income: cash is credited and the position's book
    value drops by the same amount, while the **quantity held is unchanged** —
    it is the per-unit face value that falls. Parsers resolve `isin`/`asset`
    from the report's own holdings snapshot; a row that can't be tied to exactly
    one holding is surfaced as an `UnknownCashOp` instead of being guessed at.
    """
    op_dt: datetime
    amount: Decimal        # positive; cash credited
    currency: str
    comment: str           # e.g. 'частичное погашение номинала <regcode> (облигации ...)'
    subaccount: str
    isin: str
    asset: str             # display name of the holding the ISIN belongs to
    regcode: str = ""      # issue registration code quoted in the comment
    qty: Decimal = Decimal(0)   # units held, when unambiguous — for the memo only


@dataclass
class Redemption:
    """Full repayment of a bond's face value at maturity ('полное погашение номинала').

    The issuer buys the whole position back at par, so unlike an `Amortization`
    this **does** move quantity: cash is credited and the holding goes to zero.
    Parsers resolve `isin`/`asset`/`qty` from the report's own holdings snapshot —
    a row that can't be tied to exactly one position the report shows going to
    zero is surfaced as an `UnknownCashOp` instead of being guessed at.
    """
    op_dt: datetime
    amount: Decimal        # positive; cash credited
    currency: str
    comment: str           # e.g. 'полное погашение номинала <regcode> (облигации ...)'
    subaccount: str
    isin: str
    asset: str             # display name of the holding the ISIN belongs to
    regcode: str = ""      # issue registration code quoted in the comment
    qty: Decimal = Decimal(0)   # units redeemed — the whole remaining position


@dataclass
class Transfer:
    """Money moved between the brokerage account and the outside world.

    Signed like the cash sheet: positive is a deposit, negative a withdrawal.
    The other side is usually a bank account the book already records, so the
    planner looks for an existing booking before creating one.
    """
    op_dt: datetime
    amount: Decimal
    currency: str
    comment: str           # e.g. 'из АО "Альфа-Банк"', 'Возврат средств по дог. № …'
    subaccount: str

    @property
    def is_deposit(self) -> bool:
        return self.amount > 0


@dataclass
class Tax:
    """Income tax (НДФЛ) the broker settled from the account, as tax agent.

    Signed like the cash sheet: negative is tax withheld, positive a refund.
    """
    op_dt: datetime
    amount: Decimal
    currency: str
    comment: str           # e.g. 'Погашение обязательств по НДФЛ за 2026 год. …'
    subaccount: str


@dataclass
class UnknownCashOp:
    """A cash-movement row we don't model yet (surfaced so nothing is dropped)."""
    op_dt: datetime
    name: str
    comment: str
    amount: Decimal
    subaccount: str
    note: str = ""         # why it stayed unhandled, when the parser knows


@dataclass
class Holding:
    """A position from the report's holdings snapshot (ISIN + display name)."""
    name: str
    isin: str
    start_qty: Decimal
    end_qty: Decimal

    @property
    def held_at_start(self) -> bool:
        return self.start_qty != 0


@dataclass
class Report:
    path: str
    account: str                       # sub-account identifier, e.g. '1234567'
    currency: str                      # dominant settlement currency, e.g. 'RUB'
    period: str
    trades: list[Trade] = field(default_factory=list)
    coupons: list[Coupon] = field(default_factory=list)
    amortizations: list[Amortization] = field(default_factory=list)
    redemptions: list[Redemption] = field(default_factory=list)
    transfers: list[Transfer] = field(default_factory=list)
    taxes: list[Tax] = field(default_factory=list)
    unknown_ops: list[UnknownCashOp] = field(default_factory=list)
    holdings: list[Holding] = field(default_factory=list)
    category_by_isin: dict[str, str] = field(default_factory=dict)
    # Control totals reported by the broker, for self-checking the import.
    total_cash_change: Decimal | None = None
    coupons_total: Decimal | None = None
    fees_total: Decimal | None = None
