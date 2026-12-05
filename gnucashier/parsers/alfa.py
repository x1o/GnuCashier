"""Parse Alfa-Bank / MOEX broker XLS reports into the normalized model.

Pure Python (calamine only) so it can be developed and tested without the
GnuCash bindings. Returns a `gnucashier.model.Report`.
"""
from __future__ import annotations

import re
from datetime import datetime, date
from decimal import Decimal, InvalidOperation

import python_calamine as pc

from ..model import (Trade, Coupon, Amortization, Redemption, Transfer, Tax,
                     UnknownCashOp, Holding, Report)
from ..textutil import norm_name

# Sheet names (note the leading space on the cash-movement sheet).
SHEET_TRADES = "Завершенные сделки"
SHEET_CASH = " Движение ДС"
SHEET_POSITIONS = "Динамика позиций"

ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")

# 'частичное погашение номинала 4B02-18-36442-R-001P (облигации ООО "X") д.ф.15.07.26'
# Partial and full repayments are deliberately separate: a partial one leaves the
# unit count alone (only the per-unit face falls) while a full one at maturity
# disposes of the whole position, so conflating them would leave phantom units.
# Anything else stays an UnknownCashOp and is reported rather than guessed at.
AMORTIZATION_RE = re.compile(
    r"^частичное\s+погашение\s+номинала\s+(?P<regcode>\S+)\s*\((?P<issuer>[^)]*)\)")
REDEMPTION_RE = re.compile(
    r"^полное\s+погашение\s+номинала\s+(?P<regcode>\S+)\s*\((?P<issuer>[^)]*)\)")

# Money in from a bank ('из АО "Альфа-Банк"') and back out to the client
# ('Возврат средств по дог. № 9849953 от 05.06.2025. …'). Each is accepted only
# with the sign it must carry, so a row that reads like one but moves cash the
# other way stays an UnknownCashOp rather than being booked backwards.
DEPOSIT_RE = re.compile(r"^из\s")
WITHDRAWAL_RE = re.compile(r"^Возврат\s+средств\b")

# Dropped when comparing the issuer in a comment against a holding's name: the
# comment says 'облигации ООО "Балтийский лизинг"', the holding is spelled
# 'Балтийский лизинг ООО БО-П18'.
_ISSUER_NOISE = {"ОБЛИГАЦИИ", "ООО", "ОАО", "ПАО", "ЗАО", "АО", "АКБ", "БАНК", "КОМПАНИЯ"}

# Trades-sheet field -> prefix of its (normalized) header label. Columns are
# located from the header row, never by position: Alfa drops the 'В т.ч. НКД'
# column when a period has no bond trades, shifting every column after it.
_TRADE_COLUMNS = {
    "trade_id": "№ сделки",
    "trade_dt": "дата заключен",
    "settle_dt": "дата расчетов",
    "isin": "isin",
    "asset": "актив",
    "qty": "количество актива",
    "price": "цена",
    "amount": "сумма сделки",
    "nkd": "в т.ч. нкд",
    "currency": "валюта расчетов",
    "commission": "комиссия банка",
    "commission_currency": "валюта комиссии",
}
_OPTIONAL_TRADE_COLUMNS = {"nkd"}
_SUPERSCRIPTS = str.maketrans("", "", "⁰¹²³⁴⁵⁶⁷⁸⁹")

# Position-dynamics section header -> book category (sub-account leaf).
CATEGORY_BY_SECTION = {
    "Облигации": "Bonds",
    "Акции": "Stocks",
    "Прочее": "Funds",
    "Валюта": "Currency",
}


def _dec(value) -> Decimal:
    """Exact Decimal from a calamine cell (float/int/str), via shortest repr."""
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"not a number: {value!r}") from None


