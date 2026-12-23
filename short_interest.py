#!/usr/bin/env python3
"""
Short interest -> Discord.

FINRA publishes consolidated short interest twice a month: mid-month and
end-of-month settlement dates, released roughly eight business days later. This
posts once per new settlement date and stays silent otherwise.

Data: FINRA Query API, group `otcMarket`, dataset
`equityShortInterestStandardized`.

DATASET SELECTION — this cost several debugging rounds, so read this before
changing it.

"OTC" means TWO DIFFERENT THINGS in FINRA's data and the `otcMarket` group
contains both, which is why the group name is no help:

  OTC-LISTED        issuers not listed on an exchange
  OFF-EXCHANGE      TRF/ADF trading venues, for exchange-LISTED securities

Every company on this watchlist is a Nasdaq-listed SEC reporting issuer, so any
dataset scoped by LISTING VENUE to OTC cannot contain them and is disqualified
before it is queried. Scope is the test, not the dataset name.

  consolidatedShortInterest         <- CORRECT. Scoped to all exchanges.
  regShoDaily                       Off-exchange TRADING of listed names. Fine;
                                    used by regsho_volume.py, which says so.
  equityShortInterest               OTC LISTING. Also deprecated 2021-04-30.
  equityShortInterestStandardized   OTC LISTING, despite the name.

The empirical backstop is kept because a scope claim can be wrong and the
failure is silent. Both `equityShortInterest*` datasets return HTTP 200 with
well-formed rows — they simply contain no exchange-listed names. The symptom is
a plausible response whose newest settlement date is years old. A Nasdaq-listed
company that was once OTC (CleanSpark, for instance) appears with records that
stop dead on the date it uplisted, which is how to recognise this mistake.

Credentials do not fix it: authenticating changed nothing, because the
limitation is dataset content, not permission. STALE_WARN_DAYS below is the
guard that catches it.

NOTE ON KEYING: this is the only component keyed by TICKER rather than CIK.
FINRA reports by symbol, so a rename breaks the lookup silently. Every run
prints which tickers were not found — treat that list as a maintenance alarm,
not noise. See TICKERS below.
"""

import base64
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import requests

import watchlist
from webhook_post import send
# ------------------------------------------------------------------ CONFIG

# The watchlist lives in watchlist.py — one record per company, one edit to add
# one. Both names are DERIVED, not restated: this component needs
# canonical -> [former symbols], while ftd_monitor.py needs the exact inverse.
# Hand-maintaining both directions is how GREE was once mapped to Soluna,
# merging two companies' data under a plausible number with no error anywhere.
#
# A LIST, not a dict. This component never reads a display name — it uses the
# watchlist purely as a set of symbols to query. Binding a ticker -> name map
# and consuming only its keys is how daily_recap.py ended up with a `TICKERS`
# dict that looked like names and was actually Stooq symbols.
TICKERS = watchlist.tickers()          # ['MARA', 'CLSK', ...]
ALIASES = watchlist.alt_by_ticker()    # {ticker: [former or pending symbols]}


def query_symbols():
    """Every symbol to ask FINRA for, canonical plus aliases."""
    out = list(TICKERS)
    for alts in ALIASES.values():
        out.extend(alts)
    return out


def canonical(symbol):
    """Map a returned symbol back to our canonical ticker, or None."""
    symbol = symbol.upper()
    if symbol in TICKERS:
        return symbol
    for ticker, alts in ALIASES.items():
        if symbol in (a.upper() for a in alts):
            return ticker
    return None

# How many recent settlement dates to search when looking for fresh data.
LOOKBACK_RECORDS = 5000

# Highlight a company whose short interest moved more than this, either way.
NOTABLE_CHANGE_PCT = 15.0

# ------------------------------------------------------------------ RUNTIME

