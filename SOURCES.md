# Where the rates come from, and which one wins

Three sources publish Texas TDU delivery charges. They disagree routinely. This
file says how that is arbitrated and records what each source has actually done,
because the behaviour is not what you would guess and it is not stable.

## The rule

**The latest effective date wins. On the same date, different PUCT and TXU numbers
use PUCT’s monthly and per-kWh values, with a WARN.** This is the product owner’s
9 Dec 2026 rule.

The daily job reads **PUCT AND TXU**, applies their merged result, and verifies the
CSV against that same merged path. Each proposed new row's source appears in the
console output and GitHub Actions summary. TXU's dated residential PDF link is
discovered from its page on every run; every dated table is parsed and validated
in layout mode, including prior tables. After checking all dates for conflicts,
the latest effective date is selected per utility. The CSV schema is unchanged.

If TXU is unreachable (connection, timeout, or HTTP error), the job falls back to
PUCT and says so in the output and summary. A malformed TXU sheet or a same-source
same-date disagreement fails closed. TXU also covers LUBBOCK; PUCT covers the five TDUs
listed in the coverage invariant below.

| Source | Where | Character |
|---|---|---|
| **PUCT** | `puc.texas.gov/industry/electric/rates/tdr/` + the four rate-report PDFs | Authoritative record. Usually lags interim changes. |
| **TXU** | `txu.com/help/billing-payments/tdu-charges` -> dated PDF | Usually the current one. Carries one table per revision. |
| **MANUAL** | A sheet a supplier or Meera provides | Can be ahead of both. |

Two rules follow, and both matter:

1. **Sources disagreeing at *different* effective dates is the NORMAL state, not a
   defect.** One of them simply has not caught up. Never "resolve" it by picking a
   favourite source, and never fail a run over it.
2. **PUCT and TXU disagreeing on the same effective date uses PUCT.** Print one
   WARN per utility/date with both monthly and per-kWh values, the gap, and any
   parsed TXU footnotes whose amounts explain it. The summary says PUCT was used
   over TXU, for example `[PUCT; TXU differs: 0.068673]`. Two conflicting PUCT
   entries or two conflicting TXU tables still fail closed, including older dates.

Three-decimal PUCT prints count as agreement with a more precise rate only when the
precise rate rounds to that print, monthly charges match within $0.005, and the
published PUCT average bill implies a rate within 0.000020/kWh of the precise rate.
The precise rate is retained with both origins credited. This accepts November
2026's AEP prints (0.057/0.056 versus 0.056898/0.055751), including comparisons
against same-date CSV rows. The September AEP values below do not satisfy this
agreement rule: if published by TXU on the same date, PUCT wins with a WARN. A CSV
row on that date must still agree with the accepted rate or the run fails closed.

TXU layout is read by normalized utility names and aliases, including reordered
columns. Header digits, superscripts and other footnote markers are ignored for
names. A marker printed on a utility's name text (`ONCOR2`, `CENTRAL1, 2`) is
attached to that utility; a marker standing alone in the header is attached to
nothing, because its position is ambiguous (the 12/01/2026 sheet's "3" sits
between the TNMP and Lubbock columns). Prefix text and markers around total-row labels are allowed. All five
PUCT TDUs must occur exactly once; missing LUBBOCK and unknown extra columns warn.
Unknown columns are skipped, but every total row must still contain one value per
monthly-total dollar cell. Errors include the reconstructed names or rejected text.

TXU footnotes explain gaps in WARN lines and previously stored CSV totals. A parsed note
explains the gap when it starts on the table’s effective date and adding its
per-kWh amount and any monthly part to TXU’s values matches PUCT within
$0.000001/kWh or the bill-backed rounding rule above. Amounts may be cents or
dollars; credits are negative, including monthly credits. All matching notes are
shown; missing, ambiguous, wrong-date, or different amounts never block PUCT
precedence. An unparseable “not reflected” footnote prints a WARN with its raw
text. A marker that cannot be attributed to a utility warns without blocking rates.

If PUCT advances to a newer effective date while TXU retains an older table, the
CSV may still hold PUCT’s earlier total. A CSV-versus-TXU difference on the same
utility/date is allowed only when exactly one parsed footnote of that table
explains it: CSV = TXU + the note’s per-kWh amount and any monthly part, using the
same matching rules above. CSV rows carry no published bill, so they cannot supply
bill-backed rounding evidence. The matching note does not trigger an unattributed
marker warning. Every other CSV-versus-source difference remains fail-closed.

### December 2026 product decision — revised 9 Dec 2026

