# GnuCashier — design notes

Background and rationale behind the importer. For usage, see the [README](../README.md).

## The broker report format (Alfa-Bank / MOEX `.xls` / `.xlsx`)

Each report is one spreadsheet per brokerage sub-account, zipped. Alfa emitted
legacy BIFF `.xls` through mid-2026 and switched to `.xlsx` from the
06.07.26–07.08.26 report onward; the sheet names and column layout are identical
across both, so `loader.py` accepts either extension and the parser is unchanged.
Read them with `python-calamine`, which handles both — legacy `.xls` isn't
handled by newer `xlrd`/`openpyxl`. The five sheets; two carry the data
GnuCashier imports:

- **`Завершенные сделки`** (Completed trades) — one row per trade. Key columns:
  trade № (exchange id + internal id; the **exchange id** is what the cash sheet
  references), trade datetime, settlement datetime, **ISIN**, `Актив` (display
  name), **quantity** (signed: `+` acquired/buy, `−` disposed/sell), price (% of
  par for bonds), amount (settlement, **incl. accrued interest**), **НКД**
  (accrued coupon interest), settlement currency, commission.
- **` Движение ДС`** (Cash movement — note the leading space) — the authoritative
  cash ledger. Operation types (col `Наименование операции`):
  `Расчеты по сделке {id}` (principal leg = amount − НКД), `НКД по сделке`
  (accrued-interest leg), `Комиссия по сделке {id}` (commission), `Перевод` +
  comment `погашение купона …` (**coupon income**), and `Перевод` + comment
  `частичное погашение номинала …` (**bond amortization**). The tail holds
  control totals: `Итого:` (net cash change), `Купоны` (coupons),
  `Списано по тарифам Банка` (fees). Amortization has no control-total line of
  its own — it is exactly `Итого:` − `Купоны` when nothing else moved cash.
- **`Динамика позиций`** (Position dynamics) — holdings snapshot: per instrument,
  start/end quantity, and section headers giving the instrument class
  (`Валюта`/`Облигации`/`Прочее`/`Акции` → currency/bonds/funds/stocks). Used for
  the account category and the "held at period start" check.
- **`Незавершенные сделки`**, **`Неторговые операции`** — unsettled trades /
  non-trade operations; usually empty.

Reconciliation invariants (checked by `validate`):

- `principal = amount − НКД`; the clean **per-unit price = principal / |quantity|**
  — robust to amortized bonds (don't assume par = 1000).
- modeled net cash == `Итого:`; standalone coupon income == `Купоны`;
  commission == fees. Amortization moves cash without being income, so it counts
  toward `Итого:` but deliberately not toward `Купоны` — the net-cash check is
  the catch-all that notices anything the plan failed to model.
- Report periods are **not** clean calendar months and overlap at the edges, so
  there is no automatic de-duplication — pick non-overlapping periods.

## Accounting model

- **One transaction per trade**, with balanced splits:
  - security account: quantity `±units`, value `±principal` (clean, no НКД);
  - cash: `−(principal + НКД + commission)` for a buy, `+(principal + НКД − commission)` for a sell;
  - commission → the broker commission expense account;
  - НКД → the coupon income account. Accrued interest **paid** on a buy reduces
    coupon income; **received** on a sell adds to it — so it nets out over the
    bond's life against the coupons.
- **One transaction per coupon**: cash + coupon income.
- **One transaction per bond amortization** (`частичное погашение номинала`) —
  a **return of capital**, not income: cash `+amount`, and the security account
  `−amount` in *value* with **zero quantity**. The holder keeps the same number
  of units; it is the per-unit face value that falls, so the position's cost
  basis drops while the share count is untouched. Booking it as income would
  overstate yield and leave the basis too high for the rest of the bond's life.
  Note the price DB still holds the pre-amortization quote afterwards (the
  report gives no post-amortization market price), which overvalues the holding
  until Finance::Quote refreshes it — the dry run warns about this.
  Only the *partial* wording is recognized: a full redemption at maturity also
  zeroes the position, so treating it as partial would leave phantom units.
- **A price-DB entry per traded instrument** (clean per-unit price, dated at the
  latest trade). GnuCash values a portfolio from the **price database**, so
  without this, freshly-imported holdings show as ~0 and portfolio totals are far
  too low. Run Finance::Quote afterwards for up-to-date marks.
- Coupon income and НКД default to a single flat income account; the instrument
  name is in each description so per-bond income stays filterable.
- Realized gain/loss on sells is **not** booked (reports carry no cost basis); a
  sell's security value is the proceeds.
- `fraction`/SCU of a security doesn't affect valuation (price = value ÷ quantity
  is fraction-independent).

## Instrument resolution (the hard part)

The report identifies an instrument by **ISIN + display name**. A hand-curated
book may identify the same instrument by a short custom commodity id that matches
*neither*, and Latin/Cyrillic homoglyphs creep in (e.g. Latin `P` vs Cyrillic
`Р`, Latin `O` vs Cyrillic `О`). Resolution order:

1. **ISIN** against the commodity `xcode` (GnuCash's "cusip" field);
2. **exact name** against commodity id / fullname;
3. otherwise **create** a new commodity (id = name = display name, `xcode` = ISIN)
   + account.

The importer never mutates existing commodities. Because older books often have
ISIN-less commodities, the one-time `backfill` fills `xcode` from reports
(matching by name, folding homoglyphs) so subsequent matching is by ISIN. `import`
**refuses to run while fillable ISINs are missing** (that's the situation that
otherwise creates duplicate commodities); `--force` overrides.

Two data-quality pitfalls this surfaces (both flagged in the dry run):

- **Duplicate commodities** — the same bond present twice (once ISIN-less under a
  short name, once with the ISIN). The importer matches the ISIN one and may
  create a *new* account while the real position sits under the other.
- **Missing holdings** — a position held but absent from the book → new account.

When a **new** security account is created for an instrument the report shows was
**held at the period start**, the dry run warns: that account starts from zero, so
period activity alone can make it negative. Reconcile by redirecting the splits to
the existing account, or adding an opening-balance transaction.

### Cash-sheet rows have no ISIN

Trades carry an ISIN; **cash-movement rows do not**. They name a bond in free
text by *registration code + issuer* — `частичное погашение номинала
4B02-18-36442-R-001P (облигации ООО "Балтийский лизинг")` — and neither field is
the ISIN or the display name used everywhere else. Coupons don't care (they post
to one flat income account, with the comment as the description), but an
amortization has to reach the right **security account**, so the parser maps the
row back to an ISIN through the report's own `Динамика позиций` snapshot:

1. reduce the parenthesized issuer to a normalized key, dropping legal forms and
   filler (`облигации ООО "Балтийский лизинг"` → `БАЛТИЙСКИЙЛИЗИНГ`), and keep
   the holdings whose folded name contains it;
2. if several bonds of that issuer are held, break the tie with the registration
   code's series number;
3. **require a unique winner** — otherwise the row stays an `UnknownCashOp` and
   `validate` fails on it.

The registration code is only ever a tie-breaker, never a primary match: its
series number does not reliably equal the one in the display name (`4B02-17-06757-A-002P`
is held as `Полипласт АО П02-БО-16` — 17 vs 16). The known limitation is the
mirror image — an issuer abbreviated in the comment but spelled out in the
holding (`АО "ГТЛК"` vs `ГосТранспортЛизингКомп 001P-04`) matches nothing and
punts. That is deliberate: a wrong bond silently adjusted is far worse than a
flagged row, and the failure is loud (`validate` goes red on both the unhandled
op and the net-cash diff).

The planner additionally **refuses to create** an account for an amortization:
a return of capital against a position the book doesn't have is meaningless, so
it lands in the plan's `skipped` list, is shown in the dry run under
"Report activity NOT imported", and fails `validate`.

## Adding another broker

A broker = a **report parser** (`gnucashier/parsers/<name>.py` returning a
`model.Report`) + a **config section** (book layout). Register the parser in
`brokers.py` `PARSERS`, add a `[brokers.<name>]` section to the config, and select
it with `--broker <name>`. The planner and importer are broker-agnostic; the model
(`model.py`) is the contract between parsers and the engine.

## Maintenance / bindings gotchas

- `loader.expand_report_paths` **raises** when a `.zip` contains no recognized
  report. It used to skip unrecognized members silently, so the `.xls` → `.xlsx`
  switch surfaced as a successful import of *zero* transactions rather than an
  error. Widen `REPORT_SUFFIXES` if the broker changes format again.
- The `gnucash` Python bindings **aren't on PyPI** and the macOS app omits them.
  On Linux install `python3-gnucash`; the uv venv must be created with
  `uv venv --system-site-packages` (a plain venv is isolated →
  `ModuleNotFoundError: gnucash`), and `LD_LIBRARY_PATH` must include the gnucash
  lib dir (`/usr/lib/$(uname -m)-linux-gnu/gnucash`) at run time. The Docker image
  bundles all of this.
- On Ubuntu, `python3-gnucash` does **not** depend on the engine libraries —
  install `gnucash` too (it provides `libgnc-*.so`).
- GnuCash XML books are **gzip-compressed by default**; the XML reader used by
  `validate` (`bookindex.XmlBookIndex`) detects and decompresses. The bindings
  handle compression natively.
- The book's root account is named **"Root Account"** — exclude it when building
  full account paths.
- On GnuCash 5.x, `GncCommodity(...)` requires all six args
  (book, fullname, namespace, mnemonic, cusip, fraction).
- Prices: `GncPrice(book)` → `set_commodity/currency/value/time64/source_string/typestr`,
  then `book.get_price_db().add_price(...)`.
- In headless containers, set `GSETTINGS_BACKEND=memory` to silence a dconf
  warning; `HOME` must be writable.

## Module layout

See the [README](../README.md#layout). In short: `parsers/*` + `model.py` are the
report side; `bookindex.py` + `brokers.py` + `config.py` resolve against the book;
`planner.py` turns reports into balanced transactions; `importer.py` / `backfill.py`
apply them via the bindings; `validate.py` self-checks with no bindings; `cli.py`
is the unified command.