def _parse_dt(value) -> datetime:
    """Parse a trade cell like '02.06.2026\\n 10:51:31' or a datetime."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = " ".join(str(value).split())  # collapse newlines / repeated spaces
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"unrecognized datetime: {value!r}")


def _cell(row, i):
    return row[i] if i < len(row) else ""


def _rows(wb, sheet):
    return wb.get_sheet_by_name(sheet).to_python(skip_empty_area=False)


def _find_account_and_period(wb) -> tuple[str, str]:
    """Read '№ <account> от ...' and the reporting period from any sheet header."""
    account, period = "", ""
    for row in _rows(wb, SHEET_TRADES):
        for cell in row:
            text = str(cell)
            m = re.search(r"№\s*(\d{6,})", text)
            if m and not account:
                account = m.group(1)
            m = re.search(r"\d{2}\.\d{2}\.\d{4}\s*-\s*\d{2}\.\d{2}\.\d{4}", text)
            if m and not period:
                period = m.group(0)
        if account and period:
            break
    return account, period


def _parse_categories(wb) -> dict[str, str]:
    """Map ISIN -> book category from the position-dynamics sheet."""
    out: dict[str, str] = {}
    section = None
    for row in _rows(wb, SHEET_POSITIONS):
        label = str(_cell(row, 2)).strip()
        if label in CATEGORY_BY_SECTION:
            section = CATEGORY_BY_SECTION[label]
        for cell in row:
            text = str(cell).strip()
            if ISIN_RE.match(text) and section:
                out[text] = section
    return out


def _parse_holdings(wb) -> list[Holding]:
    """Positions from the position-dynamics sheet.

    Each instrument spans two rows: name + quantities, then a row with the ISIN.
    Currency rows have no ISIN row and are naturally skipped.
    """
    out: list[Holding] = []
    pending = None
    for row in _rows(wb, SHEET_POSITIONS):
        name = str(_cell(row, 6)).strip()
        if ISIN_RE.match(name) and pending is not None:
            out.append(Holding(pending[0], name, _dec(pending[1]), _dec(pending[2])))
            pending = None
        elif name and isinstance(_cell(row, 12), (int, float)):
            pending = (name, _cell(row, 12), _cell(row, 15))  # name, start qty, end qty
    return out


def _norm_header(cell) -> str:
    """'Количество актива⁷,\nшт./грамм' -> 'количество актива, шт./грамм'."""
    return " ".join(str(cell).translate(_SUPERSCRIPTS).lower().split())


def _trade_columns(header) -> dict[str, int]:
    """Map each trade field to its column index in the trades-sheet header row."""
    labels = [(i, _norm_header(c)) for i, c in enumerate(header)]
    cols: dict[str, int] = {}
    for field, prefix in _TRADE_COLUMNS.items():
        hits = [i for i, label in labels if label.startswith(prefix)]
        if len(hits) > 1:
            raise ValueError(f"trades sheet: header {prefix!r} matches columns {hits}")
        if hits:
            cols[field] = hits[0]
        elif field not in _OPTIONAL_TRADE_COLUMNS:
            found = [label for _, label in labels if label]
            raise ValueError(f"trades sheet: no {prefix!r} column in header {found}")
    return cols


def _parse_trades(wb, currency_hint: str) -> list[Trade]:
    trades: list[Trade] = []
    cols: dict[str, int] | None = None
    for row in _rows(wb, SHEET_TRADES):
        if any(_norm_header(c) == _TRADE_COLUMNS["trade_id"] for c in row):
            cols = _trade_columns(row)
            continue
        if cols is None:
            continue

        def get(field):
            return _cell(row, cols[field]) if field in cols else ""

        first = str(get("trade_id"))
        if not re.match(r"^\d{6,}", first):
            continue
        trades.append(Trade(
            trade_id=first.split("\n")[0].strip(),
            trade_dt=_parse_dt(get("trade_dt")),
            settle_dt=_parse_dt(get("settle_dt")),
            isin=str(get("isin")).strip(),
            asset=str(get("asset")).strip(),
            qty=_dec(get("qty")),
            price=_dec(get("price")),
            amount=_dec(get("amount")),
            nkd=_dec(get("nkd")),  # absent when the period has no bond trades
            currency=str(get("currency")).strip() or currency_hint,
            commission=_dec(get("commission")),
            commission_currency=str(get("commission_currency")).strip() or currency_hint,
        ))
    return trades


def _issuer_key(issuer: str) -> str:
    """Normalized issuer name from a comment, minus legal-form/filler tokens."""
    tokens = [t for t in re.split(r'[\s"«»,]+', issuer) if t]
    kept = [t for t in tokens if norm_name(t) not in _ISSUER_NOISE]
    return norm_name("".join(kept))


def _regcode_series(regcode: str) -> str:
    """The issue's series number — '18' in '4B02-18-36442-R-001P'."""
    parts = regcode.split("-")
    return parts[1].lstrip("0") if len(parts) > 1 and parts[1].isdigit() else ""


