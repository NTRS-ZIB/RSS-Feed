[← Watchlist monitor](../README.md)

# Press release monitor

Watches SEC EDGAR filings and company IR newsrooms, and posts anything new to a
Discord channel.

## How it works

Two sources, two output channels.

Sources:

1. **SEC EDGAR** — ten form types (see `FORM_TYPES`), read from the
   submissions API (`data.sec.gov/submissions/CIK##########.json`). One
   request per company returns every recent filing. Authoritative, but trails
   the newswire by minutes to hours.
2. **IR newsroom RSS** — the company's own feed. Faster than EDGAR, but not
   every company publishes one.

Channels:

- **Main** (`WEBHOOK_URL`) — press releases and filings.
- **Insider** (`WEBHOOK_URL_INSIDER`, optional) — Form 4 and 4/A only.

New items are deduped against `state.json` and posted once each.

**A second output file.** Every non-dry run also extracts announced reporting
dates and writes `earnings_dates.json`, keyed by CIK. This runs over every
item fetched, not only the ones that post, and it runs before the posting
loop — a failure inside it is caught and logged rather than allowed to abort
`main()`, so it can never cost a press post. The [earnings calendar](
earnings.md) reads the file and overlays a disclosed date onto its own
projection, marked `!`.

Most dates come straight from the title. When a title names a scheduled
event but carries no date of its own, and the item is new this run, the
monitor fetches the release's own page and looks for the date in its body
instead — a company sometimes advances a "we will report on X" notice ahead
of the release that actually names the date. It stores that date only if the
body offers **exactly one** forward-looking date; several is an unresolvable
ambiguity and none is nothing to store. A body-derived date is marked `+`
rather than `!`, because the uncertainty there is in the READING, not in the
company's own statement. **This is an extra network fetch per new advance
notice**, gated on the item's freshness so the same page is never fetched
twice; a host that stalls on the request shows up as a failed fetch, not as
a body with no dates in it — the log line distinguishes the two. See
`record_disclosed_dates()` and `announcement_body()` in `press_monitor.py`,
and `date_from_body()` in `earnings_dates.py`.

## Schedule

`7 10-23 * * 1-5` — **once an hour**, weekdays, 10:00–23:59 UTC. The job then
polls internally on each fifteen-minute boundary until its budget runs out.

GitHub cron is UTC with no DST awareness, so the window is set wide enough to
cover the US pre/postmarket release windows year-round without seasonal edits:

- EDT (Mar–Nov): 06:00–19:59 Eastern
- EST (Nov–Mar): 05:00–18:59 Eastern

10:00 UTC is 06:00 Eastern, EDGAR's own opening time.

**That justification is weaker than it reads, and the window is very likely
wrong.** It was chosen on the reasoning that EDGAR opens at 10:00 UTC and that
pre-market releases cluster early — which came from a single morning's
filings, 10:31 to 11:37 on 2026-08-04. Measured against the roster's whole
history it is not what happens. See the distribution below.

### When filings actually arrive

Every `acceptanceDateTime` EDGAR reports for the roster: **7,886 weekday
filings, 2003 to 2026**, measured 2026-08-05. Times are UTC — that field is
UTC despite what the trap table used to say, see
[`CLAUDE.md`](../CLAUDE.md).

| UTC hour | filings | | UTC hour | filings |
|---|---|---|---|---|
| 10:00 | 218 | | 18:00 | 240 |
| 11:00 | 331 | | 19:00 | 303 |
| 12:00 | 445 | | **20:00** | **1442** |
| 13:00 | 371 | | **21:00** | **1590** |
| 14:00 | 217 | | **22:00** | **841** |
| 15:00 | 170 | | 23:00 | 438 |
| 16:00 | 208 | | 00:00 | 283 |
| 17:00 | 210 | | 01:00 | 305 |

- **20:00–23:00 UTC holds 4,311 filings — 55%.** That is 16:00–19:00 Eastern,
  the after-close filing rush, and it is where the mass is.
- **10:00–14:00 UTC holds 1,365 — 17%.** The pre-market morning the window was
  built around is the thin part of the day.
- **00:00–06:00 UTC holds about 1,090 — 14%** and sits outside the window
  entirely.

The lesson is not about the schedule. One morning's filings were treated as a
distribution, and a distribution measured across 23 years says something close
to the opposite. Anchoring on a single observation is how the window came to be
aimed at the quietest hours.

### The same distribution decides how much of the age window is real

The schedule is not the only thing this shape governs. `MAX_AGE_DAYS` is
measured from an item's publication time, and `filingDate` is a DATE with no
clock on it, so reading it alone puts publication at 00:00 UTC and charges
every filing for the whole of the day it was actually filed in.

With 55% of filings landing between 20:00 and 23:00, that is most of a day
thrown away for most of the roster. Measured across the 122 in-window tracked
filings on the nineteen-company roster, 2026-08-05:

| | hours recovered |
|---|---|
| mean | **17.7** |
| median | **20.1** |
| minimum | 6.0 |
| maximum | 25.7 |

**10.5% of the seven-day window**, and nothing gains less than six hours.
`acceptanceDateTime` carries the real time, is UTC, and was present on 10,201
of 10,201 filings across every company, form type and age, so `filed_time()`
now reads it and falls back to midnight only defensively.

The maximum exceeding 24 hours is correct rather than a parsing fault. SEC
credits a filing accepted after its cutoff to the previous business day, so an
item can carry `filingDate` 2026-07-08 and acceptance 2026-07-09T01:41Z. Seven
of the 122 are in that position. Age is measured backwards from now, so a later
publication time simply means a younger item; none reads as filed in the future.

**The collection horizon deliberately still uses the date.** `RETAIN_DAYS`
decides which filings are worth collecting, compares a date against a date, and
does not want a clock. Making the two consistent is the obvious tidy-up and it
would move a boundary that is correct where it is.

### The largest remaining gap, and why it is not being closed yet

Simulated against the measured filing and delay distributions, `07:07` catches
**85%** of filings within fifteen minutes, against 77% for the old `10:07`.
Inside an active run coverage is 100% for every half hour from 10:00 to 15:00 —
**the entire residual is one contiguous block, 00:00–06:00 UTC.** That is about
1,090 filings, 14% of the roster's history, or closer to **9.5%** once the
23:07 fire is credited for reaching past midnight, which the simulation did not
model.

**That simulation used the August delays and no longer describes delivery.**
Over the eight weeks to 2026-12-22 the press monitor got 2.3 runs a weekday, and
27 of its 96 started between 00:00 and 06:00 UTC: late evening fires now land
in the block they were expected to miss. The window end is unchanged, because
with fires this late and this few, moving a nominal time decides very little.

**A heartbeat was measured and rejected**, see [rejected.md](rejected.md). The
failure notice below catches failures, not absences: a dropped scheduled run
produces no event at all.

### Why the granularity moved off the cron and into the job

Asking GitHub for `*/15` did not produce a check every fifteen minutes. It
produced two or three runs a day out of 48 requested. Asking once an hour and
generating the fifteen-minute cadence inside the job puts the part that has to be
reliable somewhere GitHub cannot drop it.

`volume_spike.py` runs the same shape on the same reasoning — see
[volume-spikes.md](volume-spikes.md).

### Measured: scheduled runs on this repo are never on time

**Re-measured 2026-12-22, and it is hours now, not minutes.** All 627 runs of
the fifteen once-a-day and weekly crons from 2026-10-27 to 2026-12-22:

```
n=627   min=41m   median=425m   mean=499m   max=1424m
inside the 173m ceiling measured in August: 9 of 627
```

| arrived | n | median | max |
|---|---|---|---|
| 27 Oct to 15 Nov | 223 | 322 | 611 |
| 16 to 30 Nov | 156 | 472 | 769 |
| 1 to 13 Dec | 142 | **803** | 1424 |
| 14 to 22 Dec | 106 | 379 | 1303 |

It moves by the week, so read any one figure with its dates. The daily median
peaked at 1391 on 3 December and was 195 to 274 from 17 to 20 December. **The
hour still matters, less than it did**: crons from 16:00 UTC on ran a median 322
late, 05:00 to 15:59 ran 488, and Pushpin at 03:40 ran 500.

Per workflow, minutes late:

| workflow | cron | n | min | median | max |
|---|---|---|---|---|---|
| pushpin | `40 3 * * *` | 56 | 67 | 500 | 1405 |
| threshold | `15 5 * * 2-6` | 40 | 41 | 501 | 1423 |
| snapshot | `0 11 * * 1-5` | 40 | 121 | 510 | 1281 |
| earnings | `30 12 * * 1` | 8 | 522 | 653 | 1303 |
| ftd | `0 13 * * *` | 56 | 150 | 477 | 1350 |
| letters | `30 13 * * 1-5` | 40 | 151 | 496 | 1347 |
| holder events | `45 13 * * 1-5` | 40 | 139 | 485 | 1334 |
| dilution | `0 15 * * 1-5` | 40 | 127 | 452 | 1319 |
| digest | `0 17 * * *` | 56 | 93 | 355 | 1274 |
| btc | `15 21 * * 1-5` | 42 | 189 | 331 | 1424 |
| grid | `20 21 * * 1-5` | 42 | 193 | 330 | 1421 |
| recap | `30 21 * * 1-5` | 42 | 188 | 323 | 1414 |
| crossings | `45 21 * * 1-5` | 42 | 179 | 312 | 1405 |
| shortinterest | `0 22 * * 1-5` | 42 | 180 | 311 | 1401 |
| regsho | `0 23 * * 1-5` | 41 | 173 | 300 | 1380 |

**The two hourly crons have no lateness figure, only a delivery count.** Over
41 weekdays the press monitor got 96 runs, 2.3 a weekday of the 17 asked for
(2.6 to 30 November, 2.0 in December), and Volume spikes 71, 1.7 of 11.

**Method.** `gh run list --event schedule --created ">=2026-10-27" --limit 3000
--json workflowName,createdAt`, each run's creation time less the latest nominal
slot of its own cron at or before it. No cron changed in the window.

**Limits.** A run does not say which slot it belongs to. For a daily cron the
rule is safe while lateness stays under a day: no slot was claimed twice. A run
more than 24 hours late would read as 24 hours too early, and the maxima sit
close enough to 1440 that a few in early December may be. Eight workflows have
one unclaimed slot each, on 2 or 3 December: a fire was lost there, but which
one is not knowable. For an hourly cron the subtraction means nothing, since a
run arriving at 01:10 could belong to any fire of the evening. GitHub returns
at most 1000 runs per filtered query whatever `--limit` says, newest first and
without an error; this window held 794. Split a longer one by date, as
`--created "2026-08-01..2026-09-15"`, and check each part is under 1000.

**What it replaced.** On 2026-08-04, over the 30 scheduled runs the repo had
then, lateness was 51 to 173 minutes: a mean of 134 for crons at 05:00 to 15:59
UTC and 61 from 16:00. Reasoning elsewhere that quotes 51, 61, 83 or 173
minutes was built on that, and nothing was retuned when this was re-measured.

Three consequences worth carrying:

1. **A nominal time is not a real time.** An evening cron can land the next
   morning, and a Friday one on Saturday. A component must take its date from
   the data or from New York, never from the hour it was scheduled for.
2. **A daily fire is late far more often than it is lost**: 8 lost in eight
   weeks across fifteen workflows. The hourly ones mostly never arrive.
3. **The old `*/15` "hit rate" was probably never a hit rate.** If every fire is
   delayed by more than its interval, pending fires coalesce and few survive.
   "48 asked, 3 arrived" is what that looks like counted as a rate.

### Supersession: the concurrency group already keeps the newest run

**Never build queue-position detection. The platform does it, and it keeps the
right one.**

With `cancel-in-progress: false` the obvious reading is that runs queue up and
drain in order. They do not. **At most one run is ever *pending*, and a newer
arrival cancels the older pending one** — so the survivor is always the newest,
and therefore the one with the freshest checkout.

Established by experiment, because the config reads the other way. Three
dispatches into `press-monitor`:

| | state |
|---|---|
| A | `in_progress` |
| B | `pending` |
| C arrives | B goes `cancelled`, C becomes `pending` |

**A queued run must not try to detect that it has been superseded and exit.**
The platform has already done it and kept the right one, and a run that does
start is not doing stale work anyway — "check for new items now" is a timeless
question, so a late start asks the same question with better data.

