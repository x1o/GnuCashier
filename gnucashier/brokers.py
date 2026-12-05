"""Broker profiles: report format + book layout.

A `Broker` bundles a report parser (which report format to read) with the book
layout it maps into (sub-account paths, commission/coupon accounts, the
ISIN-checked subtree). The *format* lives in code (`PARSERS`); the *layout* is
per-user private data and is loaded from config (see gnucashier/config.py), so
no real account numbers or paths are hardcoded here.

To add a broker: write a parser in gnucashier/parsers/<name>.py returning a
`model.Report`, register it in `PARSERS`, and add a `[brokers.<name>]` section to
the config file.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .model import Report
from .parsers import alfa

CommodityKey = tuple[str, str]

# Report-format handlers, keyed by broker name (the code half of a broker).
PARSERS: dict[str, Callable[[str], Report]] = {
    "alfa": alfa.parse_report,
}


@dataclass
class Broker:
    name: str
    parse: Callable[[str], Report]                 # report file -> Report
    subaccounts: dict[tuple[str, str], str]        # (account, currency) -> base path
    broker_root: str                               # subtree whose securities need ISINs
    commission_account: str
    coupon_account: str = "Income:Coupons"         # coupons + accrued interest
    # Counter-accounts for deposits/withdrawals and for НДФЛ the broker settles.
    # Either is only posted to when the book doesn't already record the
    # operation; left unset, such a row is reported for booking by hand.
    transfer_account: str | None = None
    tax_account: str | None = None
    # Parent of the realized-P&L accounts; the leaf is the instrument category,
    # e.g. 'Income:Realised Gains:Bonds'. One signed account per category rather
    # than an income/expense pair: realized P&L is a single quantity that nets
    # over the period, and a loss is a contra-income, not a cost of living.
    realised_gains_account: str = "Income:Realised Gains"
    commodity_namespace: str = "MOEX"
    cash_leaf: str = "Cash"
    bond_fraction: int = 1          # bonds trade in whole units
    default_fraction: int = 1

    def subtree_base(self, account: str, currency: str) -> str:
        try:
            return self.subaccounts[(account, currency)]
        except KeyError:
            raise KeyError(
                f"[{self.name}] no sub-account mapping for {account!r}/{currency!r}. "
                f"Add it under [brokers.{self.name.lower()}] in your config."
            )