def _match_holding(regcode: str, issuer: str, holdings: list[Holding]) -> Holding | None:
    """Tie a cash-sheet comment to exactly one holding, or give up.

    The comment identifies a bond by registration code + issuer, neither of which
    is the ISIN or the display name used everywhere else in the report, so this
    matches on the issuer and requires a *unique* winner. The registration code
    only breaks ties between bonds of the same issuer — its series number does
    not reliably equal the one in the display name (e.g. `4B02-17-06757-A-002P`
    is held as `Полипласт АО П02-БО-16`), so it is never used to match on its own.
    """
    key = _issuer_key(issuer)
    if not key:
        return None
    candidates = [h for h in holdings if key in norm_name(h.name)]
    if len(candidates) > 1:
        series = _regcode_series(regcode)
        if series:
            narrowed = [h for h in candidates if series in norm_name(h.name)]
            if len(narrowed) == 1:
                return narrowed[0]
        return None
    return candidates[0] if candidates else None


def _amortization(row_dt, amount: Decimal, currency: str, comment: str,
                  subaccount: str, holdings: list[Holding]):
    """Build an Amortization, or a reason string explaining why we couldn't."""
    m = AMORTIZATION_RE.match(comment)
    if not m:
        return None, ""
    regcode, issuer = m.group("regcode"), m.group("issuer")
    holding = _match_holding(regcode, issuer, holdings)
    if holding is None:
        return None, (f"bond amortization: no unique holding matches issuer "
                      f"{issuer!r} / {regcode}")
    # The per-unit figure is only meaningful when the position didn't change
    # over the period; otherwise leave it out rather than print a wrong one.
    qty = holding.end_qty if holding.start_qty == holding.end_qty else Decimal(0)
    return Amortization(
        op_dt=row_dt, amount=amount, currency=currency, comment=comment,
        subaccount=subaccount, isin=holding.isin, asset=holding.name,
        regcode=regcode, qty=qty,
    ), ""


def _redemption(row_dt, amount: Decimal, currency: str, comment: str,
                subaccount: str, holdings: list[Holding], trades: list[Trade]):
    """Build a Redemption, or a reason string explaining why we couldn't.

    The repaid quantity is the position outstanding at maturity: the opening
    quantity plus whatever was traded during the period. The report must agree
    that the position ended at zero — if it didn't, this row is not the full
    redemption it claims to be and is better flagged than acted on.
    """
    m = REDEMPTION_RE.match(comment)
    if not m:
        return None, ""
    regcode, issuer = m.group("regcode"), m.group("issuer")
    holding = _match_holding(regcode, issuer, holdings)
    if holding is None:
        return None, (f"bond redemption: no unique holding matches issuer "
                      f"{issuer!r} / {regcode}")
    if holding.end_qty != 0:
        return None, (f"bond redemption: {holding.name} did not end the period at "
                      f"zero (end qty {holding.end_qty})")
    qty = holding.start_qty + sum((t.qty for t in trades if t.isin == holding.isin),
                                  Decimal(0))
    if qty <= 0:
        return None, (f"bond redemption: no position left to redeem for "
                      f"{holding.name} (start qty {holding.start_qty}, net of trades {qty})")
    return Redemption(
        op_dt=row_dt, amount=amount, currency=currency, comment=comment,
        subaccount=subaccount, isin=holding.isin, asset=holding.name,
        regcode=regcode, qty=qty,
    ), ""


