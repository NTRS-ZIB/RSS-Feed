[← Watchlist monitor](../README.md)

# Short sale volume

Posts each ticker's daily short sale volume as a share of its reported volume,
against its own trailing average.

## Schedule

`0 23 * * 1-5` — daily on weekdays, posting only when the trade date is newer
than the one in `regsho_state.json`. FINRA publishes with about a one-day lag
and the release time varies, so deduping on trade date is more reliable than
guessing the publication window.

## Critical: this is not short interest

**Short interest is a position. Short volume is a flow.**

| | [Short interest](short-interest.md) | This |
|---|---|---|
| Measures | Shares held short | Shares sold short during a session |
| Frequency | Twice monthly | Daily |
| Lag | ~2 weeks | ~1 day |
| Persistence | Open positions | Mostly closed same day |

A large share of daily short volume is **market-maker hedging**. When you buy,
the market maker sells to you and books it as a short, then flattens the
position. Ratios of 40–60% are ordinary for a liquid stock and say nothing
about sentiment.

This is probably the most misread number in retail market data, and the design
exists to prevent that misreading:

- The table shows each ticker's ratio **beside its own trailing average**, not
  in isolation.
- Rows sort by **absolute deviation** from that average.
- The caveat appears in the embed description on every post.

An absolute 60% is meaningless. 60% against a 40% average might not be.

## Output

```
      Short   Avg     Vol
--------------------------
SLNH    33%   47%-  11.9M
DRK     58%   48%  342.1K
MARA    60%   65%   22.5M
BKKT    61%   61%  343.8K
```

| Column | Meaning |
|---|---|
| `Short` | Short volume ÷ total reported volume, this session |
| `Avg` | Same ratio averaged over the prior `BASELINE_DAYS` (20) sessions |
| `Vol` | Total reported volume — see the caveat below |

The marker after `Avg` shows direction: `+` above average, `-` below, blank
within `NOTABLE_DELTA_POINTS` (12 points).

**Falls are flagged as well as rises.** A sharp drop in the ratio after a
run-up can mean shorts have stopped pressing, which is information. Flagging
only rises would hide half the signal — SLNH's 14-point fall was the largest
deviation on the first live day and would otherwise have gone unmarked.

## Vol is off-exchange only

`Vol` is FINRA-reported volume — trades through the TRFs and the ADF — **not
consolidated volume**. It is a subset.

On 2026-07-30 IREN showed 27.2M here against roughly 46M consolidated in the
[recap](recap.md), about 59%, which is a normal off-exchange share.

Do not reconcile this column against the recap's. They measure different
things, and the footer says so on every post.

## Market-centre aggregation

FINRA reports **separately per reporting facility** — the ADF and each TRF — so
a single symbol-day arrives as several rows that must be summed.

Treating one row as the day's total would understate volume badly and distort
every ratio. `parse()` accumulates into `{ticker: {date: [short, total]}}` for
this reason. The test covers a symbol split across three centres.

## Aliases

Shared with [short interest](short-interest.md#aliases) and for the same
reason: FINRA files by the symbol in force on the trade date, so a rename
splits history.

```python
TICKERS = watchlist.tickers()
ALIASES = watchlist.alt_by_ticker()
```

Both are derived from [`watchlist.py`](watchlist.md), so this component and
short interest cannot drift apart — they previously had to be kept in sync by
hand, and `MIGI` was missing from both.

## Guards

| Constant | Purpose |
|---|---|
| `MIN_TOTAL_VOLUME` (25,000) | Below this a ratio is noise. BGDE sits just above it on a normal day and will drop out on quiet ones. A ticker below it is named under the table with its volume against the floor, `VIP 18,106/25,000`, and not as missing. |
| `STALE_WARN_DAYS` (10) | This dataset publishes daily; a much older newest date means the wrong dataset. Exits rather than posting stale figures as current. |
| `BASELINE_DAYS` (20) | Sessions in the trailing average. Tickers with fewer than half that are noted in the log as a thin baseline. |

## Schema discovery

Field names differ between FINRA datasets. `SYMBOL_FIELDS`, `DATE_FIELDS`,
`SHORT_FIELDS`, `EXEMPT_FIELDS` and `TOTAL_FIELDS` are each probed in order,
and if the symbol column matches none the script prints the dataset's real
schema from `/metadata`.

This dataset matched on the first attempt, unlike
`consolidatedShortInterest` — see the
[dataset selection notes](short-interest.md#critical-dataset-selection) for why
that machinery exists.

## Known quirks

- **Short exempt is NOT added, because it is already inside short.** This
  entry said the reverse until 2026-09-10, and the component did the reverse:
  `bucket[0] += short + exempt`, double-counting every exempt share. The claim
  that it is "normally a rounding error" was also false. Measured over the
  live 45-day window, 2,066 rows: **896 (43%) carry a non-zero exempt**, and
  the largest is 82% of that row's total volume.

  The proof is arithmetic rather than documentary. If short and exempt were
  disjoint parts of total, `short + exempt <= total` would hold on every row.
  Two rows break it, which is only possible if exempt sits inside short. No
  row has `exempt > short`, and no row has `short > total`, both consistent
  with containment.

  What it published while wrong: VIP at **167.6%** on 2026-08-03 against a
  true 85.2%, BGDE at **108%** on 2026-08-31, and GLXY at 83.6% on 2026-09-09
  against a true 60.7%, printed top of the table and flagged as the day's
  largest mover when it was not one. An impossible ratio sat in the channel
  for weeks and nothing objected, so `parse()` now checks the containment on
  every row and says so loudly when it breaks. Re-derive the numbers above
  against the live API, which needs no credentials.

  The [weekly digest](weekly-digest.md) carried its own copy of this loop and
  kept the double count until 2026-12-22. It now calls `parse()`, so a change
  here changes both.
- **Authentication is not required**, same as short interest.