This is why a low cancellation rate is routine rather than a fault, and why
`failure-notice.yml` never reports `cancelled`. The rate was ~3% when
`BUDGET_MIN` was 55 and fires arrived hourly. Since the 2026-08-26 delivery
collapse fires arrive further apart than a 165-minute job lasts (never under
191 minutes in the eight weeks to 2026-12-22), so cancellation stays low for a
different reason than it used to. It returns in force if delivery recovers to hourly; see below.

### Registration lag when a cron changes

A new or changed cron does not take effect immediately. Measured across all 17
cron epochs in the repo's history: **55 minutes to 2h 53m**, with changed crons
(1h 22m, 1h 51m, 1h 52m, 2h 22m) behaving no differently from new ones.

A schedule that has not fired an hour after landing is normal and not evidence of
anything. Wait before diagnosing.

### The poll budget is elapsed time, not the top of the hour

The loop runs one pass immediately and one on each fifteen-minute boundary until
`BUDGET_MIN` minutes have elapsed **since the job started**.

It was originally "run until the top of the next hour", which is wrong here for
exactly the reason above: a fire nominally at `:07` can arrive near `:59`, so a
wall-clock-hour deadline granted it seconds rather than an hour. On 2026-08-04 a
live run started its step at 17:00:04 and ran four passes; six seconds earlier it
would have run one, and printed `1 pass(es), 0 failed` while doing it.

Swept across every start position in an hour:

| passes | wall-clock frame | elapsed frame |
|---|---|---|
| 1 | 30 | 0 |
| 2 | 30 | 0 |
| 3 | 30 | 0 |
| 4 | 30 | 64 |
| 5 | 0 | 56 |

75% of start positions gave fewer than four passes, a quarter gave exactly one,
and a fire landing on the half hour gave two.

Every run states its plan up front and names both numbers when it stops, so a run
that does one pass legitimately is distinguishable from one that does so through
bad arithmetic:

```
Poll plan: start 17:00:04Z, budget 55m, deadline 17:55:04Z, one pass now and one on each 15-minute boundary before it.
...
Next boundary 18:00:00Z is past the deadline 17:55:04Z. Stopping after 4 pass(es).
4 pass(es), 0 failed, 55m budget, ran 45m.
```

**`BUDGET_MIN` was 55 and was very likely wrong; it is 165 since 2026-09-18.**
It had been set from the only two observations available at the time — 51 and
52 minutes — and both came from 16:07 and 17:09 fires, squarely in the fast
regime. This section asked for the missing measurement. The measurement arrived
from an unwelcome direction.

**On 2026-08-26 GitHub stopped delivering most of this repo's sub-daily fires,
and nothing noticed for 23 days.** Measured over 18 weekdays after against 20
before:

| | fires/weekday | median gap between delivered fires |
|---|---|---|
| Press release monitor (cron asks 17) | 14 → **4** | 1.00h → **3.64h** |
| Volume spikes (cron asks 11) | 8 → **3** | 1.03h → **3.24h** |

