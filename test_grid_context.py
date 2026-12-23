#!/usr/bin/env python3
"""Tests for the grid table when EIA serves less than a full answer. No network.

THE ONES THAT MATTER. A run after about 06Z finds the published forecast
already ended, and the component used to drop the region along with the demand
it had just read: run 49764721156 posted "No grid data this run." holding 192
actual hours for each of three regions. And a zero for a whole region was
posted as a real reading, 0% of its weekly peak.

Each check names the change to grid_context.py that turns it red.
"""

import contextlib
import io
import sys
from datetime import datetime, timedelta, timezone

import grid_context as gc

PASS, FAIL = "PASS", "FAIL"
results = []

# region_demand reads the clock itself, so every fixture hangs off this hour.
HOUR = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


def rows(values):
    """EIA rows from {hours from now: value}."""
    return [{"period": f"{HOUR + timedelta(hours=h):%Y-%m-%dT%H}", "value": v}
            for h, v in values.items()]


ACTUAL = {-30: 20000, -3: 10000, -2: 15000}
AHEAD = {1: 18000, 2: 19000, 3: 17000}


def region(actual, forecast):
    """region_demand() over canned rows. None stands for a failed fetch."""
    def fake(path, params):
        got = actual if params["facets[type][]"] == "D" else forecast
        return None if got is None else rows(got)

    kept, gc.get = gc.get, fake
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return gc.region_demand("NYIS")
    finally:
        gc.get = kept


def embed(**regions):
    """The description built from {code: (actual, forecast)}."""
    grids, reasons = {}, {}
    for code, (actual, forecast) in regions.items():
        d, why = region(actual, forecast)
        if d:
            grids[code] = d
        if why:
            reasons[code] = why
    return gc.build_embed(grids, None, reasons)


def label(h):
    """The hour `h` hours from now, as the post writes it."""
    return gc.hour_label(HOUR + timedelta(hours=h), HOUR)


def table_row(e, name):
    return next((l for l in e["description"].split("\n")
                 if l.startswith(name)), "")


def run_main(fakes):
    """main() with the fetch, the gas line and the webhook stubbed."""
    sent = []
    fakes = {"get": fakes, "gas": lambda: None, "DRY_RUN": False,
             "WEBHOOK_URL": "hook", "EIA_KEY": "k",
             "post": lambda e: sent.append(e) or True}
    kept = {k: getattr(gc, k) for k in fakes}
    for k, v in fakes.items():
        setattr(gc, k, v)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            gc.main()
    finally:
        for k, v in kept.items():
            setattr(gc, k, v)
    return sent[0]["description"] if sent else ""


