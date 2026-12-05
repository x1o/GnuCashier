# GnuCashier — design notes

Background and rationale behind the importer. For usage, see the [README](../README.md).

## The broker report format (Alfa-Bank / MOEX `.xls` / `.xlsx`)

Each report is one spreadsheet per brokerage sub-account, zipped. Alfa emitted
legacy BIFF `.xls` through mid-2026 and switched to `.xlsx` from the
06.07.26–07.08.26 report onward; the sheet names and column layout are identical
across both, so `loader.py` accepts either extension and the parser is unchanged.
The trades sheet's columns are **not** fixed, though: when a period has no bond
trades (02.11.26–04.12.26, funds only) Alfa drops the `В т.ч. НКД` column and
everything after it shifts left by two. The parser therefore locates each trade
column by its header label (`_TRADE_COLUMNS`), with НКД optional (0 when absent),
and fails naming the column if a required one is missing.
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
  (accrued-interest leg), `Комиссия по сделке {id}` (commission), and `Перевод`
  + a comment that says which: `погашение купона …` (**coupon income**),
  `частичное погашение номинала …` (**bond amortization**),
  `полное погашение номинала …` (**redemption at maturity**),
  `из <bank>` with a positive amount (**deposit**), or `Возврат средств по дог. …`
  with a negative one (**withdrawal**); and `НДФЛ` (**income tax** the broker
  settles as tax agent, negative; a refund would be positive). The tail holds
  control totals: `Итого:` (net cash change), `Купоны` (coupons),
  `Списано по тарифам Банка` (fees). Face-value repayments have no control-total
  line of their own — together they are exactly `Итого:` − `Купоны` when nothing
  else moved cash.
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
  commission == fees. Face-value repayments (amortization, redemption) move cash
  without being income, so they count toward `Итого:` but deliberately not toward
  `Купоны` — the net-cash check is the catch-all that notices anything the plan
  failed to model.
- Report periods are **not** clean calendar months and overlap at the edges, so
  there is no automatic de-duplication of trades, coupons or repayments — pick
  non-overlapping periods. Deposits, withdrawals and tax are the exception (see
  below): they are matched against the book before anything is posted.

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
- **One transaction per redemption at maturity** (`полное погашение номинала`) —
  the issuer buys the whole position back at par, so this is booked like a sell:
  cash `+amount`, and the security account `−amount` in value with the **full
  quantity** removed, taking the holding to zero. This is the one place the
  partial/full distinction matters structurally — a partial repayment must leave
  the unit count untouched, a full one must clear it, and treating either as the
  other leaves the position wrong (phantom units, or a cost basis that never
  unwinds). Quantity comes from the report's holdings snapshot (opening quantity
  net of the period's trades), and the row is only accepted when the snapshot
  agrees the position ended at zero. Like any position-closing disposal, the
  spread between par and the book's cost basis is booked as realized P&L.
- **Deposits, withdrawals and НДФЛ** — cash in or out with one other side: a
  bank account for a transfer, the tax expense account for НДФЛ. Unlike every
  other row, these usually reach the book from a *second* source — the transfer
  is booked from the bank side, by hand or by another import — so posting them
  blindly would double them. The planner first looks for an entry already on
  the brokerage cash account with the **same amount within `MATCH_DAYS` (3)**,
  closest date first, each book entry claimable once. Entries touching a
  security or the coupon account never match: those are trades, repayments or
  coupons that merely share the amount. A match goes to the plan's
  `already_booked` list — shown in the dry run, and counted as modeled cash by
  `validate`, since the broker's `Итого:` includes it. With no match the row is
  posted against `transfer_account` / `tax_account` from the config, or, when
  that is unset, lands in `skipped` and fails `validate`. Because a posted tax
  entry has exactly this shape, a re-import of the same period matches it rather
  than posting it again.
