[← Watchlist monitor](../README.md)

# Earnings calendar

Projects when each company will next report, so you know what's coming rather
than only reacting to what already happened.

## Schedule

`30 12 * * 1`, nominally Mondays 12:30 UTC. **It usually arrives after Monday's
open, and sometimes on Tuesday.** GitHub starts scheduled runs late: the 21 to
2026-12-21 were created between 44 minutes and 21h42m after the hour, two of
them before the open. A report due on Monday can already be out when the post
lands, so read the dates rather than the day count.

## Method

No external data provider. SEC's submissions API
(`data.sec.gov/submissions/CIK##########.json`) returns every filing with both
the period it covers (`reportDate`) and the date it was filed (`filingDate`).
The gap between them is stable per company, so:

```
expected = next period end + that company's median lag
```

The lag is the median of its last 8 periodic filings, and the `±` shown is
**half** the spread across those. That spread is the honesty indicator: `±0d`
means metronomic, `±17d` means don't plan around it.

**The halving is the point, and it was wrong until 2026-08-19.** The column
printed the full range under a header reading `+/- spread`, and a `±N` beside
a date claims a `2N`-day window: a company whose lags spanned 33 days was
published as `±33d`, twice anything ever observed. `filing_cadence.cadence()`
returns `spread` as the range, both this component and `build_snapshot` print
half of it, and `LOW_CONFIDENCE_SPREAD` thresholds the **range** in both. The
threshold reads the range rather than the half deliberately: `range // 2 > 15`
is `range >= 32` where `range > 30` is `range >= 31`, so halving first would
have moved the `~` on a range of exactly 31.

## Critical: `filings.recent` is a rolling window, not the index

The submissions API splits a company's index. `filings.recent` holds roughly
the newest thousand filings; anything older sits on the pages named in
`filings.files`. Until 2026-09-12 this component read the first and stopped,
which for a heavy Form 4 filer means the cadence history is read through a
window that can be barely a year wide.

**It had already cost a published date.** CRWV's recent page holds 1001 filings
reaching back only to 2025-07-31, because 460 of them are Form 4s. Its 10-Q for
period 2025-03-31 (accession `0001769628-25-000014`) sat on the older page and
went unread — and that filing carries the **longest** lag of its five, so
dropping it pulled the median down:

| | lags | median | range | sample | published |
|---|---|---|---|---|---|
| unpaged | `[43, 38, 44, 44]` | 43 | 6 | 4 | Thu 12 Nov |
| paged | `[43, 38, 44, 44, 45]` | 44 | 7 | 5 | Fri 13 Nov |

`snapshot.json` said `2026-11-13` the whole time. `build_snapshot` has paged
all along, so the two components were projecting the same issuer off the same
index and publishing different dates. That is the drift `filing_cadence` was
extracted to end, and it survived the extraction because **the merge shared
the rule and not the corpus**: `probe_cadence_corpus.py` feeds both
presentations the same synthetic list, so it could never have seen this.

### The exposure rule, which outlives the case

A company is exposed when **both** hold:

1. its selected lag pool is under `LAG_SAMPLE` (8), and
2. it has a second index page.

`cadence` truncates `pool[:LAG_SAMPLE]` positionally, so a company already
holding eight in the pool it uses cannot move however much history it gains.
Measured across all 22 roster companies on 2026-09-12, over the annual and
quarterly pools separately: five have a second page, SLNH gains 51 periodic
filings and RIOT 19, and **exactly one pool moved** — CRWV's quarterly. It is
also the only pool that gained filings while under the floor. The two sets are
the same set.

That rule is what to re-check when the roster changes, because a new listing
starts under `LAG_SAMPLE` by definition and becomes exposed the moment it
acquires a second page.

The `±` column did not move even for CRWV: it prints `spread // 2`, and
`7 // 2 == 6 // 2 == 3`. The range is nowhere near `LOW_CONFIDENCE_SPREAD`
(30), so no `~` moved and no confidence flipped.

## A failed read and a thin history are different measurements

Paging means a read can now half-succeed, and a partial read still projects —
it would republish the pre-fix number with no log line and nothing to notice.
So `periodic_filings` returns `Read(filings, complete)`, and **any** failed
page yields nothing rather than a short list. Both siblings already refuse the
partial: `holder_events.sec_get` raises, and `build_snapshot` catches per
company and skips it.

