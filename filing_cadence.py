#!/usr/bin/env python3
"""When does this issuer next report, and how confidently can we say so?

WHY THIS EXISTS
`earnings_calendar` and `build_snapshot` both project each issuer's next
report off the same EDGAR filing index, and until 2026-08-19 they were two
implementations giving DIFFERENT ANSWERS about the same companies, every day:

    BTDR   snapshot said period 2026-03-31, a quarter end a 20-F filer never
           reports on, with an `expected` date already a month in the past.
           The calendar had fixed the same bug and names BTDR in its docstring.
    SPCX   snapshot published `quarterly, sample 1` off a single 10-Q. The
           calendar refuses the same company and reports `SPCX 1/2`.
    APLD   snapshot rolled off the newest QUARTERLY period rather than the
           newest periodic filing, so it named as "next" a 10-K filed three
           weeks earlier. Measured: one issuer wrong on 2026-08-19, and about
           TWENTY wrong every February to May, when a December year end's
           10-K has landed and its Q1 10-Q has not. APLD only showed early
           because its fiscal year ends in May.

None of the three errored. `snapshot.json` is a wire format published to a
public repository every weekday, and it had no test suite at all.

Its intended consumer turned out never to have been wired, so those three
defects cost nothing downstream. That is luck rather than margin: the file is
public, the reader on the other side is already written, and a wrong published
value announces itself in no way at all.

WHAT IS SHARED AND WHAT IS NOT
Only the DECISION is here — which period comes next, when it is expected, and
how much the estimate is worth. Presentation stays in the components, because
they genuinely differ and sharing what differs is how a refactor moves a live
output. Three things were deliberately left OUT of the return value:

- **`spread` IS returned, as the full range, and BOTH callers publish half of
  it.** This was the last thing the two disagreed about, and it turned out not
  to be a choice between two conventions. `earnings_calendar` computed
  `max - min` and printed it under a column header reading `+/- spread`, so a
  company whose lags spanned 33 days was published as `±33d`: a claim of a
  66-day window, twice the observed spread, on every projected row since the
  column was written. `build_snapshot` published half and its note said so.
  One was right and labelled truthfully; the other was off by two against its
  own header.

  THE RANGE IS WHAT IS SHARED BECAUSE THE THRESHOLD READS IT. Halving first
  and thresholding after loses a day to integer division: `range // 2 > 15` is
  `range >= 32` where `range > 30` is `range >= 31`. Sharing the range keeps
  every existing `~` marker exactly where it was.
- **No vocabulary mapping.** This returns `"quarterly"`. The calendar maps it
  to `"10-Q"` at its own boundary; the snapshot uses it as-is. Both published
  strings are unchanged.
- **No label, name or CIK.** Identity belongs to the caller.

STDLIB ONLY, AND THAT IS LOAD-BEARING. `build_snapshot` imports this, and
`.github/workflows/snapshot.yml` has NO pip install step — five workflows
share that convention. Importing this module from `earnings_calendar` instead
pulled in `requests` transitively and would have killed the 11:00 UTC run with
`ModuleNotFoundError` before it read a single filing, freezing `snapshot.json`
on exactly the values this module exists to correct. The missing pip step is
the only tripwire that catches such an import: `tests.yml` installs `requests`,
so CI is blind to it. Never add a third-party import here.
"""

import calendar
import re
import statistics
from datetime import date, timedelta

# Periodic report families. A form outside these says nothing about cadence.
ANNUAL_FORMS = {"10-K", "20-F", "40-F"}
QUARTERLY_FORMS = {"10-Q"}
PERIODIC_FORMS = ANNUAL_FORMS | QUARTERLY_FORMS

# How many recent filings the lag median is taken over. Deep enough to survive
# one late filing, shallow enough that a cadence change shows within a year.
LAG_SAMPLE = 8

# Annual periods read when deciding the fiscal year end. Shorter than
# LAG_SAMPLE on purpose: a company that changed its fiscal year should be
# recognised by its recent history, not outvoted by its old one.
FY_MONTH_SAMPLE = 6

# Below this there is no history to project from at all.
MIN_PERIODIC_FILINGS = 2

# A company whose filings never described a quarterly cadence does not get one
# invented. It projects its annual cycle, which is real, and nothing else.
MIN_QUARTERLY_FILINGS = 2

# Above this spread in its historical lags, a company files too erratically for
# the projection to mean much: `earnings_calendar` marks the row `~`,
# `build_snapshot` publishes `confidence: "low"`.
#
# IT GATES ON THE RANGE, NOT ON THE HALF EACH CALLER PRINTS, and until
# 2026-08-19 both compared 30 against a different quantity. The calendar read
# the range, the snapshot read half of it, so one constant meant `range > 30`
# in the Discord post and `range > 60` in the wire format. Issuers sat in that
# gap and were published, on the same day and off the same lags, as too
# erratic to project in one output and `normal` in the other.
#
# THE THREE NAMED IN THE COMMITTED FILE WERE APLD, WYFI AND CLSK, and only two
# of them moved when the gap closed. APLD was in the band at a range of 32
# only because a SECOND defect had it projecting off its annual pool; the
# shared-rule merge the same morning put it back on a quarterly pool whose
# range is 8, so it had left the band before the threshold reached it. Live
# dry runs moved CLSK and WYFI and nothing else. A company leaves this band
# because its own history changed as readily as because a constant did, so a
# list of names here is a fact about one day and is written as one.
#
# Ranges as measured 2026-08-19 with the period-end guard on: CLSK 51,
# WYFI 36, BTDR 32. The earlier note said CLSK 50, which was `2 * 25` read
# back off the halved figure and lost the parity bit of an odd range.
LOW_CONFIDENCE_SPREAD = 30