- **A price-DB entry per traded instrument** (clean per-unit price, dated at the
  latest trade). GnuCash values a portfolio from the **price database**, so
  without this, freshly-imported holdings show as ~0 and portfolio totals are far
  too low. Run Finance::Quote afterwards for up-to-date marks.
- Coupon income and НКД default to a single flat income account; the instrument
  name is in each description so per-bond income stays filterable.
- **Realized P&L on position-closing disposals** — see below.
- `fraction`/SCU of a security doesn't affect valuation (price = value ÷ quantity
  is fraction-independent).

### Realized gain/loss

Broker reports carry no cost basis, but the **book** does, so the importer takes
it from there. The catch is the cost-flow convention (average vs FIFO), which
only bites on *partial* disposals — so P&L is booked exactly when a disposal
empties the position (a redemption at maturity, or a sell whose quantity equals
what the book holds). Then the basis is unambiguous: whatever value the account
still carries. The security split releases that basis instead of the proceeds,
and the difference goes to `Income:Realised Gains:<category>` — one signed
account per instrument class, credited for a gain and debited for a loss, so the
balance is the period's net. (Losses deliberately do **not** go to an expense
account: realized P&L is one quantity that nets out, and a bond sold at a loss is
not a cost of living.)

Partial sells keep taking the *proceeds* out, which parks that slice of the P&L
in the security account — but nothing is lost: it accumulates there and the
closing disposal picks up the position's whole P&L in one go. The timing is
lumped at close, the total is right.

Two things this is careful about:

- **Event order.** A disposal's basis depends on everything that came before it,
  so a report's trades, amortizations and redemptions are planned in
  *chronological* order rather than list by list, and the planner carries a
  running position per account (seeded from the book) as it goes.
- **Currency.** A split's value is denominated in its own transaction's
  currency, so summing them is only meaningful when an account's history uses
  one currency throughout. A position bought in USD and sold in RUB has a
  residual that adds unlike units; the planner refuses to treat that as a basis
  (and warns), and `sweep-gains` quarantines it for manual handling rather than
  inventing an FX rate.

Positions closed *before* this existed still hold their residual — zero units,
non-zero value, invisible because GnuCash values a security account as
units × price. `gnucashier sweep-gains <book>` lists them and posts one
correcting transaction each, dated at the position's last activity.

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
amortization or redemption has to reach the right **security account** (and a
redemption also needs the quantity), so the parser maps the row back to an ISIN
through the report's own `Динамика позиций` snapshot:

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

The planner additionally **refuses to create** an account for an amortization or
a redemption: a repayment against a position the book doesn't have is
meaningless (there'd be nothing to reduce or zero out), so it lands in the plan's
`skipped` list, is shown in the dry run under "Report activity NOT imported", and
fails `validate`.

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
  `uv venv --system-site-packages --python /usr/bin/python3`, and
  `LD_LIBRARY_PATH` must include the gnucash lib dir
  (`/usr/lib/$(uname -m)-linux-gnu/gnucash`) at run time. The Docker image
  bundles all of this.
- `--system-site-packages` alone is **not** enough: it exposes the base
  interpreter's site packages, and only Debian/Ubuntu's own `python3` puts
  `/usr/lib/python3/dist-packages` (where `python3-gnucash` lands) on
  `sys.path`. uv prefers interpreters it downloaded itself, so by default the
  venv is built on one of those and `import gnucash` fails with the flag set —
  `head -1 .venv/pyvenv.cfg` shows which. Hence `python-preference =
  "only-system"` in `[tool.uv]`, and `requires-python` kept as a **range**: an
  exact pin (it was `==3.12.3`, Ubuntu 24.04's patch version) forces uv to fetch
  its own build the moment a distro upgrade moves `/usr/bin/python3`.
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
`planner.py` turns reports into balanced transactions; `importer.py` /
`backfill.py` / `sweep.py` apply them via the bindings; `validate.py` self-checks
with no bindings; `cli.py` is the unified command.