def main():
    print("A FULL ANSWER IS UNCHANGED")
    e = embed(NYIS=(ACTUAL, AHEAD))
    check("the row carries peak, now and forecast",
          table_row(e, "NYISO") == "NYISO    20.0   75%   95%",
          repr(table_row(e, "NYISO")))
    check("the horizon is stated", "next **3h** of forecast" in e["description"])
    check("nothing is reported absent",
          "is missing" not in e["description"]
          and "has no forecast" not in e["description"])
    hot = embed(NYIS=(ACTUAL, {1: 22000}))
    # Mutation: NOTABLE_PEAK_PCT to 50.
    check("a forecast well above the peak is still marked and amber",
          table_row(hot, "NYISO").endswith("110%*") and hot["color"] == gc.AMBER)

    print("\nTHE FORECAST HAS ENDED")
    ended = {-30: 18000, -4: 19000}
    e = embed(NYIS=(ACTUAL, ended))
    # Mutation: `if not recent:` -> `if not recent or not forward:`, moved
    # below `forward`, which is the original.
    check("demand is still shown, with a dash for the forecast",
          table_row(e, "NYISO") == "NYISO    20.0   75%     -",
          repr(table_row(e, "NYISO")))
    # Mutation: swap the text of the two reasons.
    check("the post says the forecast ended, and when",
          f"**NYISO** has no forecast: forecast ended "
          f"{HOUR - timedelta(hours=4):%d %b %H}Z" in e["description"])
    # Mutation: drop `if horizon else`.
    check("and claims no forecast window",
          "Fcst` " not in e["description"] and "None" not in e["description"])
    check("no forecast is not a hot grid", e["color"] == gc.GREY)

    print("\nA FAILED FETCH IS SAID TO BE ONE")
    e = embed(NYIS=(ACTUAL, None))
    check("a failed forecast fetch keeps the demand",
          table_row(e, "NYISO").endswith("75%     -")
          and "**NYISO** has no forecast: forecast fetch failed"
          in e["description"])
    e = embed(NYIS=(None, AHEAD), PJM=(ACTUAL, AHEAD))
    check("a region with no demand is named beside the ones that have it",
          table_row(e, "NYISO") == "" and table_row(e, "PJM") != ""
          and "**NYISO** is missing: demand fetch failed" in e["description"])
    e = embed(NYIS=(None, AHEAD), PJM=({}, AHEAD))
    check("no table at all still names each region and its reason",
          "No grid data this run." in e["description"]
          and "**NYISO** is missing: demand fetch failed" in e["description"]
          and "**PJM** is missing: no usable demand" in e["description"])
    # One region ended, one not: the horizon is the one that has a forecast.
    e = embed(NYIS=(ACTUAL, ended), PJM=(ACTUAL, AHEAD))
    # Mutation: drop the `is not None` filter from horizon, giving 0.
    check("one ended forecast does not set the stated horizon",
          "next **3h** of forecast" in e["description"])

    print("\nA ZERO IS A MISSING READING")
    e = embed(NYIS=({**ACTUAL, -1: 0, 0: 0}, AHEAD))
    # Mutation: `if v > 0` -> `if v >= 0`.
    check("Now falls back to the last positive reading",
          table_row(e, "NYISO") == "NYISO    20.0   75%   95%",
          repr(table_row(e, "NYISO")))
    # Mutation: zeros_since to 0.
    check("with its hour shown",
          f"`Now` is the {label(-2)} reading. EIA gave zero or a negative "
          f"for 2 later hour(s)" in e["description"])
    e = embed(NYIS=({**ACTUAL, -10: 0}, AHEAD))
    # Mutation: count every zero rather than those after latest_at.
    check("an older zero does not claim Now is late",
          "treated as missing" not in e["description"])
    d, why = region({-3: -500, -2: 0}, AHEAD)
    check("a region with nothing positive has no row, negatives included",
          d is None and why == "no usable demand reading in 7 days")
    e = embed(NYIS=(ACTUAL, {-4: 19000, 1: 0, 2: 0}))
    # Mutation: drop the zeros["DF"] arm, which then claims it ended.
    check("a zero forecast is a dash, and is not called ended",
          table_row(e, "NYISO").endswith("75%     -")
          and "every forecast hour ahead read zero or negative"
          in e["description"])
    d, _ = region(ACTUAL, {1: 18000, 2: 0})
    # Mutation: `if v > 0` -> `if v >= 0`.
    check("a zero past the last forecast hour does not extend the horizon",
          d["hours_ahead"] == 1)
    e = embed(NYIS=(ACTUAL, {**{h: 0 for h in range(1, 8)}, 8: 19000}))
    # Mutation: hours_ahead back to len(forward), which says 1h.
    check("zeros before it do not shorten it",
          "next **8h** of forecast" in e["description"])
    # Mutation: `if refused:` -> `if refused and not forward:`.
    check("and the refused hours are stated, without denying the forecast",
          "**NYISO** has gaps in its forecast: 7 hour(s) ahead read zero or "
          "negative" in e["description"]
          and "has no forecast" not in e["description"])
    e = embed(NYIS=(ACTUAL, {-1: 0, **AHEAD}))
    # Mutation: count every zero in refused, not only those ahead.
    check("a zero forecast for a past hour is not a gap ahead",
          "gaps in its forecast" not in e["description"])

    print("\nAN OLD READING IS DATED")
    e = embed(NYIS=({-90: 20000, -60: 15000, -1: None}, AHEAD))
    # Mutation: drop `or late`.
    check("Now from 60 hours ago gives its date and hour",
          f"**NYISO** `Now` is the {HOUR - timedelta(hours=60):%d %b %H}Z "
          "reading. EIA has given no usable one since." in e["description"])
    # Mutation: STALE_HOURS to 5, then to 1 for the second.
    check("so does one just past the limit",
          f"`Now` is the {label(-4)} reading"
          in embed(NYIS=({-4: 15000}, AHEAD))["description"])
    check("the usual two-hour lag says nothing",
          "`Now` is the" not in embed(NYIS=(ACTUAL, AHEAD))["description"])
    at = datetime(2026, 12, 22, 1, tzinfo=timezone.utc)
    # Mutation: `==` to `!=` in hour_label.
    check("the date appears only when it is not today's",
          (gc.hour_label(at, at.replace(hour=9)),
           gc.hour_label(at - timedelta(hours=3), at)) == ("01Z", "21 Dec 22Z"))

    print("\nTHROUGH main()")

    def night(path, params):
        """What the 09:31Z run on 2026-12-16 was served, plus one failure."""
        if params["facets[respondent][]"] == "PJM":
            return None
        return rows(ACTUAL if params["facets[type][]"] == "D" else ended)

    text = run_main(night)
    # Mutation: call build_embed(grids, g) without the reasons.
    check("the post carries both demand rows and names all three reasons",
          "ERCOT    20.0   75%     -" in text
          and "NYISO    20.0   75%     -" in text
          and "**PJM** is missing: demand fetch failed" in text
          and text.count("has no forecast: forecast ended") == 2)

    print("\nWIDTH")
    wide = {c: {"actual_peak": 133900.0, "latest": 133900.0,
                "latest_at": HOUR, "zeros_since": 0,
                "forecast_peak": 150000.0, "hours_ahead": 3}
            for c in gc.REGIONS}
    widest = max(map(len, gc.build_table(wide).split("\n")))
    check("no line passes 28 characters", widest <= 28, str(widest))

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