WEBHOOK_URL = os.environ.get("WEBHOOK_URL_MARKET", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
STATE_FILE = Path(os.environ.get("SI_STATE", "shortinterest_state.json"))

DATASET = "consolidatedShortInterest"
API = f"https://api.finra.org/data/group/otcMarket/name/{DATASET}"

# OAuth2 client-credentials. Optional: without them the script still runs
# anonymously, which works for public datasets but may not expose all of them.
TOKEN_URL = ("https://ews.fip.finra.org/fip/rest/ews/oauth2/access_token"
             "?grant_type=client_credentials")
CLIENT_ID = os.environ.get("FINRA_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("FINRA_CLIENT_SECRET", "").strip()

# Set to force anonymous access even when credentials exist. Use this to test
# whether this dataset actually needs them — if it does not, delete the two
# secrets and the expiry problem below disappears with them.
FORCE_ANONYMOUS = os.environ.get("FINRA_ANONYMOUS", "").strip().lower() \
    in ("1", "true", "yes")

# FINRA API secrets expire. An expired secret fails at the token exchange and
# the script falls back to anonymous — which, if this dataset needs auth,
# means silently posting nothing rather than erroring. Set this to the expiry
# date shown in the API Console so the run warns in advance.
# Empty string disables the check.
# Confirmed 2026-08: this dataset serves full results ANONYMOUSLY. Credentials
# are optional and none are set, so the expiry check is off. If FINRA ever
# starts requiring auth, set this to the expiry date from the API Console —
# an expired secret otherwise fails silently into anonymous mode.
CREDENTIAL_EXPIRY = ""
EXPIRY_WARN_DAYS = 45

# FINRA publishes twice a month. If the newest settlement date is older than
# this, something is wrong with the dataset rather than with the market.
STALE_WARN_DAYS = 60

# The standardized dataset renamed fields relative to the deprecated one, so
# the symbol column is looked up by trying these in order. The first that the
# API accepts is used. On a field error the script prints the dataset's real
# schema from the /metadata endpoint, so a single run diagnoses any future
# rename rather than needing a guessing round-trip.
# Field names differ per dataset. These are probed in order; if none match,
# the script prints the dataset's real schema from /metadata so a single run
# diagnoses it. The first entry is the one confirmed for the OTC datasets and
# is a reasonable first guess here too.
SYMBOL_FIELDS = [
    "symbolCode",                       # confirmed for consolidatedShortInterest
    "securitiesInformationProcessorSymbolIdentifier",
    "issueSymbolIdentifier",
    "securitySymbol",
    "issueSymbol",
    "symbol",
]
METADATA = f"https://api.finra.org/metadata/group/otcMarket/name/{DATASET}"
HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}

UP, DOWN, FLAT = 0x3FB950, 0xF85149, 0x8B949E


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            pass
    return {"last_settlement": ""}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=1))