Every fire that did arrive succeeded, so `failure-notice.yml` never fired: an
undelivered scheduled run emits no `workflow_run` event at all. The daily and
weekly crons were unaffected then. They are not now: they still arrive, but
hours late, and the hourly ones have thinned further, to 2.3 and 1.7 fires a
weekday. See [never on time](#measured-scheduled-runs-on-this-repo-are-never-on-time).

`BUDGET_MIN` is the one lever that answers this, and it is the rare fix that
asks GitHub for **fewer** events rather than more. 165 minutes covers 76% of
the 3.64h median gap where 55 covered 25%.

**Why 165 and not the runner's 6-hour ceiling.** The cause is inferred rather
than proven, and the strongest discriminator is duty cycle: this workflow and
Volume spikes are the only two holding a runner for ~95% of their own cron
period, together ~90% of the repo's Actions minutes, and they are exactly the
two that collapsed. So the budget is capped where total runner minutes stay
*below* the level GitHub was already sustaining — ~700 min/weekday before, 4 ×
165 = 660 now. Volume spikes takes 130 on the same arithmetic (~400 before, 3 ×
130 = 390). Buying coverage by spending more minutes bets against the only
hypothesis the evidence supports.

**What it does not fix, and this is the larger half.** A budget extends coverage
FORWARD from whenever a fire lands; it cannot make an earlier fire land.
Delivery per cron hour since the collapse:

```
press monitor  07-11 UTC 0.06 each   12:00 0.67   16:00 0.39  19:00 0.56  22:00 0.39
volume spikes  12:00 0.00  13:00 0.06  14:00 0.00  15:00 0.06  16:00 0.71  19:00 0.59  22:00 0.65
```

The morning is dark because those fires are never delivered. For the press
monitor that is latency only — the feed and cap margins below all hold at these gaps.
For Volume spikes it is permanent: the first look of a session moved from 09:09
ET to 12:49 ET, and `ratio_for`'s normalised denominator grows with the wall
clock while no past hour is ever re-evaluated, so a tier crossed at 10:00 ET has
decayed before anything looks. That needs a backfill of the unwatched hours from
bars every run already downloads, not a bigger budget.

**Reconsider this number if delivery recovers.** At hourly delivery a 165-minute
job is a ~100% duty cycle and supersession returns in force. That is safe for
correctness — the stale checkout behind the original duplicate posting is
handled by `refresh_state` and the fetch-and-retry around the push — but it is
the condition under which 165 stops being the right answer. Delivered fires per
weekday is the number that shows it.

### Overlapping runs need no handling

A ~60-minute arrival gap against a ~55-minute run means a fire can arrive while
the previous one is still going. This is safe and needs nothing added — see the
supersession trap in [`CLAUDE.md`](../CLAUDE.md).

## Configuration

Everything lives in the CONFIG block at the top of `press_monitor.py`.

**`EXTRA_CIKS`** — `watchlist.ciks()`. The roster, pinned by CIK rather than
ticker. CIKs are permanent; tickers are not. This sector renames constantly
(BGDE renamed Apr 2026, VIP Jul 2026, DRK Sep 2026), and SEC's ticker lookup file lags renames by weeks. Pinning by
CIK sidesteps that entirely. `TICKERS` is left empty as a result, but still
works if you'd rather add a company by symbol. See
[the watchlist](watchlist.md).

**`IR_FEEDS`** — `watchlist.ir_feeds()`, **ticker → URL**. Accepts either a
direct feed URL or a newsroom page; if the URL isn't a feed, the script reads
the page's `<link rel="alternate">` tag and uses whatever feed it finds.

This map was previously keyed by *display label* — a mix of tickers (`MARA`,
`IREN`) and company names (`CleanSpark`, `Soluna`, `Bakkt`). Nothing joined a
feed to its company, so a company could be dropped from the watchlist while its
feed kept being polled, and nothing would notice. Keying by ticker makes the
join structural. Feed URLs are unchanged; only the log labels differ.

**`FORM_TYPES`** — ten forms, exploiting EDGAR's prefix matching so that
`8-K` also catches `8-K/A`, `424` catches `424B1`–`424B8`, and `SC 13D` catches
its amendments:

| Form | Why |
|---|---|
| `8-K` / `6-K` | Material events; press releases as EX-99 |
| `424` | Prospectus supplements — offerings being priced. Dilution. |
| `10-Q` / `10-K` | Quarterly and annual financials |
| `20-F` / `40-F` | Annual reports, foreign and Canadian MJDS filers |
| `SC 13D` + `SCHEDULE 13D` | Activist / >5% stake disclosures. **Both spellings are required** — see below |
| `NT ` | Late filing notices under Rule 12b-25 — `NT 10-K`, `NT 10-Q`, `NT 20-F`, `NT 40-F`. Rare, high signal |

A 13D/G that a roster company filed about somebody else is listed under the
filer too, so its title ends `in another company`. EDGAR's file number tells
the two apart; see `is_subject()`.

Form 4 is deliberately absent; it has its own channel. Note that earnings news
arrives as an 8-K Item 2.02 press release, typically before the 10-Q, so the
10-Q gets you the statements rather than the announcement.

**`PRESS_RELEASE_EXHIBIT_ONLY`** — when true, an 8-K is only posted if its
**item codes** indicate a press release: `2.02` results, `7.01` Reg FD, `8.01`
other events (`PRESS_RELEASE_ITEMS`). Filters out administrative 8-Ks such as
`5.02` officer changes.

Item codes ship inside the submissions payload, so this costs **no extra
request**. The original implementation downloaded each filing's index page
looking for an EX-99 exhibit — roughly 80 extra requests per run.

That swap narrowed the definition slightly. An 8-K filed under, say, `1.01`
(material agreement) with a press release attached would have been caught by
the old exhibit check and is skipped now. Widen `PRESS_RELEASE_ITEMS` if you
notice gaps.

Applies **only** to the forms in `EXHIBIT_CHECK_FORMS` (`8-K`, `6-K`). 6-K has
no item numbers and is never filtered.

### Critical: the exhibit filter removes the filings you most want

**`ALWAYS_POST_ITEMS`** is checked *before* the exhibit filter and posts seven
item codes whether or not a press release accompanies them.

The filter above is sound for its stated purpose, but it has an inverted failure
mode: **a company restating its financials is the case least likely to announce
it.** Keying on "is there a press release" therefore removes exactly the filings
worth seeing. Measured across all fourteen companies' full histories — **1,986
8-K filings as of 2026-08-03**:

| item | label | appearances | dropped |
|---|---|---|---|
| `4.02` | Non-reliance on prior financials | 10 | **10 — all of them** |
| `4.01` | Auditor change | 32 | 94% |
| `3.01` | Delisting notice / listing rule | 65 | 75% |
| `5.01` | Change in control | 23 | 65% |
| `2.04` | Obligation accelerated | 4 | 50% |
| `2.06` | Material impairment | 2 | 100% |
| `1.03` | Bankruptcy or receivership | **0** | never occurred |

Every 4.02 ever filed by these companies was suppressed. `1.03` has never
occurred, which is the point of watching for it rather than an argument against.

**The case that prompted the change:** NUAI filed `items=4.02` alone on
2026-07-30 — a restatement, no other item code, no press release — five days
before this was written, inside `MAX_AGE_DAYS`. It was dropped.

Cost is small: about **1.3 extra posts a month** for all seven combined,
measured over 2025–26.

#### 5.02 was considered and excluded

Director or officer change is 75% dropped across 300 filings, so it looks like
an obvious inclusion. The concentration says otherwise:

```
MARA 52,  SLNH 52,  BGDE 31,  CLSK 23,  BKKT 23
BKKT filed 5.02 six times between 2025-08-12 and 2025-11-14
```

Six officer-or-director filings from one company in four months is **board
churn, not six CFO departures** — and the item code cannot separate the two. It
would add ~1.9 posts a month on its own, more than twice all seven others
combined, to catch something the insider channel already covers from the
people-acting side.

`1.02` (terminated agreement — more often an expiry than a rupture, and 59%
already post with a release) and `2.01` (one dropped filing in nineteen months)
were also considered and left out.

#### Never add 9.01

It appears on **1,530 of 1,986** filings as an attachment marker and means
nothing alone. Adding it would post essentially every 8-K and silently undo the
exhibit filter.

#### Re-deriving these numbers

`audit_8k_items.py` prints the whole distribution from live EDGAR data,
reading `ALWAYS_POST_ITEMS` and `PRESS_RELEASE_ITEMS` from `press_monitor` at
runtime so it stays honest if the sets change. Rates recorded before 2026-12-22
divided by a fixed 19 months, so those from the 2026-09-09 run read about 7%
high:

```bash
gh workflow run "Audit 8-K items"
```

**The absolute totals drift upward** as filings accumulate — a run the day after
these figures were taken returned 1,991 rather than 1,986. **The ratios are the
argument, not the counts**: 4.02 at 100% dropped, 4.01 at 94%, 3.01 at 75%, and
5.02's concentration in a handful of companies. Those have been stable.

Run it after adding or removing a company, when someone disagrees with the seven,
or before widening the exhibit filter any other way.

#### These render amber

A reader's prior on a main-channel post is "the company announced something".
These are the inverse — material filings the company chose *not* to announce —
so they post in amber rather than the default blue. The `ITEM_LABELS` text in
the title already carries the specifics, so no extra prose is needed. No
collision with the insider channel's amber: different webhook.

**Filing titles** are generated, not taken from SEC. The submissions payload
only supplies a document label, usually just `8-K`, which is redundant beside
the form type already in the embed footer. `ITEM_LABELS` translates item codes
into plain English — an earnings 8-K reads *Results of operations* — and
`FORM_LABELS` does the same for other forms, so a `424B5` reads *Prospectus
supplement — offering* and an `NT 10-Q` shouts *LATE FILING NOTICE*. Item
`9.01` is suppressed unless it is the only one listed, since it appears on
almost every 8-K with an attachment.

### Critical: `SC 13D` and `SCHEDULE 13D` are different form types

The SEC moved Schedule 13D/G to structured XML filings, and the EDGAR
form-type string changed from `SC 13D` to `SCHEDULE 13D`.

Prefix matching does not bridge them. `"SCHEDULE 13D".startswith("SC 13D")` is
**False** — the fourth character is `H`, not a space. A `FORM_TYPES` list
containing only `SC 13D` therefore matched nothing from the changeover onward.

It was found only because a real filing went unposted: Endeavor Blockchain
disclosing 6.5% of Sphere 3D on 2026-07-31, with stated intent to engage with
the board. Nothing in the logs indicated a problem, because **a form type that
matches no filings is indistinguishable from one whose filings never occur.**

Both spellings are now listed; `SC 13D` still matches filings made before the
change.

The general lesson: an entry in `FORM_TYPES` is an assumption until a filing of
that type has actually been posted. The others were confirmed by observing real
posts. This one never had been.

### The drift detector

So it cannot happen silently again. Every run collects the distinct form types
seen across the watchlist and flags any that **resemble** something tracked but
do not match it:

```
WARNING: 1 form type(s) resemble something in FORM_TYPES but do not match it.
  seen 'SCHEDULE 13D'  vs tracked 'SC 13D'
```

The rule needs no advance knowledge of the new spelling. It strips each form to
its alphanumeric core, drops leading `SC` / `SCHEDULE` / `NT` / `FORM`, and
flags an unmatched form whose core contains a tracked stem of three characters
or more. `SCHEDULE 13D` → `SCHEDULE13D` contains `13D`; `SC 13D` → `SC13D`
contains `13D`.

Verified against the actual bug: with `SCHEDULE 13D` removed from
`FORM_TYPES`, the detector flags it and its amendments. It would equally catch
a future `FORM 20-F` or `NOTIFICATION 10-Q`.

It is deliberately conservative. `SCHEDULE 13G`, `SCHEDULE 13F-HR`, `DEF 14A`,
`S-8` and `144` are all seen and none is flagged — they are different filings,
not renamings of something tracked. A detector that fired on every untracked
form would be ignored within a week.

#### What its first run found

Three flags, of which one was a real gap:

| Flagged | Verdict |
|---|---|
| `NT 20-F` vs `20-F` | **Real gap.** `NT 10-K` and `NT 10-Q` were listed individually, so the foreign-issuer late-filing notice was missing — precisely the form IREN or DGXX would file. Fixed by tracking the prefix `NT `, which now covers `NT 40-F` too. |
| `10KSB` vs `10-K` | Obsolete. Small-business annual report, discontinued around 2009. |
| `10QSB` vs `10-Q` | Obsolete, same. |

The two obsolete forms are in `DRIFT_IGNORE`. They sit in old filing histories
and would flag on every run otherwise — and a warning that always fires is one
nobody reads, which is the same failure as not having it.

Note the shape of the real finding: enumerating family members individually
(`NT 10-K`, `NT 10-Q`) left a sibling out. Tracking the family prefix (`NT `)
is both shorter and complete.

`SCHEDULE 13G` — the passive counterpart, filed by index funds and most
institutions — is deliberately **not** listed. A 13D signals intent; a 13G
signals that someone owns a lot and files an amendment each February. If it is
ever wanted, the insider channel is the better home, on the same reasoning that
put Form 4 there.

**`KEYWORDS`** — optional title filter. Empty means post everything.

**`MAX_AGE_DAYS` (7) — the age floor.** A filing older than this is recorded
but **never posted**, whatever `state.json` says.

The dedupe set alone is not enough. It answers *"have I seen this?"*, which
silently becomes *"no"* for thousands of old filings whenever state is reset or
the data source starts returning deeper history. The migration from
`browse-edgar` (40 filings per form) to the submissions API (~1,000 filings of
all types) did exactly that on 2026-08-06: 1,471 historical filings looked new
at once and 65 messages of old news reached the channel.

An age floor is independent of state, so backfill can never be mistaken for
news. Against that same event it would have posted 4 items instead of 40. It
also makes the `state.json` reset in Testing safe.

The trade-off: if the workflow is down for more than a week, genuinely missed
news older than seven days will not post.

**`RETAIN_DAYS` (30) — the dedupe horizon.** Only EDGAR filings from the last
30 days enter the dedupe set at all. Nothing older can post, so remembering it
is pure state-file bloat — the submissions endpoint returns ~1,000 filings per
company, which put 4,275 ids in `state.json` for a watchlist of eleven.

Keep it comfortably above `MAX_AGE_DAYS`; the 23-day gap is the safety margin
for an outage. Not applied to IR feed items, which are ~10 per feed and whose
timestamps are less reliable.

**Insider channel** — Form 4 and 4/A filings go to `WEBHOOK_URL_INSIDER`
instead of the main channel, with their own `MAX_INSIDER_POSTS_PER_RUN` cap and
amber embeds. Form 4 volume across eleven companies would swamp a press release
feed, which is why it's separate rather than another entry in `FORM_TYPES`.

One subtlety: EDGAR's type filter is a prefix match, so querying `4` also
returns `40-F` and `424B*`. Entries are filtered against
`INSIDER_ALLOWED_FORMS` using the form type EDGAR reports per entry, so those
collisions are discarded rather than mis-routed.

**`MAX_POSTS_PER_RUN`** — flood guard, default 40 (insider channel: 25). Sized
for earnings season, when ~10 companies each produce an 8-K, a 10-Q and an IR
item within a short window.

Two different outcomes, easily confused:

- **Beyond the cap** — marked seen, never posted. Deliberate. A backlog must not
  queue up and drip into the channel for hours. **Both channels now name what
  went**, one line per item up to ten. Until 2026-09-09 (press) and 2026-09-10
  (insider) they said nothing at all, and on the insider side the count could
  not even be reconstructed: the earlier "new insider" figure is taken before
  the age floor, and the age-floor line merges press and insider into one
  number. A 25-item day and a 60-item day printed the same single line.
- **Failed to post** — un-marked and retried on the next run. Also deliberate;
  see the rate limiting note below.

### A feed id is recorded with its company

Feed and site-reader items are stored in `seen` as `TICKER:id`, for example
`VIP:9651`. EDGAR items stay as bare accession strings: those are unique
everywhere, and one that concerns two roster companies is one filing.

**Until 2026-12 feed ids were stored bare, and it almost certainly lost a
release.** The platform behind BKKT, BTDR, CIFR, GLXY, IREN and VIP numbers its
releases, and the ranges overlap. BTDR's `9446` was recorded on 2026-08-10.
Vulcan's own `9446` came out between about 10 and 18 August, matched it, and
did not post, with nothing in the log. Which company each id belonged to is
worked out from the order of ids in old versions of `state.json`, because the
run log has expired.

**The changeover.** About 345 bare feed ids were still in the list, which takes
in about ten new ids a day, so they leave slowly. A bare id counts only for an
item published before `feed_ids_keyed_from`, a time `state.json` records on the
first run with the new keys:

- Nothing already posted is reposted, because it was published before then.
- A release published later cannot be swallowed, because it was never recorded
  bare and any match belongs to another company.
- `MAX_AGE_DAYS` later the rule has no effect on posting. A feed that was
  refused for weeks and answers again is limited by the age floor alone, and
  what it posted before the outage is too old to post twice.
- The gap that is left: a release published before that time and first read
  after it can still match another company's bare id, for `MAX_AGE_DAYS`.
- An item with no date counts as published before. It could not post anyway.

A release recognised by its bare id is recorded again under its new key, so
the first run logs about 180 items `already recorded under an older id`. A feed
that answers again later logs its own.

**A rename does not repost anything**, provided the old symbol is moved into
`alt_symbols` in the same edit that changes `ticker`, as
[watchlist.md](watchlist.md) already asks. The id is also looked up under each
former symbol.

**The cap still fits.** `seen` keeps at least 1,000 ids and has to cover
`MAX_AGE_DAYS`. The busiest seven days since August added about 330, so the
oldest id is about three weeks old at worst and usually about three months.
A prefix does not change the count.

### One filing listed under two roster companies posts once

EDGAR lists a filing under every party to it, so one by HUT about ABTC arrives
from both indexes with the same accession number. `one_per_filing()` keeps one
copy, for the company the filing is about. EDGAR gives a file number to one
side only: on a 13D/G or a 144 that is the company concerned, on Forms 3 and 4
it is the filer. Read on 2026-12-22 across all 22 indexes, where two filings of
tracked forms are listed twice: a `SCHEDULE 13D` and a Form 3, both HUT about
ABTC. Both copies share one id, so recording either records both.

It runs **after** the first-run suppression. If the company concerned was added
that day, its copy is suppressed and the other company's still posts. The other
order would lose the filing from both.

### A filter change only ever applies forward

Everything fresh is marked seen **up front**, before any filter runs. That is
what stops a backlog re-flooding the channel, and it is correct. Its cost is
invisible until it surprises someone:

**A filing passed over by a filter is already in `state.json`, so widening that
filter later can never reach it.** It will not reappear as a candidate on the
next run, or any run.

This is not a defect and needs no fix. It is a property worth knowing, because
the natural expectation after relaxing a filter is that the newly-qualifying
filings from the recent past will show up — and they will not, with nothing in
the logs to say why.

The case that established it: NUAI filed a `4.02` restatement on 2026-07-30. A
scheduled run marked it seen, then dropped it at the exhibit filter. When
`ALWAYS_POST_ITEMS` was added five days later — while the filing was still
inside `MAX_AGE_DAYS` — it did not appear, because its uid was already in
`state.json`. Establishing that took a full end-to-end trace; "it did not
appear" was the symptom, not the explanation.

So when a filter widens, expect the effect to start with the *next* qualifying
filing. Recovering an earlier one means editing `state.json`, which is
bot-written and guarded by the pre-commit hook — see
[local workflow](local-workflow.md). Posting it by hand is usually the better
answer.

## Seven feeds refused this client on 2026-10-09, and the log said the wrong thing

**BGDE, BKKT, BTDR, CIFR, GLXY, IREN and VIP all began returning HTTP 403 on the
same pass, 2026-10-09T14:17, and have failed every pass since.** Dated from
`state.json`'s own history: the failing set changed to exactly those seven at
that commit and never recovered. By 2026-10-30 each sat at 610 consecutive
failures.

Measured across all nineteen IR sources from a separate machine on 2026-10-30:
the same seven return 403 and the other twelve return 200. Nineteen for
nineteen. So this is **source-side**, not a code change and not specific to the
runner. Six of the seven are one investor-relations platform (the
`*/rss/news-releases.xml` endpoints); the seventh is GlobeNewswire.

A real browser loads all of them. These hosts have started refusing
non-browser clients.

### THE PIN IS CORRECT. DO NOT GO LOOKING FOR A NEW URL.

This is the part worth writing down, because an hour was spent on it.

`watchlist.BGDE.ir_feed` points at
`globenewswire.com/rssfeed/organization/z9WJvxXYqqA-t7lWEcsvqw==`, which is
Mawson Infrastructure Group's organisation ID. BGDE *is* the renamed Mawson, so
the ID looks stale. It is not. Loaded in a browser that feed returns
`<title>Big Digital Energy, Inc.</title>`, a `lastBuildDate` of
`Thu, 22 Oct 2026 20:01:00 GMT`, and as its first item the release that went
unposted. **GlobeNewswire renamed the organisation in place and kept the ID.**

Two plausible cross-checks said otherwise, and both were wrong:

- GlobeNewswire's organisation *search* page returns "No articles were found"
  for that ID. That page takes a **name-based** token
  (`Big%2520Digital%2520Energy%CE%B4%2520Inc%C2%A7`), not the opaque feed ID.
  Two namespaces, and feeding one to the other produces a confident empty
  result.
- `globenewswire.com/rss/list` offers feeds by subject, industry and location
  and **no per-organisation option**, which reads as the feature having been
  retired. The per-organisation endpoint works fine.

CLAUDE.md's rule applies exactly: a plausible cross-check can confirm the wrong
answer, and two of them agreeing means nothing when both rest on the same
mistaken premise.

BGDE's own newsroom is no help either. `bigdigital.energy/news-media/press-releases/`
answers 200 but its HTML carries none of the headlines: the list is a
**QuoteMedia `qmod` widget** rendered client-side from QuoteMedia's API. There
is no server-rendered page to scrape and no feed declared on the domain.

### Why the log pointed the wrong way

`parse_feed` printed `HTTP 403` and then returned the same empty list it
returns for a URL that is not a feed. The caller saw an empty list and
concluded:

```
BGDE: NO FEED — needs a scraper or manual URL
```

for 610 consecutive passes, while the feed was live, correct, and carrying the
missing release. The truth was on screen one line above and the conclusion
buried it. Acting on that line means hunting a replacement URL, which is what
happened.

`parse_feed` now returns `FeedRead(entries, status)` and `feed_verdict` turns
that into one of three sentences:

| status | verdict |
|---|---|
| 401, 403, 429, 451 | `REFUSED` — reachable, will not serve us, re-pinning changes nothing |
| 200 with no entries | `EMPTY` — the URL resolves and is serving nothing |
| anything else | `NO FEED (<reason>)` — needs a scraper or manual URL |

`feed_verdict` lives outside `collect_all` so it can be tested at all. The
branch was inline, and inline is why the wrong wording survived 610 passes;
`pushpin.cap_halts` was extracted after the same kind of bug.

Discovery is also skipped on a refusal. `discover_feed` re-fetches the same
host looking for a `<link rel="alternate">`, which cannot work when that host
is refusing this client and doubles the request rate against something that has
just said no.

### What this cost, and what is still open

**"Big Digital Energy to Release Third Quarter 2026 Results November 5th",
2026-10-22 16:01 ET**, was issued thirteen days into the outage. BGDE filed no
8-K in that window, only proxy materials, a Form 4 and a 13D/A, so the EDGAR
path had nothing to pick up either. Both routes were closed.

`report_feed_health` did its job and fired once. It alerts **once per episode,
not once per run**, deliberately, so there was one ops notice around 10-09 and
silence for three weeks. Its own docstring describes the previous BGDE outage
being found "22 hours later... only because an expected release never
appeared". Same source, same way of finding out, three weeks instead of 22
hours. A latched alert makes a six-week outage look identical to a resolved
one.

Still open, and a policy question rather than a bug: these seven sources have
chosen to block automated clients. Disguising the client to get past that is
circumvention and is deliberately not done here. The options are each
platform's documented or permitted feed, relying on EDGAR alone and accepting
that wire-only releases are missed, or asking the providers for access.
`MARA`'s feed is separately **stale** (parses cleanly, newest item 84 days old)
and `DGXX` returns 403 from its CMS API, so nine of nineteen IR sources are
degraded. (DGXX answered again on 2026-12-16, after about seven weeks in which
nobody was told. See the next section.)

## What the ops channel is told

Everything here goes to `WEBHOOK_URL_OPS`, never to the public channels.
Written 2026-12-22, after a review found four ways of losing items that left a
green run and at most a count in the log.

| What happened | Rule |
|---|---|
| A source gave nothing on 2 runs in a row | One notice per episode. Everything that goes dark on the same run shares one message |
| It answers again | One notice, naming what it published meanwhile that is now over 7 days old and will not post |
| Items could not be posted to Discord | One notice per item, not per retry |
| A post went out and Discord never answered | One notice asking you to look in the channel |

**A source is a feed, a site reader or a company's EDGAR index.** Records are
in `state.json` under `feeds`: `MARA`, `DGXX site`, `MARA EDGAR`. The site
readers and EDGAR were left out until 2026-12-22, and DGXX then answered 403 on
over 900 passes from 2026-10-28 to 2026-12-16 with no notice. New records start
at zero, so the first run after that change could not raise anything. If EDGAR
serves nobody, the message says so once and does not list twenty-two names,
even if the outage began halfway through a sweep.

**The EDGAR sweep stops after three companies in a row that could not be read**,
and counts the rest as unread. A company that hangs costs 44 seconds, so asking
all of them would outlast the 780 seconds a pass is allowed, and a killed pass
saves no counters: the notice could never be sent in the case it is for.

**A notice counts only once Discord has taken it.** An outage notice that fails
is tried again on the next pass. So is a recovery notice, whose text is kept in
`state.json` under `ops_pending`, last three only, because the releases it
names cannot be worked out a second time.

**EDGAR not answering is no longer "no filings returned".** `company_filings()`
returns `None` for a failed read and `[]` for an answer that lists nothing, and
a 429 or 503 is printed with its status. On 2026-11-20 MARA and CLSK were
reported as having no filings when each had used up its retries.

**The recovery notice names losses.** On 2026-11-03 seven feeds came back after
682 failed reads and the log said `26 item(s) older than 7d`. Among them were
the Q3 date announcements of IREN, BGDE, BKKT and BTDR. Now each is listed as
ticker, date and title, newest first, as many as fit in Discord's 2,000
characters and then a count; the log has all of them. Two things keep an
already posted release off the list: only items absent from `seen` qualify,
under either id form, and an item already over the limit when the source went
dark is left out, because ids are evicted from `seen` and an old release then
looks new. The second needs the start of the outage, which is recorded as
`since` from this change on. For an outage already open at that point the
notice says the start is unknown.

GLXY is the exception to "never posted": an item its feed missed may have
posted from its newsroom. One read from there since 2026-12-22 is matched by
title and left off the list. For anything earlier the notice carries the caveat.

**When Discord will not take posts.** `post()` tries three times, 2 and 4
seconds apart, on a 5xx or a failed connection. After three posts in a row that
Discord did not serve, the rest of the batch is left for the next run, because
a pass killed at 780 seconds saves nothing. Failed items stay out of `seen`.
**A read timeout, or a connection dropped after sending, is different.** The request had gone out, so it is not
repeated, in this run or the next: it stays recorded and ops is asked to look.
That is the one place posting risks a miss rather than a duplicate, and
at most three posts per channel can end that way in one run.

**A run in which Discord confirmed no post at all is marked failed**, which is what makes
`failure-notice.yml` fire. The script saves state and exits with status 3, and
the poll loop in `monitor.yml` commits the state on 3 as it does on 0, then
counts the pass as failed. Any other status still persists nothing.

## Coverage

| Company | CIK | IR feed |
|---|---|---|
| MARA Holdings | 0001507605 | Equisolve |
| CleanSpark | 0000827876 | Q4 Inc |
| Bakkt, Inc. | 0001820302 | gcs-web |
| New Era Energy & Digital | 0002028336 | Q4 Inc |
| IREN Limited | 0001878848 | gcs-web |
| Vulcan Infrastructure and Power | 0001844971 | gcs-web |
| DarkHorse Technologies | 0001591956 | **Newsfile** (the wire, not the newsroom) |
| Soluna Holdings | 0000064463 | WordPress (`/news/feed/`) |
| Big Digital Energy | 0001218683 | **GlobeNewswire** (the wire, not the newsroom) |
| WhiteFiber | 0002042022 | **investorroom** (separate IR host) |
| Digi Power X | 0001854368 | none — **CMS API**, see below |
| TeraWulf | 0001083301 | Equisolve |
| Hut 8 Corp | 0001964789 | none — **scraped**, see below |
| Cipher Digital | 0001819989 | gcs-web |

The IR platforms use different feed conventions:

- Equisolve: `/news-events/press-releases/rss`
- Q4 Inc: `/rss/pressrelease.aspx`
- Notified / gcs-web: `/rss/news-releases.xml`
- Newsfile (a wire, not an IR platform): `feeds.newsfilecorp.com/company/<id>`

Note that IR platforms migrate. Bakkt moved from Q4 to gcs-web, which broke
its feed URL with a 404. If a previously working feed starts failing, check
whether the site changed platforms before assuming the feed was removed.

Soluna is plain WordPress. Its press releases live in the `/news/` archive
(feed at `/news/feed/`), while the site-root `/feed/` is a near-dormant blog
feed. Autodiscovery finds the latter, because the archive's own feed isn't
declared in the page HTML — so the correct URL had to be set explicitly.

SpaceX is Q4 as well, despite a newsroom URL of `updates/default.aspx` that
reads like a fourth platform. `default.aspx` is Q4's page naming.

Bitdeer is the counter-case to the conventions above. Its newsroom is
`/news-events/news-releases`, one word away from the Equisolve shape, and
`/news-events/news-releases/rss` **returns nothing** — the feed is the gcs-web
one at the host root. **The newsroom path does not identify the platform.**

DarkHorse (then Sphere 3D) moved to a new site on 2026-09-10 and its feed moved to **the wire,
not the newsroom**. That is the same answer BGDE has, and it needs saying
because the obvious answer is wrong.

**`darkhorse.inc` is not a source.** `/investors` and `/` both return the same
904 bytes, ending in `<div id="root"></div>`: a client-rendered React shell
with no server-side content and no feed autodiscovery. Its `/api/investors`
endpoint serves SEC filings and a stock quote, both of which EDGAR already
gives us, and no press releases whatsoever. The four release links the page
displays are **hardcoded constants in the JavaScript bundle**, so a scraper
would return four undated items and break on the next rebuild.

The old `sphere3d.gcs-web.com` feed did not move, it died: the whole host
answers 401, site root included, across six header sets.

**Checked against the newsroom page, not against today's date.** Newsfile's
company page for id 1705 lists 20 releases with a newest of 2026-09-08. The
feed returns 10 entries, newest 2026-09-08 16:05 -0400. They agree to the day.
The channel is titled "Sphere 3D Corp. News Releases", every entry is this
company, and every one carries a parseable `pubDate` and a stable `guid`, so
none can mint the epoch-zero timestamp that drops an item silently in all three
health checks.

**No `HOST_HEADERS` override, and that is a measurement rather than an
omission.** All six header sets get 200 with byte-identical responses from
`feeds.newsfilecorp.com`. On `www.newsfilecorp.com`, where the release bodies
live, a feed-reader UA gets **202 and zero bytes** while the other five get
200; we do not send that UA, but it is worth knowing the host discriminates.

**One item posts on restore.** Only the 2026-09-08 release falls inside
`MAX_AGE_DAYS`, and that is the release behind the 8-K that never reached the
channel. The other nine are 16 to 117 days old and the age floor drops them,
which is the behaviour measured when three feeds were added at once in commit
`20a42ac`: four posts out of sixty new.

**The ticker changed from `ANY` to `DRK` on 2026-09-17** and this feed did not
have to: Newsfile keys by company id, not by ticker.


Applied Digital's platform returns **byte-identical responses for `/rss`,
`/rss/news-releases.xml` and `/rss/pressrelease.aspx`** — 7,741 bytes each. It
serves the feed for anything under `/rss`, so on that platform a constructed
URL that works today is not evidence the platform means it. Record the
autodiscovered URL, not the one you guessed correctly.

### Two rules for adding a feed

Both come from failures, and both are cheap.

**Never rank feed candidates by newest item.** Discovery on `ir.bitdeer.com`
returned two feeds, and picking the freshest chose `/rss/events.xml` over
`/rss/news-releases.xml` — because an events calendar carries **future-dated**
entries, in that case an earnings call two days out.

That is not a near miss that happened to go wrong. **An events feed will look
newer than a press-release feed permanently, by construction**, so the metric
is not noisy — it is inverted, and it fails hardest on exactly the companies
that publish most regularly. The wrong URL would have entered the roster with
a date beside it that looked like evidence. If feed selection is ever
automated, the tiebreak must be what the feed *is*, never how fresh it looks.

**Check a candidate feed against the newsroom page it claims to mirror, not
against today's date.** One extra fetch, and it is the difference between the
two DGXX dead feeds being caught and being adopted. A feed abandoned when a
company changes wire keeps serving its last items at HTTP 200 forever, so
"newest item is 30 days old" reads as healthy for the first ninety days;
"newest item is 30 days old and the newsroom published yesterday" reads as
dead immediately.

Of the three feeds added on 2026-08-08, APLD and BTDR matched their pages to
the day. **SPCX could not be checked** — its newsroom ships zero dates in the
delivered HTML — so it went in with that recorded in `watchlist.py` rather
than rounded up to the same confidence as the other two.

### Four ways a company is covered

Eighteen of nineteen are now read from something faster than EDGAR. Five
publish no feed on their own newsroom, and each turned out to be a different
problem, so there are four mechanisms rather than one:

| Mechanism | Companies | Source |
|---|---|---|
| **Own IR feed** | thirteen | the company's own newsroom RSS |
| **Newswire feed** | BGDE | GlobeNewswire's organization feed |
| **Separate IR host** | WYFI | `whitefiber.investorroom.com` |
| **Scrape** | HUT, GLXY | server-side HTML, `scrape_hut8()`, `scrape_galaxy()` |
| **CMS API** | DGXX, ABTC | public Strapi / Sanity, `read_dgxx()`, `read_abtc()` |

**All nineteen are now covered.** ABTC was the last holdout and was recorded as
EDGAR-only for three days on a true observation with a wrong conclusion: its
list is a client-rendered infinite scroll with no date-adjacent-to-title
structure, so the cheap scrape does not apply. **That is a fact about the page,
not about the source.** The list is backed by a public Sanity dataset — see
`read_abtc()` — which is the DGXX shape and strictly better than a scrape.

The two routes that did not work are worth recording, because both look
plausible and one nearly got built:

- **Slugs.** They carry the headline text, so a title is recoverable. A date is
  not: 28 release slugs against **3 distinct dates** in the delivered markup.
  Pairing those by proximity is guesswork rather than a hard parse.
- **Sitemap `lastmod`.** 28 release pages with 24 distinct values, so not the
  single-rebuild-stamp trap that makes `digipowerx.com/sitemap.xml` useless.
  But against ABTC's own 8-K dates the median gap is 4 days and the worst is
  21. **That cross-check is inconclusive rather than damning** — ABTC has 167
  8-Ks, so "nearest 8-K" is too dense a baseline to be discriminating, and the
  worst rows are earnings-*scheduling* announcements that plausibly have no
  8-K at all. It is moot either way: Sanity supplies a real publication date.

**The lesson took four attempts to learn: a newsroom with no readable HTML does
not mean there is no feed.** Three of those four had a machine-readable source
somewhere other than the company's own domain — a newswire, an IR platform, a
CMS backend — and checking the company domain alone is what kept concluding
otherwise. BGDE and WYFI were both written off twice before anyone followed a
reference off-domain.

**It has now happened three times — BGDE, WYFI, GLXY — and the sharper form of
the rule is not "check other hosts". It is that THE REFERENCE IS USUALLY
ALREADY IN FRONT OF YOU.**

Galaxy is the case that makes it concrete. `www.galaxy.com` was swept
thoroughly and written off as having no feed, and a scraper was built. The
release that motivated re-opening it — the ERCOT 830 MW Helios approval — was
sitting on the page the whole time with
`href="https://investor.galaxy.com/news-releases/..."`. The IR host was in the
markup being parsed. `investor.galaxy.com/rss/news-releases.xml` is a standard
gcs-web feed and had been there all along.

So the check is cheap and specific: **enumerate the distinct hosts the newsroom
links out to, and probe each one.** A company that publishes through an IR
platform links to it from somewhere, because that is what the platform is for.

**And autodiscovery is necessary, not sufficient — the rule above overstates
it.** It says autodiscovery first because that is what found WYFI, which is
true and is why it stays first. But on `investor.galaxy.com` autodiscovery
finds **nothing at all** — no `<link rel="alternate">`, no RSS anchor anywhere
on the page — and only probing the known platform host-paths found the feed.

That matters because a method that worked once, stated as *the* method, is what
stops the next person looking further. **Autodiscovery finding nothing is not
evidence there is no feed. Run the host-path list too, and only then conclude
absence.**

#### WhiteFiber — found by autodiscovery out of a shell

The Webflow page carries no headlines, but it references an IR platform host,
and that host declares a feed in a `<link rel="alternate">`. Nothing on
`whitefiber.com` says a feed exists.

#### Digi Power X — read from the CMS behind the newsroom

DGXX is the only company with no feed anywhere: not on its own domain, and not
on either wire it has used. It moved from GlobeNewswire to ACCESS Newswire
around January 2026, and ACCESS's only advertised feed is a marketing blog of
144 posts about writing earnings-call scripts.

Its newsroom is a Next.js shell backed by a **public Strapi CMS**, which
`read_dgxx()` reads directly — 197 releases reaching back to 2020. A JSON
contract is more stable than scraped markup, but this one sits on weaker
ground than any other source here, and the code says so.

**Two query parameters are load-bearing.** Neither announces itself if dropped:

| Parameter | If omitted |
|---|---|
| `sort=date:desc` | The default order is **not** by date — unsorted page 1 returns a 2025 item first. Taking the first row as newest would be wrong and would look right. |
| `populate=*` | `pdf_file` is absent from the default field set, so every item parses fine and has nothing to link to. |

**Items link to a PDF**, and the post label says so — `DGXX · IR newsroom
(PDF)` — because every other item in the channel opens a web page and a reader
should know before clicking.

That is not a preference. There is no `slug` field (Strapi answers
`400 Invalid key slug`), and reconstructing the web URL as
`slugify(title) + "-" + documentId` resolves only **6 of 8** recent releases —
the failures being titles containing double spaces. Worse,
`digipowerx.com` **soft-404s**: a wrong release URL returns HTTP 200 with the
wrong content, so a bad link would be indistinguishable from a good one in
every log line. The PDF URL is *present in the payload* rather than
reconstructed, covers 8 of 8, and can be checked per item.

**Three distinct failures, three distinct log lines.** DGXX's median gap between
releases is 8 days, so a silent failure would sit a long time before anyone
wondered:

```
  DGXX: FETCH FAILED (ConnectionError) — the CMS host did not respond...
  DGXX: EMPTY RESPONSE — HTTP 200 with 0 items...
  DGXX: STALE — 25 items parsed but the newest is 141d old (limit 90d)...
```

The staleness limit is **90 days**, chosen from DGXX's own history rather than
intuition: across the last 24 months it published 75 releases with a median gap
of 8 days, a 90th-percentile gap of 20, and a longest gap of **34**. Ninety days
is about 2.6x that worst observed case — deliberately generous, because a
warning that cries wolf gets ignored, which is the same reasoning that put the
obsolete forms in `DRIFT_IGNORE`.

Since 2026-12-22 there is a fourth, for rows that arrive and do not survive:
`PARSE FAILURE: 25 row(s) arrived and none had a title`. Before it, a renamed
title field printed `DGXX: 0 items (CMS API)` and nothing else. `read_abtc()`
applies its floor of 5 to finished items the same way.

**The hostname is the weak point.** `thankful-miracle-1ed8bdfdaf.strapiapp.com`
is a Strapi Cloud default, not a contract on the company's own domain. A
redeploy would move it and nothing would announce that — the same silent shape
as a wire migration. That is what the FETCH FAILED line exists to name.

### Critical: the staleness check

The loud failures were always handled — a fetch error, a non-200 and a parse
error each log distinctly. **The quiet one was not**: a source returning HTTP
200 with valid content, correct timestamps, and nothing new for months.

Two sources failed exactly that way in a single day, both below. A company
changing IR platform, changing newswire, or having a feed quietly retired all
produce the same shape, and none of it shows up in a log.

**No fixed horizon works**, because cadences differ by an order of magnitude
across the roster — measured, with same-day items collapsed:

```
NUAI  5d   IREN  6d   WYFI  6d   SLNH  7d   MARA  8d   DGXX  8d   WULF  9d
BKKT 13d   BGDE 13d   CIFR 14d   VIP  15d   DRK  15d   CLSK 15d   HUT  18d
```

So every source is judged against **its own median gap** — the principle the
rest of the repo uses for every metric. One check covers the feeds, the scraper
and the CMS reader alike:

```
fire when age > max(6 x median_gap, 60 days, explicit override)
```

**The multiple and the floor do different jobs.** The multiple makes slow feeds
wait longer than 60 days — CLSK, VIP and DRK fire at 90d, HUT at 111d — because
a flat floor would fire on them during an ordinary lull. The floor stops fast
feeds firing during a normal quiet spell: at 6x alone NUAI would fire after
**30 days**, which is an unremarkable month for a company that usually publishes
weekly.

**Calibration.** 6x is the tightest multiple with no false positives across all
fourteen live sources. The worst healthy source sits at 5.0x; the dead control
at 31.8x.

| multiple | false positives | catches the control |
|---|---|---|
| x4, x5 | NUAI | yes |
| **x6** | **none** | **yes** |
| x8 and above | none | yes |

**These numbers are reproducible, not folklore.** `calibrate_staleness.py`
measures every source's cadence and prints the table above from live data.
Re-run it after adding or removing a source, when a source is found to have died
quietly, or when a STALE warning turns out to be a false positive:

```bash
gh workflow run "Calibrate staleness"
```

It measures every feed and every site reader the monitor uses, and
`test_calibrate_staleness.py` fails if the monitor gains one it does not. A
source that did not answer is named as not measured. **If no control answered,
no multiple reads `OK`**; it reads `?`, because nothing was there to be missed.
Until 2026-12 that case printed `OK` with `controls missed: none`.

It is read-only, dispatch-only and needs no secrets. It carries the dead
GlobeNewswire feed as a permanent control in `KNOWN_DEAD` — a detector that
stops firing on that is broken, and one control is thin, so a second dead source
is worth adding there rather than only noting.

**Same-day items are collapsed before measuring**, and this is load-bearing
rather than tidiness. Uncollapsed, HUT's median reads 5.5d instead of 18d and
MARA's 4.4d instead of 8d — a single burst would drag the median down until an
ordinary quiet spell looked like a failure.

**Thin samples get their own state.** Below four distinct publication days the
check reports `insufficient history to judge staleness` rather than passing
silently. A median from two gaps is not evidence.

**DGXX carries an explicit 90-day override.** The shared check would compute 60d
from the 25 items it fetches; the override comes from the full 197-item history
— 75 releases over 24 months, longest observed gap 34 days. Better evidence than
the window, so the check takes the larger of the two.

It logs and returns. It never raises and never suppresses items: a stale source
may simply be quiet, its items still deduplicate normally, and one source going
dark must not affect the other thirteen or the EDGAR sweep.

`probe_body_dates.py` is the second maintenance tool, dispatched by hand
through **Probe body dates**. It collects the same IR sources, selects every
announcement whose title carried no parsable date, fetches each body and
prints the candidate dates it found, grouped by whether the title named a
forthcoming event. It exists because the same measurement inside the monitor
was gated on items new in a run and fetched nothing for as long as it lived
there: the twenty undated announcements had all been seen already. Read-only,
no secrets, no state, no commit.

**What the first run measured, 2026-08-12.** 221 items collected, **20 undated
announcements selected — the same 20 the monitor logs**, so the two populations
agree. Zero failed fetches.

| label | one | several | none |
|---|---|---|---|
| advance notice | 1 | 5 | 0 |
| scheduled + results | 2 | 4 | 0 |
| not scheduled | 4 | 4 | 0 |

Read alone that says a rule is not possible: advance notices sit in *several*,
not *one*. **The counts were the thing that misled.** Every scheduled body opens
with its own dateline, and `candidate_dates` dropped a date only when
`when < released`, so the release date itself survived as candidate one.

The filter now excludes it, and the second run of the same twenty rows measured
— **before payload recovery; see below for the run after**:

| label | one | several | none |
|---|---|---|---|
| advance notice | **5** | **0** | 1 |
| scheduled + results | 2 | 2 | 2 |
| not scheduled | 3 | 1 | 4 |

**So the scheduled-event gate does discriminate.** Five of six advance notices
offer exactly one forward date and none offers several, while the other two
populations scatter across all three buckets. One date that every press release
carries had hidden that completely.

The sixth advance notice is HUT's, and the first explanation recorded here
was wrong in every particular. It said hut8.com served no release body, that
the date was never in the response, and that no body-reading rule could ever
recover it. **The date was in the response the whole time, and
`announcement_body` was deleting it.**

hut8.com server-renders its article into a `__NUXT_DATA__` JSON payload
rather than into markup, and the extractor stripped `<script>` blocks before
reading. Replaying that pipeline over the page's 121,286 bytes yields exactly
1,227 characters, the figure logged here, which is the furniture: headline,
"Posted Jul 13, 2026", and a signup form. The payload holds two dates, the
dateline and **August 4, 2026**, so once the dateline is discounted the body
offers exactly one forward date.

**Two checks agreed the body was absent, and both were blind the same way.**
The probe's own fetch and a WebFetch of the same URL each render to text
before anyone sees them, so each dropped the payload for the same reason.
Agreement between two readings of the same blind spot is one reading.
`page_text.extract_text()` now recovers payload strings, and the fix is not
HUT-specific: any source that ships its article as JSON is readable.

Both tables above are probe runs. The first reading of the second table was
arithmetic done by hand on the printed rows, and it agreed with the measurement
exactly — which is not evidence it was sound, only that it was lucky. It was
re-measured before it decided anything, per the `CLAUDE.md` trap about numbers
true of something adjacent to the question.

**The run after payload recovery, probe run `31636891110`.** HUT moves from
`none` to `one`, carrying `2026-08-04`; its `chars` column moves from 1,227 to
3,060. Advance notices now read:

| label | one | several | none |
|---|---|---|---|
| advance notice | **6** | **0** | **0** |

The **5 | 0 | 1** table above is the pre-payload-recovery measurement; this
table is what replaced it, not an additional data point sitting alongside it.

Two things about the comparison are worth recording, because a reader diffing
the two runs' `chars` columns would otherwise have to re-derive them:
**BKKT gained 38 characters** across all three of its rows — `"Show All"`,
`"Hide All"`, `"Choose from list"`, UI labels present in its own payload that
carry no date, not new prose the fix invented. And **GLXY and one MARA row
lost characters while a new BGDE row appeared** between the two runs — the
live pages changed in the interval, which is drift the probe is exposed to on
every run, not an effect of this change. The `chars` column is a diagnostic,
never the check.

### Two dead sources that parse perfectly — both DGXX

Recorded because each looked like a solution, and one check caught both.

**The old GlobeNewswire organization feed.** Alive, valid XML, 20 items, every
one with a resolvable uid and a parseable timestamp. Nothing newer than
**2025-12-24**.

**`digipowerx.com/sitemap.xml`.** Lists **100 individual release URLs** — which
is exactly the per-company index ACCESS Newswire fails to provide, served as
plain dated XML. But every `lastmod` is the identical value
`2026-06-13T18:43:20`, a site-rebuild stamp rather than a per-release date; none
of five probed releases from 2025-12 onward appears; and 70 of the 100 slugs
predate the March 2025 rename from Digihost.

**Check the newest entry date before anything else.** It is the single check
that caught both, and neither would have announced itself any other way. A
source returning 200 with well-formed, correctly-timestamped, entirely obsolete
content is the hardest failure in this component to see.

**Hut 8 renders server-side and is scraped** — see below.

**Big Digital Energy is read from the newswire instead of the newsroom.** Its
own page is a QuoteMedia widget and unreadable, but it distributes through
GlobeNewswire, which publishes a per-organization feed. That is better than
scraping the mirror would have been: the wire publishes first and the newsroom
mirrors it, so the feed is the earlier source as well as a structured contract
rather than markup that can move.

### Reading a newswire feed instead of a newsroom

BGDE is the only entry of this kind, and it does not behave like the other ten.

- **The token is opaque.** `/rssfeed/organization/z9WJvxXYqqA-t7lWEcsvqw==` is
  not derivable from the company name. It has to be read off an individual
  release page, where GlobeNewswire embeds a "Subscribe via RSS" control.
  Organization pages carry no feed link and no autodiscovery, and `/RssFeed` is
  the global firehose of every publisher — mostly law-firm and paid promotional
  items, and useless here.
- **One token spanned the rename.** The same organization holds the Mawson
  Infrastructure releases and the Big Digital Energy ones.
- **It was checked for third-party content.** All 20 items are BGDE's own
  releases, so nothing needs filtering. A wire feed carrying paid or syndicated
  items would have changed the calculation.

**Check the newest item date before trusting any wire feed, and check which
wire the company uses now.** DGXX is the case that proves both. Its
GlobeNewswire feed is alive, parses cleanly and returns 20 items, none newer
than **2025-12-24** — the company moved to ACCESS Newswire around January 2026.
Adding that feed would have produced one that looks healthy in every log line
and reports nothing new forever: the same failure class as the `SC 13D` prefix,
and harder to spot, because the feed itself is not broken.

**A company can change wire the way it changes IR platform — but this failure is
silent where the platform one is loud.** Bakkt's move from Q4 to gcs-web broke
its feed URL with a 404, which announced itself. A wire migration leaves the old
organization feed serving its old items indefinitely: HTTP 200, valid XML, a
resolvable uid and a parseable timestamp on every entry. Nothing in a log
distinguishes it from a company that has simply stopped issuing releases.

Wire items are **not** deduplicated against the matching EDGAR filing, and that
is deliberate. A wire release and its 8-K are two different things about the
same event; the wire arrives hours earlier, and collapsing them would discard
the latency that makes the feed worth having.

### Galaxy is scraped too, and the page mixes four kinds of card

`galaxy.com/newsroom` has no feed — autodiscovery, footer anchors, every
platform path on this roster and the host roots were all tried on 2026-08-08 —
and its releases render server-side. So it is the HUT case, and
`scrape_galaxy()` is the HUT treatment.

Two things about the page shape the code:

**The card structure defeats regex pairing in both directions.** A ~1,500
character `<picture>` block of `srcset` variants sits between each card's
anchor and its text, so a date-to-title window small enough to be safe finds
nothing and one large enough reaches into the next card. The scraper walks
**forward from each anchor to the next anchor** and reads the block between.

**Document order is not date order, and here that is observed rather than
guarded against in the abstract.** In the 2026-08-08 fetch a `January 15, 2026`
card sat at byte 93,171 and an `August 07, 2026` card at 99,430 — the older one
first, because a media block precedes the release list. `rows[0]` was a newest
item that day by luck.

**Announcements are collected, and media cards that link to Galaxy's own IR
host:**

| | kept |
|---|---|
| `/newsroom/<slug>` | **yes** — the releases |
| `/newsroom/videos/<slug>` | no — excluded by the slug pattern, not a list |
| `/insights/research/<slug>` | no — weekly research briefs, editorial |
| `newsroom-media` card on `investor.galaxy.com` | **yes**, when the IR feed did not answer |
| `newsroom-media` card on any other host | no, another outlet's article or a wire copy |

**The media block mixes Galaxy's own releases with write-ups about Galaxy, and
the link's host is what separates them.** Posting another outlet's article as a
company release is the worse failure, so every other host stays out. Until
2026-12 the whole block was skipped because the IR feed carries those releases.
That feed has refused this client since 2026-10-09, so for that time neither
route delivered them.

**The cards are a stand-in for the feed, never a second copy of it.** When the
feed answers, the cards stand down.

**One release can arrive three ways under three ids**: an announcement, a card
and a feed item, each of which comes and goes. `mark_twins()` gives every copy
its link and its exact title with its date as extra ids, and all of them are
recorded whichever copy posts. So the second copy stays quiet in either order,
whether or not the first is still on the page. **What still posts twice** is a
copy that was retitled, is dated more than a day from the other, or has no
readable date, unless the two links agree. That the feed spells its links the
way the cards do has not been checked against a live feed.

**No backlog on the first run.** The cards are new ids for an established
company, so the first-run rule does not cover them. `MAX_AGE_DAYS` does: a card
more than seven days old is recorded and not posted.

**`GLXY site` is healthy only if an announcement was read.** Cards on their
own mean the announcement markup moved, and ops is told.

The run logs how many cards of each kind it skipped, so a short list is not
read as a short page.

### Hut 8 is scraped

`hut8.com` publishes no feed either — none linked from the press releases page,
no RSS entry under investor resources — but its releases render **server-side**
and come back complete in a plain fetch. `scrape_hut8()` reads
`/news-insights/press-releases` and yields items in exactly the shape
`collect_ir()` produces, so they rejoin the same dedupe and posting path and
nothing downstream knows the difference.

This closes a **latency gap, not a blind spot**. Everything material reaches
EDGAR as an 8-K eventually; the scraper gets it hours earlier.

Three properties of that page shape the code, and each would be a bug if
assumed away:

| Property | Consequence |
|---|---|
| Two overlapping lists — "Featured" and "All" — with the same release in both | Deduplicate by URL. 11 anchors currently yield 9 unique items. |
| Document order is not date order; the featured block mixes recent with old | Parse `Jul 20, 2026` and sort. Never trust position. |
| Hrefs are **relative** despite looking absolute in a browser | `urljoin` before using the URL as a dedupe key. |

Both blocks label their parts `class="date"` and `class="title"`, but the
featured block wraps them in `<p>` and the "All" block in `<div>`, so the tag is
deliberately not matched. Extracting by structure also avoids splitting the
concatenated link text, which carries a `press release` category label in one
block and not the other.

The "All" list is truncated behind a "Show All" control and only five of its
items are in the delivered HTML. **That truncation is not worked around.** If
"Show All" loads more via JavaScript it is the client-side case this scraper
exists to avoid, and nine items against a fifteen-minute schedule is already
comparable to the ten an RSS feed returns.

### A probe that finds nothing looks exactly like a source that has nothing

The scraper rule below — HTTP 200 with zero items is a parse failure, not a
quiet week — applies to the tools used to investigate a source, and that is
not obvious until it costs something. Twice in the 2026-08-08 sweep:

| reported | actually | would have cost |
|---|---|---|
| `/all-news/announcements`: **278 cards, 0 dated** | 276 cards, **all dated** — the extractor's window fell outside the archive layout | ruling out a usable source |
| ABTC's page: **0 bundles, 0 chars of JS** | 8 bundles, 637,688 chars — a regex matching `src=` where the assets use `href=` | ruling out the Sanity backend, the only route that worked |

**Both read as findings about the source and were failures of the tool**, and
both pointed the same way — toward *there is nothing here*, which is the
conclusion that ends an investigation rather than continuing it.

So a probe reporting zero needs the same treatment a component does: a floor
it should clear, checked against a second signal. In both cases above the
second signal already existed and went unread — the page obviously renders
dates in a browser, and a React app obviously ships JavaScript.

### Critical: a scraper fails differently from a feed

A feed that breaks usually errors. A scraper whose selectors stop matching
returns zero items and looks exactly like a quiet week — and HUT publishes only
two to four releases a month, so a silent failure could sit for a long time.

What separates the two states here is that **the page lists roughly nine
historical releases and never empties**. A genuinely quiet month still returns
nine. So zero items from an HTTP 200 cannot mean "no news"; it can only mean the
markup moved. The log says so in those words rather than reporting `0 items`,
because the two states need different responses from a reader:

```
  HUT: 9 items (scraped)
  HUT: HTTP 503
  HUT: PARSE FAILURE — HTTP 200 but 0 items. This page lists ~9 historical
       releases and never empties, so this is the markup moving, not a quiet week.
```

It never raises. One scraper must not take down thirteen feeds and the EDGAR
sweep with it, which is the isolation the whole repo is built on.

### Proxies: the share ceiling, months before it moves

`dilution.py` tracks shares **outstanding**. Nothing tracked the **ceiling**.
`S-3` and `424` catch a raise once it is under way; a proxy proposing to lift
the authorized count arrives long before either.

**Measured 2026-08-13** with [`probe_proxy_shares.py`](../probe_proxy_shares.py),
over 28 definitive proxies, two per company:

| | |
|---|---|
| Proxies that mention authorized shares | **26 of 28** |
| Proxies that PROPOSE raising the count | **7**, all genuine, none missed |
| Days from proxy to a higher count in XBRL | **median 108** (63, 83, 108, 141, 167) |

Every one of the five measured raises was substantial: WULF 600M→950M, APLD
300M→400M then 400M→600M, CIFR 500M→1B, SLNH 75M→375M.

**A proxy posts only if it proposes a rise.** That is unlike every other
tracked form, and it is why `keep_proxy()` fetches the body: 26 of 28 mention
authorized shares, so posting all proxies would bury the seven that matter
under one or two a year per company saying nothing. It **fails closed** —
unfetchable or unreadable means no post — which is the opposite of
`carries_press_release()`, because the failure here would be posting "Proxy
statement" with no reason to read it. But not for good: a proxy that could not
be read is logged as unread, left out of `seen` and retried every run until
the seven-day limit. Until 2026-12-22 it was logged as `proxy proposes no
share-ceiling increase` and never tried again.

**A reverse split is not a rise, and this is not a rare edge.** A reverse
split cuts the issued count, so unissued headroom rises *relatively*, and
proxies say so in words that read like a proposal. Two roster proxies carry
it — BGDE 2025-09-04 and SLNH 2025-07-21 — and before the filter existed
**one matched the rule and the other did not, on word order alone**. The rule
was never really 7 of 8; it was a coin flip that landed well seven times.
`INCREASE_IS_AN_EFFECT` names that language, and every candidate in a document
is tested rather than the first, so a proxy proposing both a reverse split and
a genuine increase still posts on the genuine one.

Recall was measured over what the rule **rejected**, not what it accepted: 11
near-misses across the rejected documents, **every one adjudicated against the
numbered proposal list of the meeting it came from** rather than against its
surrounding prose. All correctly declined — a
company's constitutional power to alter share capital, an increase in the
number of *directors*, two equity-plan share increases, and an executive's
salary rise.

Two ABTC documents were left unadjudicated by the first sweep, because prose
about "authorized but unissued and unreserved capital stock" reads the same
whether a meeting is voting on an increase or not. Settled 2026-08-13 by
printing what each meeting actually voted on: ABTC's 2026-04-27 annual meeting
put three proposals to shareholders — directors, the auditor, and **a reverse
stock split**. No authorized-share increase. The language was the anti-takeover
discussion that accompanies a reverse split, which is the same single confusion
class `INCREASE_IS_AN_EFFECT` exists for, and the rule declined it correctly.

**So recall is 7 of 7 and measured, not assumed.** The near-miss list is only
worth having because it can be adjudicated; a list of phrases nobody can settle
would be a longer way of writing "trust me".

**`DEFA14A` is not the proxy.** It is soliciting material: a vote reminder or
a slide deck, often one or two thousand characters. A first run of the probe
took the most recent filing matching `14A` and read 1,055 characters for CLSK
believing it was a proxy. Prefix matching keeps them apart without a special
case, because `DEFA14A` does not start with `DEF 14A`.

### Form 144: intent to sell, and a seller Section 16 cannot see

The insider channel carries Forms 3 and 4, which report a sale **after** it
settles. Form 144 is an affiliate's notice of intent to sell restricted stock,
filed **before**. It arrives in the same submissions call the monitor already
makes per company, so it costs no extra request to find.

**Measured 2026-08-13** with [`probe_form_144.py`](../probe_form_144.py):

| | |
|---|---|
| Filings under the issuer's own CIK | **338**, 14 of 19 companies, 2023-04-17 to 2026-08-04 |
| Recent rate | roughly 2 to 3 a week across the roster |
| Lead over the Form 4 that follows | **median 2 days** (36 of 40 matched; min 0, max 5, 8 same-day) |

Two days is modest, and on its own would be a weak case. **The stronger half is
that Form 144 covers a different population.** Forms 3, 4 and 5 apply to
officers, directors and holders above 10%; Rule 144 applies to any affiliate
selling restricted securities. In the sample, `RICKERTSEN CARL J` filed two
144s for HUT and appears in **none of HUT's 34 Form 4s** across the surrounding
year, under any CIK. Without this, his sales are invisible to the channel.

The other two unmatched were `SIXTAV VENTURES, LLC`, which filed intent twice
for GLXY and has reported no sale since 2025-08-08 — an intent that has not
become a sale, which is its own signal.

`enrich_144()` fetches one small XML per filing, and only for items already
selected for posting, so the age floor and the per-run cap both bound the cost.
It fails open in every direction: a filing that will not fetch, will not parse
or names no seller keeps the plain `Proposed insider sale` title. An affiliate
filing an intent to sell is worth posting even when the detail is unavailable.

**The title carries the fraction of shares outstanding, not just the count.**
The 144 reports `noOfUnitsOutstanding` in the same filing, so the fraction is
free, and it is the only figure comparable across a roster whose share counts
run from 78 million to over a billion. A bare share count invites the reader to
supply a baseline from intuition.

**A notice can cover several blocks, and the title adds them up.** The whole
securities section repeats per broker or per class. RIOT
`0001415889-23-009032`, read on 2026-12-22, sells 258,196 shares through one
broker and 16,500 through another; the first block alone would have understated
it. The title gives the totals and `in 2 blocks`. A figure missing from any
block is left out. The percentage appears only when every block states the same
class and the same shares outstanding, which that filing does not. It was the
one such notice among 32 read, four each from eight companies.

**Two things to know before parsing one.** The seller is nested inside
`issuerInfo`, beside an `issuerName`, and the broker has a field literally
called `name` — a tolerant extractor written for the probe returned *Morgan
Stanley* as the seller and reported a clean, wrong zero matches. And
`primaryDocument` points at the XSL-rendered view; `form_144_source()` strips
that segment, per the trap recorded in CLAUDE.md.

### Critical: a source whose DATES break is silent in all three checks

The failure above is loud because the item count goes to zero. There is a
neighbouring one that is not: a source that keeps serving items and stops
serving readable **dates**.

Five paths mint a `published` of `0`. `entry_time()` returns it for a feed
entry whose timestamp will not parse, and `scrape_hut8()`, `scrape_galaxy()`,
`read_dgxx()` and `read_abtc()` each fall back to it when their own format
string fails — `"%b %d, %Y"` and friends, against a CMS nobody here controls.

A `0` reads as 1970, so `within_age()` drops the item as ancient. And
`main()` marks items seen **before** the age floor runs, so the item is
recorded as seen and can never return. One undated item is one release the
channel never carries, and it is not retried.

Three checks that exist to notice a broken source all pass it:

| Check | Why it passes |
|---|---|
| `report_feed_health` | entries WERE returned; `feed_ok` is `True` |
| `check_staleness` | all-zero timestamps are treated as no timestamps, so it logs nothing |
| the scraper's own parse-failure line | the item count is normal; only the dates are gone |

So a source can answer 200, return a full page of genuine releases, pass every
health check the component has, and lose all of them permanently, with no line
in any log. It is the HTTP-200 death by a different route.

**Measured 2026-08-13, `probe_undated_items.py`: 0 of 223 items** across all
sixteen feeds and all four scraped sources. Every item carried a date its
source could produce and its reader could read. That is a measurement of the
population, not a proof the path is dead: it says the drop costs nothing while
the sources behave, and bites only when one breaks, which is exactly when it is
least affordable.

`undated_items()` now counts them per ticker and `undated_notice()` posts one
ops line naming each source and its count, because the shape of the loss is the
diagnosis: one item from one source is an odd release, while every item from
one source is that source's date format having changed. The count is taken
after the baseline suppression and before the age floor, over items that are
still fresh, so each lost item is reported exactly once — on the next run it is
seen, so it is not fresh, so it is not counted again. That is what stops a
broken source raising the same notice every fifteen minutes forever.

**It will report zero for a long time, and that is not a reason to delete it.**
It is the same shape as `carries_press_release`'s no-items branch: a guard whose
value is entirely in the case that has not happened yet. Re-run the probe rather
than reasoning about it.

## Scaling

**Requests per run: 28** — one submissions call per company (14), one per IR
feed (12), one for the Hut 8 scrape and one for the Digi Power X CMS. Both channels are served from the same
payload, so the insider check costs nothing extra.

This replaced the legacy `cgi-bin/browse-edgar` endpoint, which needed one call
per company *per form type* plus an index fetch per candidate filing — about
**201 requests**. That endpoint is slow and times out under load: on 2026-07-30
a run reached only 4 of 11 companies before hitting the step timeout. Worst
case with every request stalling fell from roughly 600 minutes to 10.

**Item IDs per run: 128** — 48 EDGAR filings within `RETAIN_DAYS` plus 80 IR
feed entries. `state.json` settles around 56KB.

Retention is `max(1000, items × 3)`. The multiplier is the real protection: the
retained list must stay longer than one run's visibility or items age out,
reappear as unseen, and get re-posted. The constant is only a sane minimum, and
it was lowered from 4,000 once `RETAIN_DAYS` cut a run's visibility to ~130 —
at the old value the file would have been pinned at ~250KB of dead history.

That figure has moved twice and the history is instructive:

| | IDs per run | state.json |
|---|---|---|
| browse-edgar, 40 per form | 1,631 | ~100KB |
| submissions, unfiltered | 4,275 | ~265KB |
| submissions + `RETAIN_DAYS` | 128 | ~56KB |

The middle row is what caused the 2026-08-06 flood. The bloat was a symptom of
the same mistake: remembering filings that could never be posted anyway.

| Limit | Binds at | Failure mode |
|---|---|---|
| `state.json` retention | not binding at current scale | Was ~60 companies before `RETAIN_DAYS`. Items ageing out of state now cannot post anyway, so the failure mode is gone. |
| 15-min step timeout | not binding at current scale | Run killed mid-way; state never saved. This was the binding limit under the old endpoint. |
| `MAX_POSTS_PER_RUN` | any size | Overflow beyond the cap is marked seen and **discarded**, not queued. Posts that *fail* are retried. |
| SEC rate limit | not binding | Requests are sequential with a 0.15s gap, well under 10/sec. |

The retained ID list must stay longer than the number of items one run can see,
or the dedupe breaks. `save_state` therefore scales its cap with observed run
volume (`max(4000, items × 3)`) rather than using a fixed number. The cost is
file size — roughly 240KB at 11 companies, 540KB at 25, over 1MB at 50 —
committed up to 48 times a day.

To go beyond ~60 companies, in order of effect:

1. **Raise `MAX_POSTS_PER_RUN`** so a busy morning can't silently overflow it.
   This is the first thing that binds now.
2. **Lower `RETAIN_DAYS`** toward `MAX_AGE_DAYS` to shrink state further,
   at the cost of outage margin.
3. **Trim `FORM_TYPES`.** No longer a multiplier on *requests* — one call
   returns everything regardless — and with `RETAIN_DAYS` in place it barely
   moves state size either. Mostly a noise-reduction lever now.

Past that, the right redesign is storing a per-company high-water timestamp
instead of a list of every ID seen. That stays constant-size regardless of
watchlist length. Not worth the complexity below ~60 companies.

## Testing

**Dry run.** Actions → Press release monitor → Run workflow. The checkbox is
ticked by default: it fetches, evaluates, and prints exactly what *would* post,
but posts nothing.

Critically it also does **not save state**. Saving would mark everything seen
and the next real run would post nothing at all — a quieter failure than a
flood. Scheduled runs pass no input, so they always post normally.

```
2 candidate(s) checked, 2 to post.
  [press]   MARA Holdings (MARA) · SEC 8-K — Results of operations
  [press]   MARA Holdings (MARA) · SEC 10-Q — Quarterly report
  [insider] MARA Holdings (MARA) · Form 4 — FORM 4

Dry run: would post 2 press and 1 insider item(s). State not saved.
```

**Forcing a live post.** Replace `state.json` with
`{"seen": [], "initialized": true}`, commit, and run with the checkbox
unticked. The age floor means only filings from the last 7 days can post, so
this no longer risks a backlog flood.

The very first run on a fresh state file posts nothing by design — it records a
baseline.

## Known quirks

- **Scheduled workflows are disabled after 60 days of repo inactivity.** GitHub
  emails first. The `state.json` commits normally keep this from triggering.
- **Cron drift.** Scheduled jobs are queued at low priority. Daily ones arrive
  hours late here and most hourly ones never do; see
  [never on time](#measured-scheduled-runs-on-this-repo-are-never-on-time).
- **IR feeds behind WAFs.** Some IR platforms stall non-browser User-Agents
  instead of returning an error, which surfaces as `ReadTimeout`. The script
  sends browser-like headers to the IR hosts for this reason. SEC still gets
  the real contact string from `SEC_USER_AGENT`.
- **Public repo.** Workflow logs are publicly readable. Secrets are encrypted
  and masked as `***`, but the watchlist and feed URLs are visible.
- **`state.json` grows with the watchlist.** Retention scales with run volume
  by design — see Scaling. Don't replace it with a fixed cap.
- **Discord rate limits are handled, and must stay handled.** Items are marked
  seen before posting, so a dropped post would be lost permanently. `post()`
  honours Discord's `retry_after` (capped at 30s, one retry), and anything
  still failing is removed from `state["seen"]` so the next run retries it.
  See [what the ops channel is told](#what-the-ops-channel-is-told).
  Rate limiting is most likely during earnings season — exactly when the items
  matter most. Do not simplify this into a fire-and-forget POST.
- **Don't add a `pull_request` trigger.** Only `schedule` and
  `workflow_dispatch` are safe here.

## Reading the log

```
  VIP: pinned to CIK 0001844971 (Vulcan Infrastructure and Power)
Checking EDGAR for 11 companies...
  MARA: 1001 filing(s), 959 older than 30d -> 25 tracked, 17 insider
Checking 8 IR feeds...
  MARA: 10 items
Insider channel: 98 Form 4 filing(s).
332 items seen, 2 new, 1 new insider.
2 candidate(s) checked, 2 to post.
Posted 2 press item(s).
Posted 1 insider item(s).
State: 334 ids retained (cap 4000).
```

Each company and feed name prints *before* it is attempted, so if a run stalls,
the last line names the culprit. The per-company line reads
`total filings, dropped by age -> forms we track, Form 4 count`.

A normal run reports `0 new` and posts nothing. That is success.

Lines worth reacting to:

| Line | Meaning |
|---|---|
| `WEBHOOK_URL_INSIDER not set — skipping insider channel` | Either intentional, or the secret isn't mapped into the workflow's `env:` block. An unmapped secret reads as empty, which is indistinguishable from disabled. |
| `HTTP 404` on one feed | Usually an IR site replatforming, not a removed feed. Check the platform before giving up. |
| `ReadTimeout` | A WAF stalling the request. Check the browser headers are still being sent. |
| `READ FAILED, EDGAR did not serve this company` | The status is on the line above. Ops is told after two runs in a row. |
| `N item(s) missed while dark` | A source came back; these are past the age limit and will not post. |
| `proxy statement(s) COULD NOT BE READ` | Retried every run until seven days old. If it persists, open the link. |
| `DISCORD CONFIRMED NO POST` | Check the webhook first. State was saved. Items that failed are retried; items sent without an answer are not, so look for those in the channel. |
| `NO FEED` | Autodiscovery found nothing on that URL. |
| `Not found on EDGAR` | Only possible for `TICKERS` entries; pin the company by CIK in `EXTRA_CIKS` instead. |
| `rate limited, waiting Ns` | Discord 429. Normal during heavy bursts; the item is retried automatically. |
| `N item(s) failed to post; will retry next run` | Those items were removed from state and will be re-attempted in 15 minutes. Not a loss. |

## Filings from before a company was added

The age floor is irreversible by design. Items are added to `seen` **before**
`MAX_AGE_DAYS` is applied, so a filing already older than seven days when a run
reads it is recorded and never posted. That is what stops a backlog re-flooding
the channel, and it is the right trade.

**This was reframed on 2026-08-09 and is no longer a loss.** It was recorded
here as filings *lost* to a roster change, and the question asked of it was how
to recover them. That was the wrong question. **Adding a ticker should produce
no backdated posts at all** — filings and press releases arrive as they happen
and never retroactively — so the twenty items were never lost, they were the
intended behaviour arriving by accident.

What was actually broken was that the age floor did the job **incompletely**.
`MAX_AGE_DAYS` is seven days rather than *since this company was added*, so an
item published inside that window but before the roster commit was unseen,
eligible, and posted. Rebuilt from EDGAR at the exact moment of the
2026-08-05 addition:

| | |
|---|---|
| items the five companies had in the `RETAIN_DAYS` window | **30** |
| silently recorded by the age floor, never posted | 13 |
| **posted, every one of them backdated** | **17** |

Nine of the seventeen were Form 4s, so the insider channel had the same
problem. `baseline_companies()` now suppresses all thirty, and the same
reconstruction confirms it: 0 posted, 30 recorded.

### How a first run is recognised

The record is a `companies` dict in `state.json`, **keyed by CIK**, written
once per company. Two more dicts sit beside it, `forms` and `insider_forms`,
which do the same job for the two tracked form sets — see *The second axis*
below. The decision behind all three lives in [`first_run.py`](../first_run.py);
only the filter is here.

It was `baselined`, keyed by ticker, until 2026-08-14. The key moved because
items are marked seen **before** this runs, so anything suppressed can never
come back: a rename read as a brand-new company and lost a run of its real
filings permanently. Six of nineteen have renamed in eighteen months. The old
key is dropped in code on the next run rather than by hand, because a state
file is an output.

**Two other shapes were considered and one of them is a trap.**

*The company has no ids in `seen`* is the obvious test and it cannot be used.
`seen` is capped at `max(1000, items_this_run * 3)` and is **saturated at
exactly 1000**, so ids are actively evicted; and an EDGAR uid is a bare
accession number carrying no company, so the question cannot be asked of the file at all
— only of an intersection with the current run, which an eviction silently
empties. **A company whose ids had aged out would look brand new and its real
backlog would be suppressed without a word** — the exact failure the rule
exists to prevent, arriving through the mechanism meant to prevent it.

*A separate file* is immune to that but needs a merge driver, a place in the
commit flow and a hand-written date for every company already running.
`state.json` has all three already, and `baselined` sits beside `initialized`
because it is the same kind of fact.

It **self-backfills**: if the key is absent, every company on the roster is
established by definition, so all are recorded and nothing is suppressed. And
if `state.json` is lost entirely, `initialized` is false too, so the
whole-file first-run path fires first — the behaviour degrades to exactly
what it is today rather than into something new.

### The second axis: a form type tracked for the first time

Adding an entry to `FORM_TYPES` or `INSIDER_ALLOWED_FORMS` makes every filing
of that type unseen at once, which is the roster-addition shape rotated. When
`144` joined the insider forms on 2026-08-13 the only thing standing in the
way was `MAX_AGE_DAYS` happening to be seven — incidental protection, and
`holder_events`, which has no age floor, is what that turned out to be worth.
`baseline_forms()` guards both sets, in two namespaces because they feed
different channels with different caps and a form can be tracked for one and
not the other.

**The trap the axis brings with it is that three of the four tracked sets in
the repo are matched by PREFIX**, so a value can already be covered by a key
that was there before. Adding `S-3/A` beside an existing `S-3` adds no filings
whatsoever, and suppressing them would go quiet on a form the channel has
carried for months. `first_run.newly_tracked()` therefore asks whether the
PREVIOUS set would have matched, not whether the new key does.

**And `previous` means the RECORD, not the current config minus the new
keys.** The two differ exactly when an edit REPLACES a key, which this repo
has already done once: commit `12eaa14` deleted `NT 10-K` and `NT 10-Q` and
added `NT ` in their place. Under the config reading, `NT ` is new, the
deleted keys are gone, and every NT filing looks newly tracked — suppressed,
already marked seen, with a log line calling it a first run. `baseline()`
never removes a key, so the record still holds them. Caught in review before
merge; `test_first_run.py` pins both readings, the right one and the wrong
one, against that exact edit.

### What `MAX_AGE_DAYS` still does

Its job changed and its value did not. It is no longer what stands between a
roster addition and a wall of backdated posts — `baseline_companies()` does
that completely.

What remains is narrower and is **not** the outage case: **a source that
changes what it serves.** `read_dgxx()` asks for 25 of the 197 releases its
CMS holds, and a default that moved would make the other 172 unseen, old and
eligible at once. Feeds do it too — BGDE's serves 20 where most serve 10.

The cost is worth stating rather than leaving implicit: a source dark for
longer than seven days loses everything it published before the last week. This
section used to say that had never happened. It had not for the workflow, whose
longest gap is about five hours, but it has for single sources, first on
2026-11-03. The limit is kept and the loss is now named: see
[what the ops channel is told](#what-the-ops-channel-is-told).

### `audit_pending.py` was deleted with this change

It existed to report items lost to the age floor on a roster addition, which
is now exactly what the monitor suppresses on purpose. A tool reporting
intended behaviour trains the reader to ignore it.

Its residual case — an outage long enough to lose filings — is real but it was
triggered by a push touching `watchlist.py`, which is the roster-addition
moment and the wrong trigger for an outage entirely. Building that would be a
different tool for a case with no demonstrated instance.

**The two things worth keeping from it are below**, and they are the reason it
is summarised here rather than only deleted: the audit of which components
share the failure mode, and the eviction measurement, which is now the
argument for how `baselined` is stored rather than an argument about `seen`.

### Which components share this failure mode

Audited on 2026-08-05, all fourteen. **This is the table worth keeping**: the
conclusion follows from it, and without it the next person to consider a loss
check re-derives the whole thing. The signature is *irreversibly marks an item
handled, then filters it out*, and severity is governed by the ratio of the
window to the cadence.

| Component | Window | At risk | Why |
|---|---|---|---|
| `press_monitor.py` | `MAX_AGE_DAYS` 7d | **yes** | Shortest window against its cadence, discrete events, and the only one that marks-then-drops inside a single run |
| `comment_letters.py` | `LOOKBACK_DAYS` 180d | no | Twenty-five times the margin; a missed run only delays |
| `threshold_list.py` | per-day file | lesser | An add or remove episode inside a gap is invisible, but the daily files persist and can be back-read |
| `crossings.py` | armed flags | lesser | A missed run only delays, up to `CATCHUP_SESSIONS` (5) sessions; a crossing older than that is never announced |
| `short_interest.py` | `last_settlement` | no | Posts `max(by_date)` only, so an older period is skipped by design |
| `regsho_volume.py` | `last_trade_date` | no | Same shape; a skipped day is a stale snapshot, not a lost event |
| `dilution.py` | last share count | no | A missed run delays; the XBRL history persists |
| `ftd_monitor.py` | `BASELINE_PERIODS` | no | Absence is stored as a literal zero rather than skipped |
| `holder_events.py` | `seen` accessions, no age floor | no | A missed run only delays; the filing stays unseen until it posts. **Added to this table 2026-08-14** — it was absent, and it is the one component that later flooded, though not through this failure |
| `daily_recap.py` | `last_close`, since 2026-12-22 | no | Posts the newest completed close only; the record stops a repeat and filters nothing else |
| `btc_context.py`, `grid_context.py`, `volume_spike.py`, `build_snapshot.py` | none | no | Snapshots recomputed from source every run |
| `earnings_calendar.py` | none | no | Projections recomputed from source every run; the one persisted input, `earnings_dates.json`, is written and protected by `press_monitor.py`, not by this component — see the disclosed-dates note above |

**One at risk, two lesser and recoverable from source data, eleven not.** The
conclusion drawn from it at the time — that a population of one does not want
a framework — held, and the eventual fix was smaller still: a rule inside the
one component rather than a tool watching it.

#### The table answers a MISSED RUN. It does not answer a ROSTER ADDITION

Both questions are "which components lose or gain events they should not",
and the answers barely overlap. This one asks what a gap in the schedule
costs, and its severity is governed by the ratio of the window to the cadence
— which is why `comment_letters` scores *no* on a 180-day window.

The other asks what happens on the run after a company is added, and there the
same 180-day window is the **worst** score on the roster: for a company absent
from the state file every letter inside it is a first appearance. The two
readings of the same number point in opposite directions.

`holder_events` posted **eighty-six messages** on 2026-08-14 on exactly that
axis, having no age floor at all, and it was not in the table above to be
scored either way. Five components turned out to share the shape, so the
decision — which keys has this component never recorded — was extracted to
`first_run.py`, leaving what suppression *means* in each component where it
belongs. See [`docs/superpowers/specs/2026-08-14-first-run-everywhere-design.md`](superpowers/specs/2026-08-14-first-run-everywhere-design.md).

The durable lesson is the one above the specifics: **an audit answers the
question it asked.** This table was right, was read as settling the general
case, and the general case was never in it.

### Why `seen` cannot produce a false positive here

`state.json` retains the last `max(1000, items_this_run * 3)` ids and is
currently **saturated at exactly 1000**, so ids are being evicted. An item
posted weeks ago but since evicted would read as unseen, which for a company
already on the roster would be a false report.

It cannot be one for a company just added, because `press_monitor.py` has never
queried that CIK, so nothing under it can ever have entered `seen`. **The
trigger removes the dependency rather than managing it.**

Measured 2026-08-05 for the record: 253 of the 1000 slots sit before the
earliest 2026 accession, so the eviction frontier is deep in 2007 to 2025
baseline entries. That buffer erodes, which is exactly why correctness does not
rest on it.
