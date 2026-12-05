# GnuCashier

Ring transactions into [GnuCash](https://www.gnucash.org/) from many sources. A
cashier takes money-movements from any till and records them in the books —
GnuCashier does the same for your GnuCash book: point it at an external export,
review a dry run, confirm, and it merges the transactions in.

Built on the official `python3-gnucash` bindings, so it drives GnuCash's own
object model rather than editing files by hand.

For the report format, accounting model, instrument-resolution logic, and
maintenance notes, see [docs/DESIGN.md](docs/DESIGN.md).

## Sources

| Source | Subcommand | Notes |
|--------|-----------|-------|
| **Broker reports** (Alfa-Bank / MOEX `.xls` / `.xlsx`, zipped) | `import` | Trades, coupons, bond amortizations/redemptions, deposits/withdrawals and НДФЛ from Moscow Exchange statements. Bonds, funds, accrued interest, commission. |
| **GnuCash exports** (`.xac` / `.gnucash`, incl. GnuCash Mobile) | `merge` | Merge another GnuCash book into the base book, creating missing accounts/commodities. |

Each source is a parser producing the same normalized model
(`gnucashier/model.py`); the planner turns that into balanced GnuCash
transactions. Adding a broker = add a parser + a config section, no engine
changes.

## Install

The GnuCash Python bindings aren't on PyPI and the macOS GnuCash app omits them,
so either install them from your distro **or use the Docker image** (recommended
on macOS; identical on Linux).

**Docker (any OS):**
```bash
docker build -t gnucashier .        # or let ./gnucashier-docker.sh build on first use
```

**Linux (native):** the `gnucash` module isn't on PyPI, so the venv must be built
**on the distro's own `/usr/bin/python3`** and see its site packages — that
interpreter is the only one that puts `/usr/lib/python3/dist-packages` (where
`python3-gnucash` lands) on `sys.path`:
```bash
sudo apt-get install gnucash python3-gnucash
uv venv --system-site-packages --python /usr/bin/python3
uv sync                             # install GnuCashier + its PyPI deps (keeps the flag)

# the bindings' shared libs aren't on the default loader path, so export this
# (validate needs no bindings; import/backfill/merge do):
export LD_LIBRARY_PATH=/usr/lib/$(uname -m)-linux-gnu/gnucash
uv run gnucashier backfill <book> <report>
```
`ModuleNotFoundError: No module named 'gnucash'` means the venv isn't sitting on
the system interpreter. Check which one it was built from:
```bash
head -1 .venv/pyvenv.cfg      # want: home = /usr/bin
```
A path under `~/.local/share/uv/python/...` is an interpreter **uv downloaded
itself**, and `--system-site-packages` against one of those exposes nothing — the
flag is not enough on its own. uv prefers its own builds by default and will
fetch one whenever no system interpreter satisfies `requires-python`, so a
distro upgrade that moves `/usr/bin/python3` to a new version can trigger this
silently. `[tool.uv] python-preference = "only-system"` in `pyproject.toml`
holds uv to system interpreters; `rm -rf .venv` and redo the `uv venv` step
above. (Docker sidesteps all of this.)

## Configure

Your account mapping (numbers + book paths) is private and lives in a gitignored
`gnucashier.toml`, never in the code:
```bash
cp gnucashier.example.toml gnucashier.toml   # then edit with your accounts
```
The file maps each brokerage sub-account (number + currency) to a base account
path in your book, plus the commission/coupon accounts. See
`gnucashier.example.toml` for the format.

## Use

```bash
# via Docker (bind-mounts the repo, builds on first run):
./gnucashier-docker.sh backfill books/MyBook.gnucash "imports/report.zip"  # once, first
./gnucashier-docker.sh validate books/MyBook.gnucash "imports/report.zip"  # optional pre-check
./gnucashier-docker.sh import   books/MyBook.gnucash "imports/report.zip"  # then import
```

The order matters: run `backfill` **before** the first `import` (it tags existing
commodities with ISINs, and `import` aborts while fillable ISINs are missing).
`validate` is an optional pre-flight; `import` is the final step.

```bash
# or the CLI directly (Linux / inside the container):
gnucashier backfill    <book> <report.zip|.xls|.xlsx ...>                  # one-time
gnucashier validate    <book> <report.zip|.xls|.xlsx ...>   # pure Python, runs anywhere
gnucashier import      <book> <report.zip|.xls|.xlsx ...> [--broker alfa] [--config P] [--force]
gnucashier sweep-gains <book>                         # one-time, see below
gnucashier merge       <book> <export.xac>            # merge a GnuCash book/export (separate)
```

Every `import`/`merge` run is **dry-run → confirm → save**: it lists the
commodities/accounts it will create and the transactions it will import, then
asks before writing. GnuCash keeps the pre-save state itself — on each save it
writes a timestamped backup of the previous version next to the book
(`<book>.<timestamp>.gnucash`, for XML books, per its retain-backup setting).

### One-time: `backfill`

Older book commodities may lack an ISIN (`cmdty:xcode`). `backfill` fills them in
from the reports (matching by name, folding Latin/Cyrillic homoglyphs) so the
importer matches by ISIN and never creates duplicates. Run it once; re-running is
a no-op. The importer refuses to run while fillable commodities are missing ISINs
(`--force` overrides).

### One-time: `sweep-gains`

Disposals imported before realized-P&L booking existed took the *proceeds* out
of the security account rather than the cost basis, leaving the difference
stranded: zero units, non-zero value. GnuCash values a security account as
units × price, so those residuals show as empty accounts and never reach the
income statement. `sweep-gains` lists every such position and posts one
correcting transaction each, dated at the position's last activity, moving the
residual to `Income:Realised Gains:<category>`. Dry-run → confirm → save, like
`import`. Positions whose history mixes currencies are listed but skipped —
their residual sums unlike units and needs an FX rate by hand.

## How the broker import models trades

- One transaction per trade: security account (units + clean value), cash, the
  commission account, and — for bonds — an `Income:Coupons` split for the accrued
  interest (НКД). One transaction per coupon: cash + `Income:Coupons`.
- Bond face-value repayments are returns of capital, never income: a *partial*
  one (`частичное погашение номинала`) drops the position's value and leaves the
  unit count alone; a *full* one at maturity (`полное погашение номинала`) is
  booked as a disposal at par, taking the holding to zero.
- Deposits, withdrawals and НДФЛ are matched against the book first (same
  brokerage cash account, same amount, within 3 days), because the bank side is
  usually booked already; a match is listed in the dry run as "already in the
  book" and not posted again. Unmatched ones post against `transfer_account` /
  `tax_account` from the config, or are reported for booking by hand when unset.
- Realized P&L is booked whenever a disposal empties a position, using the
  book's own cost basis, to `Income:Realised Gains:<category>` (losses as
  negative income in the same account). Partial sells still take the proceeds
  out; their P&L accumulates and lands in full when the position closes.
  `sweep-gains` cleans up positions closed before this existed.
