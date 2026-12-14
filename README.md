# tdu-rates

One canonical copy of the Texas TDU delivery charges, refreshed from PUCT and TXU on a
schedule, with a push to everything that consumes it. Replaces retyping rates off a
web page into a CSV once a month and hoping every project got the same numbers.

- `data/tdsp_charges.csv` — the accepted TDU delivery rates and their dated history, in the existing schema.
- `data/tdu-rates.json` — the currently-effective rate per Texas TDU, for consumers
  that want today's number without parsing the history, and as the webhook payload.
- `puc_tdu.py` — the updater.
- `consumers/` — what a consuming project installs to subscribe.

## Flow

```
PUCT reports + HTML ─────┐
                         ├─ puc_tdu.py, latest date wins ─→ data/tdsp_charges.csv
TXU charge sheet (PDF) ──┘                                          │
                                                                    │ commit
                                                     ┌──────────────┴──────────────┐
                                                     │  daily GitHub Actions job   │
                                                     └──────────────┬──────────────┘
                                                                    │
                            ┌───────────────────────────────────────┼───────────────────────┐
                            ▼                                       ▼                       ▼
                  repository_dispatch                        Slack webhook          outgoing webhook
                  → energy-xray  (commit → deploy)           (optional)             (optional, JSON body)
                  → should-i-switch (commit → deploy)
                  → bill-check: ./sync-tdu.sh (local, not on GitHub)
```

A rate change lands on main in each project and deploys itself. Everything that
protects that is upstream of the commit, in the cross-checks below.

## Using it

```bash
python3 puc_tdu.py data/tdsp_charges.csv           # dry run, prints the plan
python3 puc_tdu.py data/tdsp_charges.csv --apply   # writes
python3 scripts/emit_json.py                       # rebuild data/tdu-rates.json
python3 test_puc_tdu.py                            # offline tests, no network
python3 -m pytest -q tests                        # parser, precedence, and precision regressions
```

Exit codes: `0` nothing to do or applied, `2` changes pending in a dry run, `1` a
source looked wrong and nothing was written.

## Subscribing a project

**On GitHub** — copy `consumers/sync-tdu-rates.yml` into `.github/workflows/`. It
fires on the dispatch from here, on a daily cron as a backstop, and by hand. It
verifies what it downloaded before touching anything: right header, at least 100
rows, all five TDUs present, never shorter than the file it's replacing. Then it
commits straight to main, which is what makes the new rate deploy on its own, and
re-reads main afterwards to confirm the file actually landed.

There is no review step, by choice. PUCT's charges must reconcile with its own
published average bill. Different dates are normal; the latest wins. When PUCT
and TXU differ for the same utility and effective date, PUCT's monthly and per-kWh
values win and a WARN prints both values and the gap. Same-source disagreements
and CSV history conflicts still prevent writes. The realistic failure mode without
this job isn't a wrong rate, it's a stale one, which is what four months of
hand-updating produced.

**Not on GitHub** — `consumers/sync-tdu.sh ~/bill-check/data/tdsp_charges.csv`. Same
checks, writes in place, prints the diff, idempotent.

To make the push side work, this repo needs:

| Secret / variable | Purpose | Without it |
|---|---|---|
| `CONSUMER_DISPATCH_TOKEN` (secret) | PAT with `contents: write` on the consumer repos | consumers still pick it up on their daily cron |
| `CONSUMER_REPOS` (variable) | space-separated `owner/repo` list | same |
| `SLACK_WEBHOOK_URL` (secret) | Slack ping on change | no Slack ping |
| `RATES_WEBHOOK_URL` (secret) | POSTs `tdu-rates.json` anywhere | no outgoing webhook |

Each is optional and skipped when unset. With none of them, the commit here plus the
consumers' daily cron still keeps everything in sync within a day.

## Where the numbers come from

The daily job reads **PUCT AND TXU**. The latest effective date wins per utility.
Under the product owner’s **9 Dec 2026** rule, same-date differences use PUCT’s
monthly and per-kWh values and print a WARN. When `_same_rate` establishes agreement,
the precise value is retained, including bill-backed three-decimal PUCT prints
(such as AEPCC 0.057 agreeing with TXU 0.056898). See [SOURCES.md](SOURCES.md) for
the contract.

| | |
|---|---|
| Rate report PDFs | `ftp.puc.texas.gov/public/puct-info/industry/electric/rates/tdr/tdu/{Oncor,CenterPoint,AEP,TNMP}_Rate_Report.pdf` — authoritative, carries the effective date, covers every rate class |
| Rates page | `puc.texas.gov/industry/electric/rates/tdr/` — residential only, used as a second opinion |
| TXU charge sheet | `txu.com/help/billing-payments/tdu-charges` — discovers the current residential PDF link on each run; parses every dated table in layout mode |