The accepted CSV values are ONCOR 4.06 / 0.069700 and TNMP 7.56 / 0.093400,
effective December 1 through the ordinary season end (February 28, 2027). Their
previous rows close November 30. TXU’s 0.068673 and 0.077710 differ by 0.001027
and 0.015690; the Mobile Generation and Interim Surcharge footnotes explain these
gaps in WARN output. The CSV already carries the charges, so they must not be added
again. CNP, AEPCC, AEPNC, and LUBBOCK remain unchanged, with AEP’s precise values
retained by the agreement rule. Rerunning the update is a no-op.

Footnote durations do not schedule a return to an earlier rate. If TXU publishes
ONCOR 0.068673 effective January 1, 2027 while PUCT still shows December 1, the
latest-date rule closes the December row on December 31 and adds the January rate.

## Why the latest date still wins

Meera, 2026-08-29, correcting an earlier design that had PUCT auto-apply and TXU
merely propose:

> the actual rates were the same as the txu update not the puc one that is slow,
> low tech and not updated. this produced the risk.

Verified on 924 bills, with a control:

| Cohort | n | Implied rate | Verdict |
|---|---|---|---|
| CNP, period ends before 8/15 | 272 | 0.051461 | both sources agree |
| CNP, period ends on/after 8/15 | 134 | **0.049811** | **TXU exactly. PUCT wrong.** |
| ONCOR, whole month | 518 | 0.060295 | both agree, and the bills agree with both |

The ONCOR row is the control: it rules out "TXU is just closer by luck."

TXU won there because it carried the newer effective date. That rule still
applies across dates; the December 9 decision gives PUCT precedence only when
the effective dates match.

The bills were EVIDENCE for this rule. They are never an INPUT. This repo is
standalone and feeds bill-check, the published JSON and the consumer dispatch; it
must not depend on any consumer's data.

## Observed source behaviour

### 2026-08-28 — TXU ahead, PUCT lagging badly
CenterPoint cut delivery to 0.049811 effective 08/15/2026. TXU published it. **PUCT
was still showing 08/01/2026 at 0.051461 on 08/28** — thirteen days late. The daily
job logged "CNP unchanged / No change. CSV is current." and exited 0 every one of
those days.

**A green run is not evidence the rates are current.** Cost of that assumption: 49
Bill Audit customers emailed on a calculation a median $3.45 above their real bill.

### 2026-08-30 — a supplier ahead of both
A supplier sent the 09/01/2026 rates two days early, as a heads-up. Neither PUCT nor
TXU carried them. There was nothing to reconcile against and no supported way to
enter them. This is why MANUAL is a permanent path rather than a one-off.

### 2026-09-01 — **PUCT ahead of TXU. The order reversed.**
Measured this morning:

| | PUCT | TXU |
|---|---|---|
| Effective date carried | **09/01/2026** | 08/28/2026 |

PUCT published the September rates on time; TXU had not yet updated. **Anything that
had hardcoded "TXU is the current one" would have been wrong on this date.** The date
rule handled it with no change.

## Historical conflict as of 2026-09-01

PUCT and the supplier sheet both claim effective **09/01/2026** and disagree on the
two AEP utilities. Four of six agree exactly:

| TDU | PUCT published | PUCT implied by its own avg bill | Supplier sheet | |
|---|---|---|---|---|
| ONCOR | 0.060295 | 0.060300 | 0.060295 | agree |
| CNP | 0.064130 | 0.064130 | 0.064130 | agree |
| TNMP | 0.074022 | 0.074020 | 0.074022 | agree |
| LUBBOCK | not carried | — | 0.063120 | TXU agrees (0.063120) |
| **AEPCC** | 0.058000 | 0.057830 | **0.057554** | **conflict** |
| **AEPNC** | 0.057000 | 0.056690 | **0.056407** | **conflict** |

This is **not** AEP's known rounding. AEP publishes three-decimal volumetrics while
others publish six, so the implied column exists to see through that — and the
implied values still do not match the supplier.

Note what the implied values are close to: TXU's 08/28 figures were AEPCC 0.057824
and AEPNC 0.056677. So PUCT's "09/01" AEP numbers look like the 08/28 rates
recarried under a new date, while the supplier's AEP numbers are different again.

At the time this was unresolved. The following were the investigation options;
the December 9 PUCT/TXU rule above now governs automated source selection:
1. Wait for TXU to publish its 09/01 sheet and see which it matches.
2. Ask the supplier to confirm the two AEP figures.
3. Once September AEP bills exist, derive the rate from them:
   `(printed delivery - fixed monthly) / kWh`, full periods only, median per
   period-end date. A constant residual per kWh is a rate error; a fixed-charge error
   scales inversely with usage.