- Per-unit price is derived as `principal / quantity` (robust to amortized
  bonds); the trade date is the posting date; the instrument name is put in
  descriptions so per-bond income stays filterable under the flat coupon account.
- Instruments are resolved by ISIN → exact name → create-new; the importer never
  modifies existing commodities.
- `validate` cross-checks the generated transactions against the broker's own
  control totals (net cash `Итого`, coupons `Купоны`, fees) with no bindings.

## Layout

```
gnucashier/
  model.py        normalized Trade/Coupon/Amortization/Redemption/Transfer/Tax/Holding/Report
  parsers/alfa.py Alfa .xls/.xlsx report parser (add siblings for new brokers)
  brokers.py      Broker profile + parser registry
  config.py       loads the private layout from gnucashier.toml
  bookindex.py    read-only book views (name folding lives in textutil.py)
  planner.py      reports + book + broker -> balanced transactions
  importer.py     executes the plan via the GnuCash bindings
  backfill.py     one-time ISIN backfill
  sweep.py        one-time realized-P&L sweep (the `sweep-gains` command)
  validate.py     self-check vs. broker control totals (no bindings)
  xac.py          GnuCash-export merger (the `merge` command)
  cli.py          unified `gnucashier` command
```

## Safety & limits

- **Backups** are GnuCash's own: each save leaves a timestamped copy of the
  previous version (`<book>.<timestamp>.gnucash`, XML books, per the retain-backup
  setting), so the pre-import state is kept. There's still **no duplicate
  detection** for trades, coupons or repayments — importing the same source twice
  imports them twice; pick non-overlapping periods (broker periods overlap at the
  edges, e.g. `01.06–04.07`). Deposits, withdrawals and tax are matched against
  the book, so those are not doubled.
- **Opening balances**: only the period's activity is posted. If a bond held at
  the period start lands in a *new* account (your book tracks it under a different
  name/commodity, or not at all), that account starts from zero — so period sells
  make it negative. The dry run **warns** for each such account (with the starting
  quantity) so you can reconcile it (redirect to the existing account, or add an
  opening balance) instead of getting a surprise negative holding.
- Realized gain/loss on sells isn't booked (reports carry no cost basis); a sell's
  security value is the proceeds. A clean per-unit price *is* written to the price
  DB per traded instrument (dated at the trade), so GnuCash can value the holdings;
  run Finance::Quote for up-to-date marks.
- Unmodeled cash operations (dividends, FX, transfers between sub-accounts, …)
  are reported as warnings and skipped, never silently dropped.
- `gnucashier.toml`, `imports/`, and `books/Personal.gnucash` are gitignored —
  keep your real data and account numbers out of the repo.