The company then appears on its own line, in the console and in the embed:

```
Too few periodic filings to project: SPCX 1/2
EDGAR index unread this run, so no projection: CRWV
```

The first carries a count against the floor, the second carries none, because
the run does not know what it did not read. Before this change `[]` meant both,
and two comments in `main()` said so and worked around it by refusing to state
a cause.

Two guards make that promise real, and both were added after an adversarial
review found the first version did not keep it:

- **An older page with no `form` array is a failed read, not an empty one.**
  It is listed in `filings.files` only because `recent` overflowed into it, so
  it holds filings by construction. An `is None` check was not enough: a `{}`
  body returned `complete=True` with the older filings silently absent, which
  is the exact silent partial the flag exists to prevent, one branch further
  in.
- **The index read is wrapped per company**, the way `holder_events` and
  `build_snapshot` both wrap theirs. `periodic_filings` reaches into whatever
  the body parsed to, so a payload that is a list rather than an object raised
  `AttributeError` out of the company loop and would have ended the run,
  costing the other 21 companies their row over one bad response.

## Critical: annual and quarterly lags must never be pooled

Annual reports are filed 60–90 days after fiscal year end; quarterlies around
40. Averaging them produces a median fitting neither and a spread spanning the
difference.

The first working version pooled them. Real output: MARA ±33d, BGDE ±46d,
DRK ±52d, DGXX ±215d — spreads so wide the dates were meaningless. After
separating by form type the same companies read ±14d, ±6d, ±10d. (Those
figures are ranges, as the column printed them at the time. Halve them to read
what the same histories would show today.)

`ANNUAL_FORMS` and `QUARTERLY_FORMS` exist for this reason. Do not merge them.

## A periodic form does not always report on a period

`reportDate` can carry a transaction date. BTDR's 20-F
`0001104659-23-047181` is stamped `2023-04-13` and filed six days later, from
its April 2023 SPAC listing: a real 20-F reporting on no year.

`filing_cadence.covers_a_period` drops any `reportDate` more than
`PERIOD_END_SLACK = 6` days from a calendar month end, before the periodic
floor is counted, and both components apply the same test when they build
their filing lists so the counts they publish describe the filings the
decision used.

Measured across the roster on 2026-08-19, **618 of 619 periodic `reportDate`s
land exactly on a month end and the single exception sits 13 days out.** Six
is the middle of that gap, not a tuned threshold. The slack exists because a
52/53-week fiscal year ends on a fixed weekday near the month end and can miss
by four days; no roster member uses one today.

What it fixed for BTDR: spread 114 to 32, `spread_days` 57 to 16, median lag
111 to 114. And while that filing was the newest annual one it set the roll
base too, so the projection named `2024-04-13` as the next period beside a
fiscal year end of December.

## Fiscal year ends are detected, not assumed

Several companies here are not calendar-year filers — IREN's year ends in June,
CleanSpark's in September. The script infers the fiscal year end from the most
common month among past annual reports, then decides whether the next period
end is a year end (use the annual lag) or a quarter (use the quarterly lag).

Getting this wrong produces a plausible-looking date that is 30+ days out. IREN
correctly projects an `annual` filing for its June period, not a 10-Q.

**A company with no annual report yet has no such month to read**, so the
`fiscalYearEnd` field in EDGAR's submissions payload is used instead. Checked
on 2026-12-22, it matches the filed annual reports of all 21 companies that
have one. The company's own reports win when there are any. If the field is
missing too, the row is marked `?`, because nothing can say whether the next
report is the annual one.

**A year end never takes a quarterly lag.** With one annual report it takes
that one lag; with none it takes 90 days, the 10-K deadline for a company that
has not filed its first annual report (Rule 12b-2 allows no accelerated filer
before then). Both are marked `?`. Until 2026-12-22 both took the quarterly
lag, so SPCX's first 10-K was listed for 28 January with no marker at all, and
CRWV, GLXY and WYFI were listed in February, two to six weeks early against
their only 10-K.

## Output markers