def get_token():
    """Exchange client credentials for a bearer token. None if unavailable.

    The Basic header is base64 of "id:secret" — the colon is required before
    encoding. The token itself is then used as Bearer, not Basic.
    """
    if FORCE_ANONYMOUS:
        print("  FINRA_ANONYMOUS set — skipping credentials deliberately")
        return None
    if not (CLIENT_ID and CLIENT_SECRET):
        return None

    if CREDENTIAL_EXPIRY:
        try:
            left = (date.fromisoformat(CREDENTIAL_EXPIRY) - date.today()).days
            if left < 0:
                print(f"  WARNING: API secret expired {-left} days ago "
                      f"({CREDENTIAL_EXPIRY}). Regenerate it in the FINRA "
                      f"API Console.")
            elif left <= EXPIRY_WARN_DAYS:
                print(f"  WARNING: API secret expires in {left} days "
                      f"({CREDENTIAL_EXPIRY}). Regenerate it in the FINRA "
                      f"API Console.")
        except ValueError:
            pass
    basic = base64.b64encode(
        f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    try:
        r = requests.post(TOKEN_URL,
                          headers={"Authorization": f"Basic {basic}"},
                          timeout=(10, 30))
    except requests.RequestException as e:
        print(f"token request failed: {type(e).__name__}")
        return None
    if r.status_code != 200:
        print(f"token endpoint returned HTTP {r.status_code}: {r.text[:200]}")
        return None
    try:
        token = r.json().get("access_token")
    except ValueError:
        print("token response was not JSON")
        return None
    if token:
        print("  authenticated via OAuth2")
    return token


def auth_headers():
    h = dict(HEADERS)
    token = globals().get("ACCESS_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def show_schema():
    """Print the dataset's real field names. Called when a filter is rejected."""
    try:
        r = requests.get(METADATA, headers=auth_headers(), timeout=(10, 30))
        if r.status_code != 200:
            print(f"  (metadata lookup returned HTTP {r.status_code})")
            return
        meta = r.json()
    except (requests.RequestException, ValueError) as e:
        print(f"  (metadata lookup failed: {type(e).__name__})")
        return

    fields = []
    if isinstance(meta, dict):
        for key in ("fields", "columns", "datasetFields"):
            if isinstance(meta.get(key), list):
                fields = meta[key]
                break
    names = []
    for f in fields:
        names.append(f.get("name") or f.get("fieldName") or str(f)
                     if isinstance(f, dict) else str(f))
    if names:
        print(f"  Dataset '{DATASET}' fields:")
        for n in sorted(names):
            print(f"    {n}")
    else:
        print(f"  Raw metadata: {json.dumps(meta)[:800]}")


def fetch_with(symbol_field):
    """One attempt using `symbol_field` as the filter column."""
    payload = {
        "compareFilters": [],
        "domainFilters": [{"fieldName": symbol_field,
                           "values": query_symbols()}],
        "limit": LOOKBACK_RECORDS,
    }
    try:
        r = requests.post(API, headers=auth_headers(), json=payload,
                          timeout=(10, 40))
    except requests.RequestException as e:
        print(f"request failed: {type(e).__name__}")
        return None, False

    if r.status_code in (401, 403):
        print(f"HTTP {r.status_code} — this endpoint needs credentials. "
              f"A free FINRA API account would be required.")
        return None, False
    if r.status_code == 400 and "not available in this dataset" in r.text:
        # Wrong column name for this dataset — try the next candidate.
        return None, True
    if r.status_code != 200:
        print(f"HTTP {r.status_code}: {r.text[:200]}")
        return None, False
    try:
        return r.json(), False
    except ValueError:
        print("unparseable JSON")
        return None, False


def fetch():
    """Rows for our tickers. Tries each candidate symbol field in turn."""
    for field in SYMBOL_FIELDS:
        rows, retry = fetch_with(field)
        if rows is not None:
            if field != SYMBOL_FIELDS[0]:
                print(f"  (symbol field is '{field}' — move it to the front "
                      f"of SYMBOL_FIELDS)")
            globals()["ACTIVE_SYMBOL_FIELD"] = field
            return rows
        if not retry:
            return None
        print(f"  '{field}' not in this dataset, trying next...")

    print(f"None of {SYMBOL_FIELDS} exist in '{DATASET}'.")
    show_schema()
    return None


def num(row, *keys):
    """First present numeric field among `keys`, or None.

    FINRA field names have shifted over time, so each value is looked up
    under several plausible spellings rather than one hardcoded key.
    """
    for k in keys:
        v = row.get(k)
        if v not in (None, "", "null"):
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def parse(rows):
    """Group by settlement date -> {date: {ticker: metrics}}."""
    by_date = {}
    for row in rows or []:
        raw = ""
        for key in [globals().get("ACTIVE_SYMBOL_FIELD")] + SYMBOL_FIELDS:
            if key and row.get(key):
                raw = str(row[key]).upper()
                break
        sym = canonical(raw) or ""
        alias_used = sym and raw != sym
        settled = row.get("settlementDate") or ""
        if not sym or not settled:
            continue
        current = num(row, "currentShortPositionQuantity")
        previous = num(row, "previousShortPositionQuantity")
        if current is None:
            continue
        by_date.setdefault(settled[:10], {})[sym] = {
            "current": current,
            "previous": previous,
            "change_pct": num(row, "changePercent"),
            "change_abs": num(row, "changePreviousNumber"),
            # Distinct columns — never fall back from one to the other.
            "days_to_cover": num(row, "daysToCoverQuantity"),
            "avg_volume": num(row, "averageDailyVolumeQuantity"),
            "revised": str(row.get("revisionFlag") or "").strip().upper()
                       in ("Y", "TRUE", "1"),
            "split": str(row.get("stockSplitFlag") or "").strip().upper()
                     in ("Y", "TRUE", "1"),
            "filed_as": raw if alias_used else None,
        }
    return by_date


def classify_absent(missing, by_date):
    """Split absent tickers into ('unseen', 'dropped').

    THE OLD MESSAGE NAMED A CAUSE AND NAMED THE WRONG ONE. Every absent ticker
    was reported as "FINRA keys on ticker, so this usually means a symbol
    change", which for a newly listed company is not merely uninformative — a
    stated cause closes the question, and the reader stops looking. ABTC, WYFI
    and SPCX would each have hit it in their first weeks, and the roster gains
    listings regularly now.

    It is also the least likely explanation, because a recorded rename is
    ALREADY handled: canonical() maps every alt_symbol back to its ticker, so
    a renamed company still resolves. Only an UNRECORDED rename produces this,
    which is a much narrower claim than the message made.

    The response carries every settlement date in the window, not only the
    latest, so the roster can be split on evidence already fetched:

      unseen   absent from EVERY date in the window. Nothing has ever been
               reported under this symbol here — a new listing, or a company
               FINRA does not carry. Not a rename: there is no history to have
               been renamed away from.
      dropped  present on an earlier date, absent from the latest. THIS is the
               shape an unrecorded rename makes, and the only case where the
               old message was right.
    """
    ever = set()
    for one_date in by_date.values():
        ever |= set(one_date)
    return (sorted(t for t in missing if t not in ever),
            sorted(t for t in missing if t in ever))


def human(v):
    if v is None:
        return "n/a"
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= div:
            return f"{v/div:.1f}{suf}"
    return f"{v:.0f}"


def build_table(data):
    """Kept to <=28 chars: Discord mobile wraps code blocks past that."""
    def sort_key(item):
        pct = item[1].get("change_pct")
        return -(pct if pct is not None else -999)

    lines = [f"{'':5}{'Short':>7}{'Chg':>7}{'DTC':>6}"]
    lines.append("-" * 25)
    for sym, m in sorted(data.items(), key=sort_key):
        pct = m.get("change_pct")
        chg = f"{pct:+.0f}%" if pct is not None else "n/a"
        dtc = m.get("days_to_cover")
        dtc_s = f"{dtc:.1f}" if dtc is not None else "n/a"
        mark = "*" if pct is not None and abs(pct) >= NOTABLE_CHANGE_PCT else " "
        lines.append(f"{sym:<5}{human(m['current']):>7}{chg:>7}{mark}{dtc_s:>5}")
    return "\n".join(lines)


def build_embed(settled, data, missing, unseen=(), dropped=(), periods=0):
    movers = [s for s, m in data.items()
              if m.get("change_pct") is not None
              and abs(m["change_pct"]) >= NOTABLE_CHANGE_PCT]
    net = sum(m.get("change_pct") or 0 for m in data.values())

    desc = (f"Settlement {settled}. Reported twice monthly and published about "
            f"eight business days later, so this is positioning context rather "
            f"than a live signal.")
    # Two different findings, and they were one sentence with one cause
    # attached. See classify_absent().
    if unseen:
        desc += (f"\n\nNo history in this dataset: {', '.join(unseen)} — "
                 f"absent from all {periods} settlement date(s) in the window, "
                 f"so nothing has been reported under these symbols rather "
                 f"than something having gone missing. Expected for a recent "
                 f"listing.")
    if dropped:
        desc += (f"\n\n**Reported before, absent now: {', '.join(dropped)}** — "
                 f"these appear on an earlier settlement date in the window. "
                 f"FINRA keys on ticker and canonical() already resolves every "
                 f"recorded rename, so check for an UNRECORDED one.")
    if missing and not (unseen or dropped):
        desc += f"\n\n**Not found: {', '.join(missing)}**"
    revised = sorted(s for s, m in data.items() if m.get("revised"))
    if revised:
        desc += f"\n\nRevised by FINRA: {', '.join(revised)}."
    split = sorted(s for s, m in data.items() if m.get("split"))
    if split:
        desc += (f"\n\nStock split flagged: {', '.join(split)} — a large "
                 f"percentage change may be a split artefact, not real "
                 f"covering.")
    aliased = sorted(f"{s} (as {m['filed_as']})"
                     for s, m in data.items() if m.get("filed_as"))
    if aliased:
        desc += f"\n\nFiled under a former symbol: {', '.join(aliased)}."

    return {
        "title": "Short interest",
        "description": desc,
        "color": UP if net > 0 else DOWN if net < 0 else FLAT,
        "fields": [{"name": "\u200b",
                    "value": f"```\n{build_table(data)}\n```"}],
        "footer": {"text": "FINRA · Short = shares short, DTC = days to cover"
                           + (f" · * moved >{NOTABLE_CHANGE_PCT:.0f}%"
                              if movers else "")},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def post(embed):
    try:
        r = send(WEBHOOK_URL, json={"embeds": [embed]}, timeout=25)
    except requests.RequestException as e:
        print(f"webhook failed: {type(e).__name__}")
        return False
    if r.status_code >= 300:
        print(f"webhook returned {r.status_code}: {r.text[:200]}")
        return False
    return True


def main():
    if DRY_RUN:
        print("DRY RUN — nothing posted, state not saved.\n")
    elif not WEBHOOK_URL:
        sys.exit("WEBHOOK_URL_MARKET is not set.")

    globals()["ACCESS_TOKEN"] = get_token()
    if not globals()["ACCESS_TOKEN"]:
        if FORCE_ANONYMOUS:
            pass                      # already announced
        elif CLIENT_ID or CLIENT_SECRET:
            print("  credentials set but token exchange FAILED — falling back "
                  "to anonymous. If results look wrong, the secret has likely "
                  "expired.")
        else:
            print("  no FINRA credentials set — querying anonymously")

    print(f"Querying FINRA for {len(TICKERS)} ticker(s)...")
    rows = fetch()
    if rows is None:
        sys.exit("No data returned.")

    by_date = parse(rows)
    if not by_date:
        sys.exit("No matching records; check the ticker list.")

    latest = max(by_date)
    data = by_date[latest]
    missing = sorted(set(TICKERS) - set(data))
    print(f"Latest settlement: {latest} — {len(data)} of {len(TICKERS)} found")

    try:
        age = (date.today() - date.fromisoformat(latest)).days
    except ValueError:
        age = None
    if age is not None and age > STALE_WARN_DAYS:
        sys.exit(f"Newest settlement is {age} days old — FINRA publishes twice "
                 f"a month, so the dataset '{DATASET}' is likely wrong or "
                 f"deprecated. Not posting.")
    unseen, dropped = classify_absent(missing, by_date)
    if unseen:
        print(f"  no history in {len(by_date)} settlement date(s): "
              f"{', '.join(unseen)}  (recent listing, or not carried)")
    if dropped:
        print(f"  REPORTED BEFORE, ABSENT NOW: {', '.join(dropped)}  "
              f"(unrecorded rename?)")

    state = load_state()
    if state.get("last_settlement") == latest and not DRY_RUN:
        print(f"Already posted {latest}. Nothing to do.")
        return

    embed = build_embed(latest, data, missing, unseen, dropped, len(by_date))
    print()
    print(embed["fields"][0]["value"])
    # The description carries the revision / split / alias notes, which are
    # exactly what a dry run needs to show.
    for line in embed["description"].split("\n"):
        line = line.strip()
        if line and not line.startswith("Settlement "):
            print(f"  {line}")

    if DRY_RUN:
        print(f"\nDry run: would post settlement {latest}. State not saved.")
        return

    if post(embed):
        state["last_settlement"] = latest
        save_state(state)
        print(f"Posted settlement {latest}.")
    else:
        sys.exit("Post failed; state not saved so it retries next run.")


if __name__ == "__main__":
    main()