# And an annual cycle needs two observations for the same reason. One filing
# gives a period with no lag worth the name — `build_snapshot` published
# exactly that, as `sample: 1`, with confidence reading "normal".
MIN_ANNUAL_FILINGS = 2

# What stands in for the lag when a year end comes next and the issuer has no
# annual report to measure one from. NOT A GUESS: Rule 12b-2 makes nobody an
# accelerated filer before its first annual report, and a non-accelerated
# filer's 10-K is due 90 days after year end. So it is the date the report is
# DUE, and it is published with sample 0 and degraded.
FIRST_10K_DEADLINE = 90


# How far a reportDate may sit from a calendar month end and still be read as
# the end of a reporting period.
#
# WHY THERE IS ANY SLACK AT ALL: a 52/53-week fiscal year ends on a fixed
# weekday near the month end, so it can miss by up to four days in either
# direction. No roster member uses one today, and a guard that fires on the
# first one added would be worse than the bug it fixes.
#
# WHY THE SLACK IS SAFE: measured over EDGAR's recent arrays for the whole
# roster on 2026-08-19, 618 of 619 periodic reportDates land EXACTLY on a
# month end and the single exception sits 13 days out. Nothing occupies the
# range between, so six is not a tuned threshold, it is the middle of a gap.
PERIOD_END_SLACK = 6


def days_from_month_end(d):
    """Days to the nearest calendar month end, in either direction."""
    this_end = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
    prev_end = d.replace(day=1) - timedelta(days=1)
    return min(abs((d - this_end).days), abs((d - prev_end).days))


def covers_a_period(period_end):
    """Is this reportDate plausibly the end of a reporting period?

    A PERIODIC REPORT COVERS A PERIOD, and EDGAR will happily carry a form
    from the periodic families whose reportDate is a transaction date instead.
    BTDR's 20-F accession 0001104659-23-047181 is stamped 2023-04-13 and filed
    six days later, from its April 2023 SPAC listing. It is a real filing and
    a real 20-F; it is not a report on a year.

    Nothing about it announces itself. It contributed a six-day lag beside
    four genuine ones of 88 to 120, which tripled the published spread from 32
    to 114 and was the whole reason BTDR carried `~` and `confidence: "low"`.
    While it was the NEWEST annual filing it also set the roll base, so
    `cadence` returned a next period of 2024-04-13 beside a fiscal year end of
    12: one record contradicting itself, for about eleven months.
    """
    return days_from_month_end(period_end) <= PERIOD_END_SLACK


def next_period_end(last_period):
    """The quarter end following `last_period`, preserving the fiscal cycle."""
    month = last_period.month + 3
    year = last_period.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    # Last day of that month. December has to cross the year — January of
    # year+1, not year — and the case is reached by a SEPTEMBER period end,
    # not a December one, which rolls to March.
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def next_annual_period_end(last_period):
    """Twelve months on, preserving the fiscal date.

    next_period_end() advances three months unconditionally. Using it for an
    annual filer produces a quarter end the company never reports on, which is
    how BTDR came to be projected against 31 March.
    """
    try:
        return last_period.replace(year=last_period.year + 1)
    except ValueError:            # 29 February
        return last_period.replace(year=last_period.year + 1, day=28)


def roll_to_business_day(d):
    """Nobody files on a weekend; push Sat/Sun to the following Monday."""
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def fiscal_year_end_month(annual, fiscal_year_end=None):
    """Most common month among the most recent annual report periods, or None.

    `fiscal_year_end` is EDGAR's own `fiscalYearEnd`, an "MMDD" string from
    the submissions payload, read ONLY when there is no annual report to go
    by. Checked against the roster on 2026-12-22: all 21 issuers with an
    annual report have the month their reports show, and the 22nd is SPCX,
    1231, whose two 10-Qs cover June and September. Missing or malformed gives
    None, which `cadence` treats as unknown rather than as "not a year end".

    ORDER-INDEPENDENT, and deliberately unlike the lag pool two functions
    below. `max(set(months), key=months.count)` broke a tie by SET ITERATION
    order, which is insertion order whenever the tied months collide in
    CPython's table: exactly the pairs (1, 9), (2, 10), (3, 11) and (4, 12).
    The two callers order their filings differently on purpose, so the same
    issuer could publish a fiscal year end of 12 to Discord and 4 to
    `snapshot.json` off the same two filings. Demonstrated in the suite. That
    is the drift this whole module exists to end, and it was inside it.

    The window is taken by PERIOD rather than by position for the same reason.
    Which filings are recent is a fact about the periods; which eight lags to
    take a median over is a fact the caller owns, because an amended filing
    submitted late genuinely belongs at a different place in each ordering.

    A remaining tie goes to the newer period, which is what a company that
    changed its fiscal year end should be read as. That is only safe because
    `covers_a_period` has already removed transaction dates: a tie-break on
    recency alone would have handed BTDR April 2023.
    """
    if not annual:
        text = str(fiscal_year_end or "")
        month = int(text[:2]) if re.fullmatch("[0-9]{4}", text) else 0
        return month if 1 <= month <= 12 else None
    recent = sorted(annual, key=lambda t: t[0], reverse=True)[:FY_MONTH_SAMPLE]
    months = [rd.month for rd, _, _ in recent]
    best = max(months.count(m) for m in months)
    tied = {m for m in months if months.count(m) == best}
    if len(tied) == 1:
        return next(iter(tied))
    return max(rd for rd, _, _ in recent if rd.month in tied).month


