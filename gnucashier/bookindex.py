"""Read-only views of a GnuCash book used by the planner to resolve instruments.

Two backends with the same query surface:
  * XmlBookIndex  - parses a .gnucash XML file, gzip-compressed (GnuCash's
                    default) or plain; works anywhere, no bindings needed.
  * the GnuCash-session backend lives in gnucashier/importer.py (Linux only).
"""
from __future__ import annotations

import gzip
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from .textutil import norm_name  # re-exported: callers import it from here

CommodityKey = tuple[str, str]  # (namespace, mnemonic)

_NS = {
    "gnc": "http://www.gnucash.org/XML/gnc",
    "act": "http://www.gnucash.org/XML/act",
    "cmdty": "http://www.gnucash.org/XML/cmdty",
    "trn": "http://www.gnucash.org/XML/trn",
    "split": "http://www.gnucash.org/XML/split",
    "ts": "http://www.gnucash.org/XML/ts",
}


@dataclass
class CommodityInfo:
    namespace: str
    mnemonic: str
    fullname: str
    xcode: str
    fraction: int


@dataclass
class Balance:
    """What an account holds now: units, book value, and when it last moved.

    `value` is the signed sum of split values, i.e. the cost basis of what is
    still held — the figure a disposal has to clear to leave the account truly
    empty. A `qty` of zero with a non-zero `value` is realized gain (negative)
    or loss (positive) that was never booked to an income account.

    Split values are denominated in their own transaction's currency, so the
    sum only means something when the account's history uses **one** currency;
    `currency` is None when it doesn't, and callers must not treat `value` as
    money in that case.
    """
    qty: Decimal = Decimal(0)
    value: Decimal = Decimal(0)
    last_dt: datetime | None = None
    currencies: set[str] = field(default_factory=set)

    @property
    def currency(self) -> str | None:
        return next(iter(self.currencies)) if len(self.currencies) == 1 else None


@dataclass
class Posting:
    """One split on a currency account: enough to recognise an entry made by hand.

    `others` are the account paths of the transaction's other splits, so a
    caller can tell a bare transfer or tax entry from a trade or coupon that
    happens to move the same amount on the same day.
    """
    date: date
    value: Decimal
    description: str
    others: tuple[str, ...]


class BookIndex:
    """In-memory index shared by both backends. Backends populate the maps."""

    def __init__(self):
        self._commodities: dict[CommodityKey, CommodityInfo] = {}
        self._by_isin: dict[str, CommodityKey] = {}
        self._by_name: dict[str, CommodityKey] = {}
        self._by_norm: dict[str, CommodityKey] = {}
        # account path -> (type, commodity_key or None for currency accounts)
        self._accounts: dict[str, tuple[str, CommodityKey | None]] = {}
        # account path -> Balance; only populated for security accounts, since
        # that is all the planner needs a cost basis for.
        self._balances: dict[str, Balance] = {}
        # account path -> splits on it; currency accounts only (see Posting).
        self._postings: dict[str, list[Posting]] = {}

    # ---- population ----
    def add_commodity(self, info: CommodityInfo):
        key = (info.namespace, info.mnemonic)
        self._commodities[key] = info
        if info.xcode:
            self._by_isin.setdefault(info.xcode, key)
        if info.fullname:
            self._by_name.setdefault(info.fullname, key)
            self._by_norm.setdefault(norm_name(info.fullname), key)
        self._by_name.setdefault(info.mnemonic, key)
        self._by_norm.setdefault(norm_name(info.mnemonic), key)

    def add_account(self, path: str, acct_type: str, commodity_key: CommodityKey | None):
        self._accounts[path] = (acct_type, commodity_key)

    def add_balance(self, path: str, balance: Balance):
        self._balances[path] = balance

    def add_posting(self, path: str, posting: Posting):
        self._postings.setdefault(path, []).append(posting)

    # ---- queries ----
    def commodity_by_isin(self, isin: str) -> CommodityKey | None:
        return self._by_isin.get(isin) if isin else None

    def commodity_by_name(self, name: str) -> CommodityKey | None:
        return self._by_name.get(name)

    def commodity_by_norm_name(self, name: str) -> CommodityKey | None:
        """Match ignoring case, punctuation, and Latin/Cyrillic homoglyphs."""
        return self._by_norm.get(norm_name(name))

    def commodity_has_xcode(self, key: CommodityKey) -> bool:
        info = self._commodities.get(key)
        return bool(info and info.xcode)

    def commodity(self, key: CommodityKey) -> CommodityInfo | None:
        return self._commodities.get(key)

    def security_commodity_keys_under(self, prefix: str) -> set[CommodityKey]:
        """Commodity keys held by security accounts under `prefix`."""
        p = prefix + ":"
        return {key for path, (_t, key) in self._accounts.items()
                if key and (path == prefix or path.startswith(p))}

    def account_exists(self, path: str) -> bool:
        return path in self._accounts

    def is_security_account(self, path: str) -> bool:
        """True for an account denominated in a security rather than a currency."""
        return bool(path in self._accounts and self._accounts[path][1])

    def postings(self, path: str) -> list[Posting]:
        """Splits on a currency account, in book order (empty if unknown)."""
        return self._postings.get(path, [])

    def balance(self, path: str) -> Balance:
        """Current units/book value of an account (zeroes if unknown)."""
        return self._balances.get(path, Balance())

    def closed_positions_under(self, prefix: str) -> list[tuple[str, Balance]]:
        """Security accounts under `prefix` holding nothing but still carrying value.

        That residual is realized gain/loss the import never booked: GnuCash
        values a security account as units × price, so at zero units it shows as
        empty and the amount silently never reaches the income statement.
        Mixed-currency accounts are included — check `Balance.currency` before
        reading anything into the figure.
        """
        p = prefix + ":"
        return sorted(
            (path, bal) for path, bal in self._balances.items()
            if path.startswith(p) and bal.qty == 0 and bal.value != 0
        )

    def find_security_account(self, base: str, commodity_key: CommodityKey) -> str | None:
        """First account under `base` holding `commodity_key` (any category)."""
        prefix = base + ":"
        for path, (_type, key) in sorted(self._accounts.items()):
            if key == commodity_key and path.startswith(prefix):
                return path
        return None