def _parse_cash(wb, currency_hint: str, holdings: list[Holding], trades: list[Trade]
                ) -> tuple[list[Coupon], list[Amortization], list[Redemption],
                           list[Transfer], list[Tax], list[UnknownCashOp]]:
    coupons: list[Coupon] = []
    amortizations: list[Amortization] = []
    redemptions: list[Redemption] = []
    transfers: list[Transfer] = []
    taxes: list[Tax] = []
    unknown: list[UnknownCashOp] = []
    for row in _rows(wb, SHEET_CASH):
        name = str(_cell(row, 9)).strip()
        comment = str(_cell(row, 10)).strip()
        value = _cell(row, 6)
        amount = _cell(row, 14)
        subaccount = str(_cell(row, 26)).strip()
        if not name or not isinstance(amount, (int, float)):
            continue
        # Trade legs are reconstructed from the trades sheet; skip them here.
        if re.match(r"Расчеты по сделке \d+", name):
            continue
        if re.match(r"Комиссия по сделке \d+", name):
            continue
        if name == "НКД по сделке":
            continue
        if name == "Перевод" and comment.startswith("погашение купона"):
            coupons.append(Coupon(
                op_dt=_parse_dt(value),
                amount=_dec(amount),
                currency=currency_hint,
                comment=comment,
                subaccount=subaccount,
            ))
            continue
        if name == "Перевод" and ((amount > 0 and DEPOSIT_RE.match(comment)) or
                                  (amount < 0 and WITHDRAWAL_RE.match(comment))):
            transfers.append(Transfer(
                op_dt=_parse_dt(value),
                amount=_dec(amount),
                currency=currency_hint,
                comment=comment,
                subaccount=subaccount,
            ))
            continue
        if name == "НДФЛ":
            taxes.append(Tax(
                op_dt=_parse_dt(value),
                amount=_dec(amount),
                currency=currency_hint,
                comment=comment,
                subaccount=subaccount,
            ))
            continue
        note = ""
        if name == "Перевод":
            amort, note = _amortization(_parse_dt(value), _dec(amount), currency_hint,
                                        comment, subaccount, holdings)
            if amort is not None:
                amortizations.append(amort)
                continue
            # Only when the row wasn't a partial repayment at all — otherwise the
            # non-matching regex would clear the reason the partial one failed.
            if not note:
                redeemed, note = _redemption(_parse_dt(value), _dec(amount),
                                             currency_hint, comment, subaccount,
                                             holdings, trades)
                if redeemed is not None:
                    redemptions.append(redeemed)
                    continue
        # Anything else (dividends, FX, internal transfers, ...) — not modeled yet.
        unknown.append(UnknownCashOp(
            op_dt=_parse_dt(value),
            name=name,
            comment=comment,
            amount=_dec(amount),
            subaccount=subaccount,
            note=note,
        ))
    return coupons, amortizations, redemptions, transfers, taxes, unknown


def _parse_summary(wb) -> dict[str, Decimal]:
    """Broker control totals from the tail of the cash-movement sheet."""
    out: dict[str, Decimal] = {}
    for row in _rows(wb, SHEET_CASH):
        labels = [str(_cell(row, i)).strip() for i in range(len(row))]
        amount = _cell(row, 14)
        if not isinstance(amount, (int, float)):
            continue
        if "Итого:" in labels:
            out["total_cash_change"] = _dec(amount)
        elif "Купоны" in labels:
            out["coupons_total"] = _dec(amount)
        elif "Списано по тарифам Банка" in labels:
            out["fees_total"] = _dec(amount)
    return out


def parse_report(path: str) -> Report:
    """Parse one broker XLS file into a Report."""
    wb = pc.CalamineWorkbook.from_path(path)
    account, period = _find_account_and_period(wb)
    categories = _parse_categories(wb)
    summary = _parse_summary(wb)

    # Determine dominant settlement currency from the trades themselves.
    tmp_trades = _parse_trades(wb, currency_hint="RUB")
    currency = tmp_trades[0].currency if tmp_trades else "RUB"

    trades = _parse_trades(wb, currency_hint=currency)
    holdings = _parse_holdings(wb)
    # Amortization and redemption rows name a bond by registration code + issuer
    # only, so the holdings snapshot is the lookup table that gets them back to an
    # ISIN — and, for a redemption, to the quantity being repaid.
    coupons, amortizations, redemptions, transfers, taxes, unknown = _parse_cash(
        wb, currency, holdings, trades)
    return Report(
        path=path,
        account=account,
        currency=currency,
        period=period,
        trades=trades,
        coupons=coupons,
        amortizations=amortizations,
        redemptions=redemptions,
        transfers=transfers,
        taxes=taxes,
        unknown_ops=unknown,
        holdings=holdings,
        category_by_isin=categories,
        total_cash_change=summary.get("total_cash_change"),
        coupons_total=summary.get("coupons_total"),
        fees_total=summary.get("fees_total"),
    )