def cadence(filings, fiscal_year_end=None):
    """The next report and what the estimate is worth, or None.

    `fiscal_year_end` is EDGAR's "MMDD" field; see fiscal_year_end_month.

    `filings` is [(period_end, filed, form)], any order — the period floors
    are taken with max() rather than by position, which is the defect that
    made `build_snapshot` name a 10-K it had already seen as the next report.

    THE ANNUAL AND QUARTERLY LAGS ARE NEVER POOLED. Annual reports file 60 to
    90 days after period end and quarterlies around 40; a pooled median fits
    neither and would be quietly wrong for every issuer. Nor does one stand in
    for the other: with under two annual reports a year end used to take the
    QUARTERLY lag, which put SPCX's first 10-K at 28 January. It now takes the
    one annual lag there is, or FIRST_10K_DEADLINE where there is none.

    `degraded` means the estimate is weaker than its numbers look: a year end
    with under two annual lags, or a fiscal year end nobody can name, so the
    next report may be an annual one. `sample` is 0 for the deadline.

    Returns None when there is nothing to say, which is a measurement rather
    than a failure: too few filings, or a cadence with too few observations to
    take a median over.
    """
    # BEFORE THE FLOOR, not after. A filing that does not cover a period is
    # not one of the two this issuer needs before it can be projected from,
    # and counting it would let a transaction filing carry a company over the
    # floor on the strength of a lag that means nothing.
    filings = [f for f in filings if covers_a_period(f[0])]
    if len(filings) < MIN_PERIODIC_FILINGS:
        return None

    annual = [f for f in filings if f[2] in ANNUAL_FORMS]
    quarterly = [f for f in filings if f[2] in QUARTERLY_FORMS]
    if not annual and not quarterly:
        return None

    # THE CALLER OWNS THE ORDER, and this must not impose one. LAG_SAMPLE
    # truncates `pool` positionally, so sorting here would change which eight
    # filings the median is taken over — and the two callers order
    # differently: `earnings_calendar` passes EDGAR's `recent` arrays, which
    # run newest-first by FILED date, while `build_snapshot` sorts by PERIOD.
    # An amended filing submitted late for an old period separates the two.
    # Sorting was written here first and would have moved a live Discord
    # output while claiming to be a pure refactor.
    periodic = annual + quarterly

    last_period = max(rd for rd, _, _ in periodic)
    last_filed = max(fd for _, fd, _ in periodic)

    annual_only = len(quarterly) < MIN_QUARTERLY_FILINGS
    if annual_only:
        if len(annual) < MIN_ANNUAL_FILINGS:
            return None
        # The last ANNUAL period, not the last of any filing: a stray 10-Q
        # would otherwise set the cycle this projection is built on.
        upcoming = next_annual_period_end(max(rd for rd, _, _ in annual))
        pool, kind, degraded = annual, "annual", False
        fy_month = fiscal_year_end_month(annual)
    else:
        upcoming = next_period_end(last_period)
        fy_month = fiscal_year_end_month(annual, fiscal_year_end)
        if fy_month == upcoming.month:
            pool, kind = annual, "annual"
            degraded = len(annual) < MIN_ANNUAL_FILINGS
        else:
            pool, kind = quarterly, "quarterly"
            degraded = fy_month is None

    lags = [(fd - rd).days for rd, fd, _ in pool[:LAG_SAMPLE]]
    lag = int(statistics.median(lags)) if lags else FIRST_10K_DEADLINE
    return {
        "period": upcoming,
        "expected": roll_to_business_day(upcoming + timedelta(days=lag)),
        "kind": kind,
        "lag": lag,
        "lags": lags,
        # THE RANGE. Both callers print half of it; see the module docstring
        # for why the halving happens at the boundary and not here.
        # Zero when under two lags were measured, which is why both callers
        # must read `degraded` or `sample` beside it.
        "spread": max(lags) - min(lags) if lags else 0,
        "sample": len(lags),
        "degraded": degraded,
        "annual_only": annual_only,
        "fy_month": fy_month,
        "last_period": last_period,
        "last_filed": last_filed,
    }