## An expired TDU is never allowed

Meera, 2026-09-04:

> THESE SHOULD NEVER BE EXPIRED. NEVER ALLOW EXPIRED TDU. IT EITHER NEEDS TO CHANGE THE
> END DATE IF THE VALUE DIDN'T CHANGE OR ADD A NEW ROW IF THE VALUE CHANGED.

Every one of the five Texas TDUs must have a row in force **today**, always. There are
exactly two ways to keep that true, and both are automatic:

| The newest PUCT or TXU rate says | What happens |
|---|---|
| Same charges, newer effective date | **Extend** the existing row's `endDate` to the new season end. No duplicate row. |
| Different charges | **Close** the current row the day before, **append** a new one. |

If neither can be done, the job **fails and writes nothing**. An uncovered TDU is a hard
error, never a published state.

### Why this is a guardrail and not a field

`data/tdu-rates.json` has carried `"expired": true` and an `expiredUtilities` list since it
was built. Those keys stay — four consumer repos read them — but they can no longer be true,
because nothing gets published in that state.

ONCOR on 2026-09-01 is the case that forced this. PUCT filed its September report with Oncor
**unchanged** at 4.06 / 0.060295. `plan_updates()` classed it `unchanged`, wrote nothing, and
the August row lapsed on 08/31 with no successor. The daily job logged `= ONCOR unchanged`
and `No change. CSV is current.`, and exited **0** every day for three days. Downstream, every
Oncor bill with a period ending 09/01 or later was held `no_tariff`.

**The rate never changed. Only our row did.** This is the same class as the CenterPoint miss
on 08/28 and the `ahead` bug: a green run that is not evidence the data is good. The pattern
to distrust is any code path that treats "nothing to do" as "nothing is wrong."

### Where it is enforced

- `uncovered(rows, today)` in `puc_tdu.py` is the single definition of the invariant.
- `puc_tdu.py` checks the state the CSV is **about to be in**, so a dry run cannot pass while
  the plan leaves a hole, and re-reads the file after `--apply` to assert the outcome.
- `scripts/emit_json.py` refuses to build a payload with any expired utility.
- `.github/workflows/refresh.yml` asserts it before the commit step, so an uncovered TDU can
  never be committed or dispatched to consumers.

## What refuses to write

- Entries within the same source disagree on charges for the same utility and
  effective date, including an older TXU table
- PUCT's own published average 1,000 kWh bill does not reconcile with the charges on
  the same report
- A report's layout changed enough that a required utility or total row is missing
  or duplicated, or values do not match the monthly-total ruler's column count
- The accepted source rate differs from a CSV row on the same effective date,
  unless exactly one parsed TXU footnote explains the CSV total as described above.
  Every date is checked before selecting the latest; when PUCT and TXU differ,
  validation uses PUCT and excludes TXU’s losing value. Older source dates are
  normal lag; newer CSV rows are kept and reported.
- No utility on a new TXU sheet matches any rate already on file (sanity check)
- Any Texas TDU would be left with no row in force today, and the report gives no way to
  extend or append one

`--no-strict` is a deprecated compatibility flag. It no longer downgrades any
validation: same-source and CSV history conflicts fail closed, write nothing,
and exit non-zero. Same-date PUCT/TXU differences use PUCT with a WARN.

## The manual exception

Designed, **not yet built** as of 2026-09-01. The CLI today is `--apply` and
`--no-strict` only.

- `--manual <file>` plus a required `--manual-source "<who sent it, when>"`. It
  refuses to run without the attribution.
- The only path allowed past the rewrite-history guard and the same-date conflict
  gate, and only for the utilities its file names.
- Proposed provenance would go to `data/provenance.json`. **The CSV schema is frozen** at
  `utility,monthly,perKwh,startDate,endDate` — consumers verify that header, so a new
  column breaks all of them.
- **Reconcile-on-catch-up:** when a published source finally covers that effective
  date, it is compared against the manual row. Agree, confirm it. Disagree, fail
  loudly. An override nobody re-checks is unfalsifiable, and today's AEP conflict is
  exactly the case it exists to catch.
- A manual row no published source has confirmed shows in the daily run summary, and
  is marked UNCONFIRMED past 14 days. Visible, but it does not fail the job.

## Do not rename the CSV

`data/tdsp_charges.csv` is hardcoded in seven places, including the
`raw.githubusercontent.com` URL that bill-check, energy-xray, should-i-switch and
free-nights all pull. bill-check falls back to a stale local copy **silently**, so a
rename produces wrong prices rather than an error. Dated filenames belong in working
copies, never in this repo.