TXU columns are identified by normalized names and aliases, so reordered columns,
header footnote markers, and text before total-row labels are tolerated. Each of
the five PUCT TDUs must appear exactly once. Missing LUBBOCK or an unknown extra
column produces a warning; unknown columns are skipped. Every total row must have
one value per dollar cell in the monthly-total ruler. Parse errors show the names
or rejected text. Cents are converted to dollars per kWh with at least six decimals.
Conflicts are checked across all dates before choosing each utility's newest rate.
TXU connection, timeout, or HTTP failures fall back to PUCT with a visible warning
in the output and daily summary. Invalid TXU content fails closed.

Each same-date PUCT/TXU difference produces one WARN per utility/date, naming
both rates, the gap, and any parsed TXU footnotes that explain it. The summary
identifies the choice, for example `[PUCT; TXU differs: 0.068673]`. Footnotes are
used to explain warnings and recognize previously stored totals; they never change
the accepted rate or create a separate charge. Credits parse as negative amounts,
including any monthly part.
An unattributed marker warns without blocking updates. An unparseable “not
reflected” footnote warns with its raw text and never blocks a rate.

When PUCT advances to a newer date but TXU retains an older table, a same-date CSV
total is accepted if exactly one parsed note from that TXU table explains the
difference, including any monthly amount. That note also needs no unattributed
marker warning. Unexplained or ambiguous CSV differences still fail closed.

For December 2026, ONCOR becomes 4.06 / 0.069700 and TNMP becomes 7.56 / 0.093400,
effective December 1. Their previous rows close November 30. CNP, AEPCC, AEPNC,
and LUBBOCK keep their existing rows. These accepted values already carry the
charges, so consumers must not add the footnote amounts again. If TXU publishes
ONCOR 0.068673 effective January 1 while PUCT still shows December 1, January's
newer TXU rate wins and the December row closes December 31.

There is no PUCT API. The only JSON endpoint on the domain is
`/api/ercot/ercotstatus`, the grid-condition banner, not rates.

Mapping to the CSV columns:

- `monthly` = Customer Charge + Metering Charge
- `perKwh` = accepted volumetric charge from the selected source
- `startDate` = the report's effective date
- `endDate` = the next seasonal boundary (Aug 31 or the last day of Feb; Texas TDU
  rates reset Mar 1 and Sep 1), and the previous row for that utility is closed the
  day before the new one starts

Covers `ONCOR`, `CNP`, `AEPCC`, `AEPNC`, and `TNMP` through both sources, plus
`LUBBOCK` through TXU. The other ~30 utilities (Ohio, Illinois, Pennsylvania) are
never touched. Customer bills are not updater inputs; PUCT’s published average bill
is used to cross-check its rates.

## What makes it refuse to write

A stale rate is recoverable; a wrong one silently misprices every bill check. So it
writes nothing and exits non-zero when:

- entries within the same source disagree for the same utility and effective date
  (PUCT versus TXU differences use PUCT with a WARN)
- PUCT's own published average 1,000 kWh bill doesn't reconcile with the charges on
  the same report
- a report's layout changed enough that a required utility or total row is missing
  or duplicated, or total values do not match the ruler's column count
- an existing CSV row differs from the accepted source rate for the same effective
  date, unless exactly one TXU footnote explains the stored total; all dates are
  checked before selecting the latest, excluding TXU’s losing value
- no utility in a TXU table matches any rate already on file
- the proposed CSV would leave any of the five PUCT TDUs uncovered today

The scheduled job additionally re-runs the updater in dry-run mode afterward and
fails if the CSV still doesn't match the merged PUCT + TXU result, so a green run means the work
actually happened rather than merely that a command exited 0.

`--no-strict` is retained as a deprecated compatibility flag; it cannot bypass
conflicts or validation. Unchanged charges with a newer effective date extend the
existing row to the season end; changed charges close the old row at newDate−1
and append a new row. A CSV row newer than the sources is kept and reported.

## Known quirk: AEP publishes a rounded volumetric

AEP can print three-decimal volumetrics, such as 0.057 for Central and 0.056 for
North. Agreement with a precise rate requires matching monthly charges, the precise
rate rounding to the printed value, and the published PUCT average bill implying a
rate within 0.000020/kWh of the precise value. When those checks pass, retain the
precise rate (0.056898 / 0.055751 in the December fixture). Otherwise, a same-date
PUCT/TXU difference uses PUCT and warns; a same-date CSV conflict still fails closed.

## TLS note

`certs/ssl-com-tls-transit-ecc-r2.pem` is in the repo because puc.texas.gov serves an
intermediate signed by a root Mozilla dropped, so plain `requests` (and most Linux
images) can't build a path. That file is the same CA as signed by a root certifi does
trust. It expires 2037-10-17. Without it, fetches fail closed with a certificate
error — they never silently skip verification.