| Marker | Meaning |
|---|---|
| `!` | The company announced this date. Not a projection, so no spread is shown. |
| `+` | The company announced this date in the body of a release rather than in the headline, and the calendar parsed it out. The company stated it either way, so the row shows no spread, exactly as a `!` row does. What differs is that the reading was ours. The rule that produces it stores a date only when the body offers exactly one forward date; several or none stores nothing. |
| `*`/`~` on an annual-only row | Projected annually, because the company files fewer than two quarterly reports. Neither marker *means* annual-only — `*` is any annual-kind row and `~` is any wide spread, both listed below. It gets no quarterly estimate, but is otherwise an ordinary row — including eligibility for Overdue against its own projection. Which of the two markers shows is decided the same way as any other row — `marker()` checks the wide-spread `~` before the annual `*`, so an annual-only company whose few samples also spread widely (BTDR, DGXX both do) renders `~`, not `*`. There is no dedicated symbol for "annual-only", and nothing in a row's printed date distinguishes it from an ordinary row whose next filing happens to be its annual one — no shape a row renders carries a year, in any section. The run log names the annual-only companies explicitly every run (`Projected annually, with no quarterly estimate: ...`); that is where to look, not the post. |
| *(none)* | Projection from ≥2 same-form filings. Treat the date as real. |
| `~` | Historical spread exceeds 30 days. That is the RANGE of the company's lags, not the halved figure printed in the last column, so a row can read `~` alongside `16d`. `build_snapshot` publishes `confidence: "low"` on the same test against the same constant; until 2026-08-19 it compared 30 against the halved figure instead, an effective 60 days, and APLD, WYFI and CLSK were `~` here and `normal` there on the same day. On the first run after the fix the two outputs name the same three issuers, WYFI, CLSK and BTDR: APLD had left the band in the meantime because the shared-rule merge moved it onto a quarterly pool with a range of 8. Indicative only; named in a footnote. |
| `?` | A year-end report with under two annual reports to measure from, or a fiscal year end nobody can name. Weakest case. No `±` is shown, because none was measured. |

Expected dates falling on a weekend roll forward to Monday.

## Sections

**Expected in the next 45 days** — the actionable list.

**Date passed, not filed yet**: the row's date has gone by and its 10-Q or 10-K
is not on EDGAR, but it is not late enough to call overdue. `est` is our
projection, `due` a date the company announced. **It does not say the company
missed anything**: an announced date is for the results, and the filing can
follow days later. Until 2026-12-22 a projected row in this state appeared in
no section at all.

**Overdue**: more than 10 days past the projected filing date, or past the
announced date when that is the later one. The test is on the filing because a
filing is what this component can see arrive. A date in the headline (`!`) used
to get no grace, and on 2026-11-09 that posted BGDE as overdue against 5
November, the day it published its results; its 10-Q was filed on the 13th,
ahead of the projected 16th. This corroborates the
`NT 10-Q` / `NT 10-K`
late-filing notices the press monitor watches for; seeing both is a strong
signal.

**Announced** — a company-announced date that falls at or before the period
end the company's own row is projecting, rather than after it, so it describes
a different report than that row (`apply()` only overlays a date that falls
after the period end being projected — see its docstring). It is never placed
onto the row instead. The reason is measured, not stylistic: the upcoming
table's header prints a `P/E` line only when every row shares one period end,
and every row keeps its weekday only when periods don't differ. Overlaying an
announced date that belongs to a different period would make the table
mixed-period on that account alone — stripping the header's `P/E` line and
every row's weekday — and the row carrying it would print, on its own line, a
date from one period next to the period end of another: DGXX's row projects
its next annual filing, period end 2026-12-31, while the date it announced
(2026-08-14) belongs to some earlier report; shown together the row would
read as a December filing due in August, contradicting itself. Rows in this
section carry no marker and no spread column: they are neither a projection
nor the current estimate for any row, so `!`, `+`, `~`, `?` and `*` all describe
something these dates are not.

**Later** — one line per row beyond the horizon, under its own heading. It
needs one: a row can appear here and in Announced both, for different dates —
Announced shows a disclosed date that belongs to an earlier report than the
row projects, while this section still shows that row's own (annual) date,
further out. Without a heading of its own, "Announced" directly above would
read as covering these lines too, and the two dates for the same label would
look like a contradiction rather than two different measurements.