def _frac(text: str) -> Decimal:
    """GnuCash stores amounts as exact 'numerator/denominator' strings."""
    num, _, den = text.partition("/")
    return Decimal(num) / Decimal(den or 1)


def _parse_ts(text: str) -> datetime | None:
    """'2026-09-16 10:59:00 +0000' -> datetime (date part is all we need)."""
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _open_book(path: str):
    """Open a GnuCash XML book, transparently handling gzip compression."""
    with open(path, "rb") as f:
        gzipped = f.read(2) == b"\x1f\x8b"
    return gzip.open(path, "rb") if gzipped else open(path, "rb")


class XmlBookIndex(BookIndex):
    def __init__(self, gnucash_xml_path: str):
        super().__init__()
        with _open_book(gnucash_xml_path) as f:
            root = ET.parse(f).getroot()

        for c in root.iter("{http://www.gnucash.org/XML/gnc}commodity"):
            space = c.findtext("cmdty:space", "", _NS)
            if space in ("template", "ISO4217", "CURRENCY", ""):
                continue
            frac = c.findtext("cmdty:fraction", "1", _NS)
            self.add_commodity(CommodityInfo(
                namespace=space,
                mnemonic=c.findtext("cmdty:id", "", _NS),
                fullname=c.findtext("cmdty:name", "", _NS),
                xcode=c.findtext("cmdty:xcode", "", _NS),
                fraction=int(frac) if frac.isdigit() else 1,
            ))

        # Build paths from the account tree.
        raw = {}  # guid -> (name, type, parent, commodity_key)
        for a in root.iter("{http://www.gnucash.org/XML/gnc}account"):
            guid = a.findtext("act:id", "", _NS)
            if not guid:
                continue
            cm = a.find("act:commodity", _NS)
            key = None
            if cm is not None:
                space = cm.findtext("cmdty:space", "", _NS)
                if space not in ("CURRENCY", "", None):
                    key = (space, cm.findtext("cmdty:id", "", _NS))
            raw[guid] = (
                a.findtext("act:name", "", _NS),
                a.findtext("act:type", "", _NS),
                a.findtext("act:parent", None, _NS),
                key,
            )

        def path(guid):
            parts = []
            cur = guid
            while cur in raw:
                name, _t, parent, _k = raw[cur]
                if name and name != "Root Account":
                    parts.insert(0, name)
                cur = parent
            return ":".join(parts)

        paths = {}
        for guid, (_name, acct_type, _parent, key) in raw.items():
            p = path(guid)
            if p:
                paths[guid] = p
                self.add_account(p, acct_type, key)

        self._read_balances(root, raw, paths)
        self._read_postings(root, raw, paths)

    def _read_balances(self, root, raw, paths):
        """Sum splits per security account — the cost basis of what is held."""
        securities = {guid for guid, (_n, _t, _p, key) in raw.items() if key}
        acc: dict[str, Balance] = {}
        for t in root.iter("{http://www.gnucash.org/XML/gnc}transaction"):
            dt = currency = None
            for s in t.iter("{http://www.gnucash.org/XML/trn}split"):
                guid = s.findtext("split:account", "", _NS)
                if guid not in securities:
                    continue
                if dt is None:
                    dt = _parse_ts(t.findtext("trn:date-posted/ts:date", "", _NS))
                    currency = t.findtext("trn:currency/cmdty:id", "", _NS)
                bal = acc.setdefault(paths.get(guid, guid), Balance())
                bal.qty += _frac(s.findtext("split:quantity", "0/1", _NS))
                bal.value += _frac(s.findtext("split:value", "0/1", _NS))
                bal.currencies.add(currency)
                if dt and (bal.last_dt is None or dt > bal.last_dt):
                    bal.last_dt = dt
        for p, bal in acc.items():
            self.add_balance(p, bal)

    def _read_postings(self, root, raw, paths):
        """Every split on a currency account, with the rest of its transaction."""
        securities = {guid for guid, (_n, _t, _p, key) in raw.items() if key}
        for t in root.iter("{http://www.gnucash.org/XML/gnc}transaction"):
            dt = _parse_ts(t.findtext("trn:date-posted/ts:date", "", _NS))
            if dt is None:
                continue
            splits = [(s.findtext("split:account", "", _NS),
                       _frac(s.findtext("split:value", "0/1", _NS)))
                      for s in t.iter("{http://www.gnucash.org/XML/trn}split")]
            description = t.findtext("trn:description", "", _NS) or ""
            for i, (guid, value) in enumerate(splits):
                if guid in securities or guid not in paths:
                    continue
                others = tuple(paths.get(g, g) for j, (g, _v) in enumerate(splits) if j != i)
                self.add_posting(paths[guid], Posting(dt.date(), value, description, others))