## Known quirks

- **Most rows are estimates; a `!` or `+` row is not.** Companies announce actual
  dates by press release, and the [press release monitor](press-monitor.md) reads
  them from the release title (marked `!`) or, when found in the body only, parses
  them out (marked `+`). The company stated the date either way, so both show no
  spread.
- **Recent listings have thin history.** WYFI has 4 quarterly filings, lags
  `[43, 44, 44, 79]`, giving a range of 36 and a published `±18d`. Accurate
  reporting of low confidence, not a bug: the 79 is a real late 10-Q,
  accession `0001213900-25-088547`. This line read `±35d` until 2026-08-19,
  which was the full range under the old column and is now stale by exactly
  the factor that change corrected.
- **Validate against reality.** When a company actually files, compare to the
  projection. If established filers are consistently off by a fixed amount, an
  old restatement or late filing is likely skewing the 8-sample window — reduce
  `LAG_SAMPLE` to 4.
- **The write path is exercised only by a live run that finds an
  announcement.** A press monitor dry run saves no state, so it logs what it
  would record and writes nothing. Until a scheduled run has actually written
  `earnings_dates.json` and pushed it, the store side of this feature has
  never executed. Do not read the surrounding work looking finished as
  evidence that it has.
- **The persist half of the workflow change has never executed either.**
  `persist_state` in `monitor.yml` copies `earnings_dates.json` aside before
  `git reset --hard`, restores it after, then commits and pushes — the same
  shape as the `state.json` handling next to it, added for the same reason.
  But every run since it landed has been a dry dispatch, which saves no state
  and returns before `persist_state` is ever called. Only the refresh half,
  which reads `earnings_dates.json` from origin if present, has actually run —
  it logged `No earnings_dates.json on origin yet.`, because no live run has
  written one. The push side of that function is reasoned about, not
  observed.
- **A company below the quarterly filing floor is projected on its annual
  cycle only, and IS eligible for overdue against that projection.** The
  earlier version of this rule exempted annual-only rows from Overdue
  entirely, on the reasoning that the component could not see such a company
  arrive. That reasoning was true of the old projection — a fabricated
  quarterly date that could never be satisfied — but the projection is now
  the annual filing itself, and 10-K, 20-F and 40-F are all in
  `PERIODIC_FORMS`. DGXX makes this concrete: it files both a 10-K and a
  10-Q, so its annual-only rows (when its 10-Q count dips below the floor)
  are as observable as any other row. BTDR's row read "est 20 Jul" and
  climbed for 22 days before this was fixed the first time, by exempting it;
  it now goes overdue like any other row, with the ordinary `OVERDUE_GRACE`.
- **`build_snapshot.py` derives this rule rather than restating it.** It
  projects the same issuers off the same index and had the identical pair of
  bugs until 2026-08-19: it rolled three months for an annual-only filer, so
  BTDR was published against `period_end 2026-03-31` with an `expected` date
  already a month in the past, and it accepted a single 10-Q as a cadence, so
  SPCX carried `kind: "quarterly", sample: 1` where this component reports
  `SPCX 1/2`. **Two components answered the same question differently every
  day, and only one of them had a suite.** `next_annual_period_end` and
  `MIN_QUARTERLY_FILINGS` are now imported from here, so the two cannot
  disagree about it again; `test_build_snapshot.py` is the other side's first.
- **Two branches in `main()` still have no witness.** The `status == "ok"`
  line, printed when `earnings_dates.json` loads with at least one record, and
  the split further down that tells a company on the roster with too little
  filing history to project from a CIK that carries a stored date and isn't on
  the roster at all — both only run when `earnings_dates.json` is non-empty.
  Every local test constructs that file directly; nothing has driven it
  through `main()` itself. A live press-monitor write is the only thing that
  populates it for a real run to read.

When the next scheduled press monitor run reports a non-zero `earnings dates:
N recorded`, this is the check that closes the gap — nothing before it does:

```bash
git pull
python -c "import json;print(json.load(open('earnings_dates.json'))['companies'])"
```

Expect at least one record, with `source_title` naming a release you can open
and read. Verify the date in the file against the date in that release by
eye.
