#!/usr/bin/env python3
"""
Press release monitor -> Slack or Discord.

Watches two sources per company:
  1. SEC EDGAR filings (8-K for US issuers, 6-K for foreign private issuers)
  2. The company's own IR newsroom RSS feed, if it has one

Dedupes against state.json so each item is posted exactly once.
"""

import html
import json
import operator
import os
import re
import socket
import sys
import time
import xml.etree.ElementTree as ET
from calendar import timegm
from collections import Counter, namedtuple
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import feedparser
import requests

import watchlist
import earnings_dates as ed
import filing_subject
import first_run
import page_text
import webhook_post
# ------------------------------------------------------------------ CONFIG

# The watchlist lives in watchlist.py — one record per company, one edit to add
# one.
#
# EXTRA_CIKS is keyed by CIK because CIKs are permanent and tickers are not.
# This sector renames constantly and SEC's ticker lookup file lags renames by
# weeks, so pinning by CIK sidesteps that entirely.
#
# IR_FEEDS is keyed by TICKER. It was previously keyed by display label — a mix
# of tickers and company names — so nothing joined a feed to its company, and a
# company could be dropped from the watchlist while its feed kept being polled.
# Feed URLs are unchanged; only the log labels differ.
TICKERS = []  # Ticker lookup is fragile across renames; see EXTRA_CIKS above.
EXTRA_CIKS = watchlist.ciks()          # {ticker: (cik, name)}
IR_FEEDS = watchlist.ir_feeds()        # {ticker: url}, companies that have one

# EVERY COMPANY ON THE ROSTER IS NOW COVERED BY SOMETHING FASTER THAN EDGAR.
# Five different ways, because six companies publish no feed on their own
# newsroom, and each turned out to be a different problem:
#
#   own IR feed          ten companies, IR_FEEDS
#   newswire feed        BGDE — GlobeNewswire's organization feed
#   separate IR host     WYFI — whitefiber.investorroom.com, found by
#                        autodiscovery OUT of a Webflow shell that has no
#                        headlines in it
#   scrape               HUT and GLXY — server-side HTML, scrape_hut8()
#                        and scrape_galaxy(). GLXY ALSO has a feed, on its IR
#                        host; it is the only company read two ways, and the
#                        overlap is deduped by suppress_cross_host()
#   CMS API              DGXX — public Strapi, read_dgxx()
#                        ABTC — public Sanity, read_abtc()
#
# The lesson that took four attempts: a newsroom with no readable HTML does not
# mean no feed. Three of the four had a machine-readable source somewhere other
# than the company's own domain, and checking that domain alone is what kept
# concluding otherwise.
#
# DGXX carries TWO TRAPS that both parse cleanly while being dead, and neither
# must ever be wired up: the old GlobeNewswire organization feed still returns
# 20 items, none newer than 2025-12-24; and digipowerx.com/sitemap.xml lists
# 100 release URLs whose lastmod values are one identical rebuild stamp, with
# nothing since 2025.
#
# HUT also publishes no feed, but is NOT one of those: its releases render
# server-side and come back complete in a plain fetch, so it is scraped instead
# — see scrape_hut8(). That closes a latency gap rather than a blind spot;
# everything material reaches EDGAR as an 8-K eventually, just hours later.
HUT_PAGE = "https://www.hut8.com/news-insights/press-releases"

# GLXY is the same case as HUT and was established the same way: no feed
# anywhere — autodiscovery, footer anchors, every platform path on this roster
# and the host roots were all tried on 2026-08-08 — and a newsroom that comes
# back complete in a plain fetch. Scraped, see scrape_galaxy().
GLXY_PAGE = "https://www.galaxy.com/newsroom"
# Where Galaxy's own investor releases live. The newsroom links to them from
# cards that otherwise point at other publishers, so the host is the test.
GLXY_IR_HOST = "investor.galaxy.com"

# DGXX publishes no feed anywhere — not on its own domain, and not on either
# wire it has used. Its newsroom is a Next.js shell backed by a PUBLIC Strapi
# CMS, which is read directly. A JSON contract, so more stable than the HUT
# scrape, but on infrastructure with a weaker guarantee: see read_dgxx().
DGXX_API = ("https://thankful-miracle-1ed8bdfdaf.strapiapp.com"
            "/api/press-releases")
DGXX_PAGE = "https://www.digipowerx.com/press-releases"

# ABTC publishes no feed either, and is NOT the HUT shape: abtc.com/news is a
# client-rendered infinite scroll. Its first page IS delivered in the HTML, but
# with no date-adjacent-to-title structure, so a cheap scrape does not apply —
# 28 release slugs against 3 loose dates in the markup, which is guesswork
# rather than a hard parse. The list is backed by a PUBLIC SANITY DATASET,
# which is read directly. Same shape as DGXX, same vendor-host caveat: see
# read_abtc().
ABTC_API = ("https://6zk22fw5.apicdn.sanity.io/v2024-01-01"
            "/data/query/production")
ABTC_PAGE = "https://www.abtc.com/news"
ABTC_RELEASE = "https://www.abtc.com/news-and-insights/{slug}"
# 22 pressRelease documents on 2026-08-08. The floor is the failure treatment,
# not a statistic — see read_abtc().
ABTC_FLOOR = 5

# An explicit horizon for DGXX, passed to check_staleness() as a floor. The
# shared check would compute 60d from the 25 items it fetches; this comes from
# the full 197-item history instead — 75 releases over 24 months, median gap 8
# days, LONGEST observed gap 34. Better evidence than a 25-item window, so the
# shared check defers to it. See check_staleness().
DGXX_STALE_DAYS = 90

# ------------------------------------------------------- STALENESS CHECK ----
#
# The loud failures are already handled: a fetch error, a non-200 and a parse
# error each log distinctly. This covers the QUIET one — a source returning
# HTTP 200 with valid content, correct timestamps, and nothing new for months.
#
# That is not hypothetical. Two sources failed exactly this way in one day:
# DGXX's old GlobeNewswire feed served 20 well-formed items with nothing newer
# than 2025-12-24, and digipowerx.com/sitemap.xml listed 100 URLs sharing one
# identical rebuild timestamp. Both would have looked healthy in every log line
# indefinitely. A company changing IR platform, changing newswire, or having a
# feed quietly retired all produce this shape.
#
# NO FIXED HORIZON WORKS, because cadences differ by an order of magnitude
# across this roster — measured, collapsed to distinct publication days:
#
#   NUAI 5d    IREN 6d    WYFI 6d    SLNH 7d    MARA 8d    DGXX 8d
#   WULF 9d    BKKT 13d   BGDE 13d   CIFR 14d   VIP 15d    DRK 15d
#   CLSK 15d   HUT 18d
#
# So each source is judged against ITS OWN median gap, the same principle the
# rest of the repo uses for every metric: never a bare absolute.
#
# THE MULTIPLE AND THE FLOOR DO DIFFERENT JOBS, and neither is redundant.
# Calibrated against all fourteen live sources plus one known-dead control:
#
#   the multiple  makes SLOW feeds wait longer than the floor. CLSK, VIP and
#                 DRK fire at 90d, HUT at 111d. A flat 60d would fire on them
#                 during an ordinary lull.
#   the floor     stops FAST feeds firing during an ordinary quiet spell. At
#                 6x alone NUAI would fire after 30 days of silence, which is
#                 a perfectly normal month for a company that usually
#                 publishes weekly.
#
# 6x is the tightest multiple with no false positives across the fourteen: the
# worst healthy source sits at 5.0x and the dead control at 31.8x.
STALE_MULTIPLE = 6
STALE_FLOOR_DAYS = 60

# Distinct publication days needed before a median means anything. Below this,
# "not enough history to judge" is reported as its own state rather than
# passing silently — a median from two gaps is not evidence.
STALE_MIN_DAYS = 4


# EDGAR form types to watch. 8-K = US material events. 6-K = foreign issuers.
# Add "10-Q", "10-K" if you want periodic reports too.
# EDGAR's type filter is a PREFIX match, which does useful work here:
#   "8-K"  also catches 8-K/A       "10-Q" also catches 10-Q/A
#   "424"  catches 424B1 ... 424B8  "SC 13D" also catches SC 13D/A
FORM_TYPES = [
    "8-K",     # US material events; press releases attach as EX-99
    "6-K",     # same, foreign private issuers
    "424",     # prospectus supplements. An offering being priced.
    # Registration statements. 424 catches the prospectus that FOLLOWS one,
    # but the registration itself is filed weeks earlier and is the first
    # public signal that a raise is coming. S-1 is a first-time or ineligible
    # registrant; S-3 is a shelf, which is how most secondaries and ATM
    # programmes here are actually run. Prefix matching covers S-1/A and S-3/A,
    # and amendments matter: a company can sit on a shelf for months and the
    # amendment is often the sign it is about to be used.
    "S-1",
    "S-3",     # shelf registration
    # Proxy statements, but ONLY posted when they propose raising the
    # authorized share count — see proxy_title(). Prefix matching is
    # safe: "DEFA14A" does not start with "DEF 14A", the fourth
    # character being A rather than a space, so the soliciting material
    # around a proxy is not swept in with it.
    "DEF 14A",
    "PRE 14A",
    "10-Q",    # quarterly financials
    "10-K",    # annual financials
    "20-F",    # annual, foreign private issuers
    "40-F",    # annual, Canadian MJDS filers
    # BOTH spellings are needed. The SEC moved Schedule 13D/G to structured XML
    # filings and the EDGAR form-type string changed from "SC 13D" to
    # "SCHEDULE 13D" — and "SCHEDULE 13D".startswith("SC 13D") is False,
    # because the fourth character is H rather than a space.
    #
    # The old prefix silently matched nothing from that point on. It was found
    # only because a real 13D on Sphere 3D went unposted. `SC 13D` is retained
    # for filings made before the changeover.
    "SC 13D",
    "SCHEDULE 13D",  # activist / >5% stake disclosures
    # 13G is the PASSIVE counterpart to 13D: same >5% threshold, but filed by
    # holders with no intent to influence control, which in practice means
    # index funds and most institutions. Expect routine February amendments
    # rather than events. Both spellings for the same reason as 13D above.
    #
    # If this proves too noisy in the filings channel, move it to the insider
    # channel rather than dropping it. Ownership changes are a different kind
    # of news from company announcements, which is why Form 4 lives there.
    "SC 13G",
    "SCHEDULE 13G",  # passive / >5% stake disclosures
    #
    # A SECOND COMPONENT ALSO READS THESE, and it is not a duplicate to be
    # removed. holder_events.py parses the structured XML behind every 13D/G
    # and posts arrivals, position changes and declared exits to the INSIDER
    # channel. This component announces that a filing exists; that one reads
    # it. Same source, different question — the relationship regsho_volume.py
    # and short_interest.py already have.
    #
    # Removing either leaves a real gap: without this the filing is not
    # announced at all, and without that the reader learns a 13D was filed and
    # not who crossed what.
    # "NT " covers the whole late-filing family under Rule 12b-25: NT 10-K,
    # NT 10-Q, NT 20-F, NT 40-F and any future sibling. Listing two of them
    # individually meant NT 20-F was missing entirely — found by the drift
    # detector on its first run, and it is precisely the form IREN or DGXX
    # would file if an annual report ran late.
    #
    # Low volume, high signal: a company telling the SEC it cannot file on time
    # is worth knowing about whichever annual form it files.
    "NT ",
]

# The EX-99 exhibit check only makes sense for press-release-bearing forms.
# Applying it to a 10-Q or 424 would discard every one of them.
EXHIBIT_CHECK_FORMS = {"8-K", "6-K"}

# If True, an EDGAR filing is only posted when it actually attaches a press
# release (an EX-99 exhibit). Filters out pure administrative 8-Ks.
# Costs one extra HTTP request per new filing.
PRESS_RELEASE_EXHIBIT_ONLY = True

# Optional keyword filter, applied to titles. Empty list = post everything.
# e.g. ["acquisition", "dividend", "guidance"]
KEYWORDS = []

# Hard age floor. A filing older than this is marked seen but NEVER posted,
# whatever the state file says.
#
# The cap alone is not enough. state.json answers "have I seen this?", which
# silently becomes "no" for thousands of old filings whenever the state is
# reset or the data source starts returning deeper history. Migrating from
# browse-edgar (40 filings per form) to the submissions API (~1,000 filings of
# all types) did exactly that: 1,471 historical filings looked new at once and
# the channel got 65 messages of old news.
#
# An age floor is independent of state, so backfill can never be mistaken for
# news. Keep it comfortably above the run interval.
# ITS JOB CHANGED ON 2026-08-09 AND THE VALUE DID NOT. It used to be the only
# thing standing between a roster addition and a wall of backdated posts;
# baseline_companies() now does that completely and by company, so the floor
# no longer has anything to do with adding a ticker.
#
# What it still does is narrower and is NOT the outage case. A SOURCE THAT
# CHANGES WHAT IT SERVES is the demonstrated risk: read_dgxx() asks for 25 of
# the 197 releases its CMS holds, and a pageSize or default that moved would
# make every one of the other 172 unseen, old, and eligible. The floor records
# them silently instead. Feeds do this too — BGDE's serves 20 where most serve
# 10.
#
# The cost is real and it HAS BEEN PAID: a source dark for longer than seven
# days loses everything it published in the meantime but the last week. This
# used to say that had never happened, which was true of the workflow (its
# longest gap is about five hours) and false of a single source. On 2026-11-03
# seven feeds came back after 682 failed reads and the Q3 date announcements
# of IREN, BGDE, BKKT and BTDR were read for the first time and dropped, with
# only a count in the log. The limit is kept; the silence is not. See
# missed_while_dark(), which names what a returning source lost.
#
# IT IS ALSO WHAT DELIBERATELY GUARDS IR FEEDS, and that is a decision rather
# than an omission. `ir_feeds` is the one tracked set in this repo with no
# first-run namespace. Adding a feed was measured: commit 20a42ac added three
# on 2026-08-08, and the next run posted FOUR items out of 60 new, the floor
# having dropped 55. Unlike a new company or a newly tracked form type, the
# company was already being watched through EDGAR, so a three-day-old release
# surfaced by a new feed is current news rather than backfill — exactly what
# this floor exists to let through. See docs/rejected.md; the idea was
# proposed three times in one day before anyone read that run's log.
MAX_AGE_DAYS = 7

# Only EDGAR filings from the last N days enter the dedupe set at all.
# Nothing older can post (MAX_AGE_DAYS), so remembering it is pure state-file
# bloat: the submissions endpoint returns ~1,000 filings per company, which
# put 4,275 ids in state.json for a watchlist of eleven.
#
# Must stay comfortably above MAX_AGE_DAYS — the gap is the safety margin for
# a workflow outage. Not applied to IR feed items, which are ~10 per feed and
# whose timestamps are less reliable.
RETAIN_DAYS = 30

# Safety valve: never post more than this in one run, per channel.
# Sized for earnings season: ~10 companies x (8-K + 10-Q + IR item) landing in
# one window. Overflow is discarded, not queued, so leave headroom.
MAX_POSTS_PER_RUN = 40
MAX_INSIDER_POSTS_PER_RUN = 25

# Insider transactions, routed to their own webhook. Only runs when the
# WEBHOOK_URL_INSIDER secret is set, so it's opt-in.
#
# NOTE on the query: EDGAR's type filter is a prefix match, so type=4 also
# returns 40-F and 424B*. Entries are therefore filtered against
# INSIDER_ALLOWED_FORMS using the form type EDGAR reports on each entry.
# Form 3 is an insider's INITIAL statement of ownership, filed within 10 days
# of becoming an officer, director or >10% holder. It reports no transaction,
# so it is not a trade — but it is the first appearance of a new insider, and
# on a watchlist where boards turn over it is worth seeing. Form 4 is the
# ongoing transaction report.
#
# Form 5 is deliberately excluded: an annual catch-up of small or exempt
# transactions that should have been reported already, filed in bulk after
# year end. High volume, low signal.
# Form 144 is an affiliate's NOTICE OF INTENT to sell restricted stock,
# filed before the sale. It is not a Section 16 form, and that is the
# point: measured 2026-08-13, one filer on this roster files 144s for HUT
# and appears in none of its Form 4s under any CIK, so his sales are
# invisible to this channel without it. Median lead over the Form 4 that
# does follow is 2 days (36 of 40 sampled; 8 same-day). See
# probe_form_144.py and docs/press-monitor.md.
INSIDER_ALLOWED_FORMS = {"3", "3/A", "4", "4/A", "144", "144/A"}

# ------------------------------------------------------------------ RUNTIME

socket.setdefaulttimeout(25)

WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
INSIDER_WEBHOOK_URL = os.environ.get("WEBHOOK_URL_INSIDER", "").strip()
# Operational notices only, never market content. The same channel
# failure-notice.yml posts to, and for the reason stated there: infrastructure
# noise in a market channel degrades the thing that makes it worth reading.
OPS_WEBHOOK_URL = os.environ.get("WEBHOOK_URL_OPS", "").strip()
# Dry run: fetch, evaluate, print what WOULD post — but post nothing and,
# critically, do NOT save state. Saving would mark everything seen and the
# next real run would then post nothing at all.
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
# SEC requires a descriptive User-Agent with a contact address.
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip()
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

# A BROWSER-LIKE USER-AGENT IS A PER-HOST BET, NOT A SAFE DEFAULT, AND LOSING
# THE BET LOOKS LIKE AN OUTAGE RATHER THAN A REJECTION. That was learned twice,
# and the second time inverted the answer: the default here is an IDENTIFYING
# User-Agent, and was a browser string until 2026-09-09.
#
# ROUND ONE, 2026-08-11. GlobeNewswire stalled a browser-claiming request from
# this runner and answered a plain one in a tenth of a second. Measured against
# both the org feed and an ordinary release page, two URLs per case so the
# result could not be read as being about feeds:
#
#   Chrome/126 (what IR_AGENT then sent)  ReadTimeout after 15s
#   Chrome/140, browser Accept            ReadTimeout after 15s
#   Firefox/131, browser Accept           ReadTimeout after 15s
#   Feedly's UA                           ReadTimeout after 15s
#   python-requests, curl, no UA at all   200 in 0.0-0.1s, 20 entries
#   an identifying UA naming this tool    200 in 0.0s, 20 entries
#
# The reading is that a browser UA arriving from a datacenter IP with no
# matching fingerprint scores worse than an honest non-browser client. BGDE's
# feed was never dead: it served 20 entries throughout, to anyone not claiming
# to be Chrome. It cost 22 hours of silent outage and five probe dispatches to
# establish, because a stall is indistinguishable from a dead host. The
# conclusion drawn was a one-host exception, and that browser UAs remained
# right for everyone else.
#
# ROUND TWO, 2026-09-09: THE EXCEPTION WAS THE RULE. Seven more hosts began
# stalling the same Chrome/126 string between 13:00 and 17:05 UTC that day,
# BKKT, IREN, VIP, DRK, CIFR, GLXY and BTDR, all on one investor-relations
# platform. NOTHING IN THIS REPO CHANGED. The string aged into a blocked
# signature: Chrome/126 was current when it was written and is about two years
# stale now, which is what a WAF scoring browser versions treats as a bot. A
# failure that arrives with no commit to blame is why the history explained
# nothing. It cost three failed runs a day: a stalled feed burns 30s, then a
# 90s retry, then a gap, so seven of them eat about 17 of the 55-minute budget
# per pass and every pass died before finishing.
#
# Measured across all 19 feeds on 2026-09-09, changing ONLY the User-Agent and
# leaving Accept, Accept-Language and Connection exactly as they were:
#
#   Chrome/126, as shipped   8 of 19 stall at 15s, 11 answer
#   identifying UA           18 of 19 answer 200 in 0.1-0.4s
#
# The exception is DRK, HTTP 401, a feed already dead for unrelated reasons: it
# refuses in 0.2s and costs no budget. NOT ONE HOST ON THIS ROSTER REQUIRES A
# BROWSER UA, including GlobeNewswire, which answers the plain default with 20
# entries in 0.2s. Re-derive with probe_ir_headers.py.
#
# A PINNED BROWSER UA DECAYS, and that is the durable lesson rather than the
# behaviour of any one WAF. An identifying string stays true; a browser string
# is a claim with an expiry date and no alarm on it.
#
# The identifying UA is chosen over curl or an absent header even though all
# three work: it is what a host operator sees in their logs, and this repo
# already identifies itself by name to the SEC for the same reason.
IR_AGENT = (
    "InfraMonitor/1.0 (press release monitor; "
    "contact via github.com/NTRS-ZIB/RSS-Feed)"
)

# EMPTY SINCE 2026-09-09, and kept rather than deleted. Its one entry was
# www.globenewswire.com, which needed the identifying UA back when the default
# was a browser string. The default IS that UA now, so the override would set
# what the host already gets, and an exception that changes nothing is a claim
# that something is special when it is not.
#
# The MECHANISM stays because the next host that genuinely needs different
# headers should get an entry here carrying its measurement, rather than a
# change to the shared default. Being empty, it now matches nothing, which is
# the shape this repo warns about: headers_for's lookup is exercised only by
# the synthetic entry in test_press_monitor.py. Do not delete that test on the
# grounds that the dict is empty.
HOST_HEADERS = {}

IR_HEADERS = {
    "User-Agent": IR_AGENT,
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9,"
              " text/html;q=0.8, */*;q=0.7",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "close",
}
TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
# One request per company returns every recent filing, replacing what used to
# be ~10 browse-edgar calls plus an index fetch per candidate. The legacy
# cgi-bin/browse-edgar endpoint is slow and times out under load; this is the
# modern JSON API and is markedly more reliable.
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{acc}-index.htm"

# 8-K item numbers that carry a press release. Replaces fetching each filing's
# index page to look for an EX-99 exhibit — the items are already in the
# submissions payload, so this costs no extra request.
#   2.02 results   7.01 Reg FD   8.01 other events
PRESS_RELEASE_ITEMS = {"2.02", "7.01", "8.01"}

# Material events posted whether or not a press release accompanies them.
# Checked BEFORE the exhibit filter, because the whole point is that these
# usually arrive without one.
#
# The exhibit filter is best at removing the filings you most want. A company
# restating its financials is the case LEAST likely to issue a press release
# about it, so the filter that keys on "is there a press release" removes it
# every time. Measured across all fourteen companies' full histories — 1,986
# 8-K filings as of 2026-08-03. Re-derive with audit_8k_items.py; the totals
# drift upward as filings accumulate, so it is the RATIOS that are the argument:
#
#   4.02  10 appearances, ALL TEN dropped        (a restatement, never announced)
#   4.01  32 appearances, 94% dropped            (auditor change)
#   3.01  65 appearances, 75% dropped            (delisting notice)
#   1.03  never occurred on this roster          (which is the point of watching)
#
# The case that prompted this: NUAI filed `items=4.02` alone on 2026-07-30 — a
# restatement with no other item code and no press release — and it was dropped.
#
# 5.02 director/officer change was CONSIDERED AND EXCLUDED. It is 75% dropped
# across 300 filings, but adding it would post ~1.9/month against ~1.3/month for
# all seven of these combined, and the concentration shows why: BKKT filed 5.02
# six times between 2025-08-12 and 2025-11-14, MARA and SLNH 52 times each. That
# is board churn, not officer departures, and the item code cannot separate "CFO
# resigns abruptly" from "board appoints a fourth independent director". The
# insider channel already covers the people-acting side.
#
# 1.02 (terminated agreement — more often an expiry than a rupture, 59% already
# post with a release) and 2.01 (one dropped filing in nineteen months) were
# also considered and left out.
#
# 3.02 UNREGISTERED EQUITY SALES ADDED 2026-09-09, on a re-run of
# audit_8k_items.py over 3,051 filings across all 22 companies. It is dilution
# arriving without an announcement, which is the same shape as 4.02: the filing
# a company is least likely to put a release behind. 275 appearances, 137
# dropped, and +21 posts since 2025 at ~1.1/month, about what all seven items
# above produce together (22 since 2025, ~1.2/month), so it roughly doubles a
# small number rather than changing what the channel is.
#
# 1.01 MATERIAL AGREEMENT ADDED 2026-09-09, and it is the one entry here that
# runs AGAINST the volume argument used two paragraphs up. 756 appearances,
# 415 dropped, the largest droppable category on the roster, and +84 posts
# since 2025 at ~4.4/month: 3.7x everything else in this set combined, and
# more than the ~3.4/month that got 5.02 excluded. The concentration is the
# same shape too, MARA 69, RIOT 45, CLSK 39, SLNH 39, BGDE 35.
#
# It is here anyway, because the 5.02 exclusion stood on THREE legs and only
# one of them applies. 5.02 was also excluded because the item code cannot
# separate a CFO resigning abruptly from a fourth independent director being
# appointed, and because the insider channel already covers the people-acting
# side. NOTHING ELSE IN THIS REPO REPORTS MATERIAL AGREEMENTS, and for a
# roster of power-hungry infrastructure companies a material definitive
# agreement is a power contract, a hosting deal or a financing, which is the
# substance the channel exists for. docs/handoff.md names an Item 1.01 8-K as
# the settling test for whether CIFR and NUAI are contesting the same Ector
# County generation, and until now the component could not have shown it.
#
# THE RATE IS THE THING TO WATCH, and the honest position is that ~4.4/month
# is a bet rather than a measurement of usefulness. If it turns out to be
# amended leases and equipment orders, this is the line to take back out. The
# drop log added in the same commit makes that judgeable from ordinary run
# output rather than from another audit.
#
# The prompting case: a Sphere 3D 1.01 dropped on 2026-09-08, found only
# because a human asked where it had gone.
#
# NEVER ADD 9.01. It is an attachment marker appearing on 2,410 of 3,051
# filings (2026-09-09) and means nothing on its own; including it would post
# essentially every 8-K and silently undo the exhibit filter entirely.
ALWAYS_POST_ITEMS = {
    "1.01",   # Material agreement entered
    "1.03",   # Bankruptcy or receivership
    "2.04",   # Obligation accelerated
    "2.06",   # Material impairment
    "3.01",   # Delisting notice / listing rule
    "3.02",   # Unregistered equity sales
    "4.01",   # Auditor change
    "4.02",   # Non-reliance on prior financials
    "5.01",   # Change in control
}

# Always-post items render amber rather than the default blue. A reader's prior
# on a main-channel post is "the company announced something"; these are the
# inverse — material filings the company chose NOT to announce — and that
# inversion is worth a colour rather than another line of prose. The
# ITEM_LABELS text in the title already carries the specifics. No collision
# with the insider channel's amber: different webhook.
UNANNOUNCED_COLOR = 0xD29922

# 8-K item codes in plain English, for Discord titles. SEC only supplies a
# document label (usually just "8-K"), which is redundant next to the form
# type already shown in the footer.
ITEM_LABELS = {
    "1.01": "Material agreement entered",
    "1.02": "Material agreement terminated",
    "1.03": "Bankruptcy or receivership",
    "1.04": "Mine safety",
    "1.05": "Cybersecurity incident",
    "2.01": "Acquisition or disposition completed",
    "2.02": "Results of operations",
    "2.03": "Direct financial obligation created",
    "2.04": "Obligation accelerated",
    "2.05": "Exit or disposal costs",
    "2.06": "Material impairment",
    "3.01": "Delisting notice / listing rule",
    "3.02": "Unregistered equity sales",
    "3.03": "Security holder rights modified",
    "4.01": "Auditor change",
    "4.02": "Non-reliance on prior financials",
    "5.01": "Change in control",
    "5.02": "Director or officer change",
    "5.03": "Bylaws or fiscal year change",
    "5.04": "Employee plan trading suspension",
    "5.05": "Code of ethics amended",
    "5.06": "Shell company status change",
    "5.07": "Shareholder vote results",
    "5.08": "Shareholder director nominations",
    "7.01": "Reg FD disclosure",
    "8.01": "Other events",
    "9.01": "Financial statements and exhibits",
}

# Boilerplate: appears on almost any 8-K carrying an attachment, so it says
# nothing on its own. Suppressed unless it is the only item listed.
GENERIC_ITEMS = {"9.01"}

# Plain-English names for the other forms, longest prefix wins.
FORM_LABELS = {
    "NT ": "LATE FILING NOTICE",
    "NT 10-K": "LATE FILING NOTICE — annual report",
    "NT 10-Q": "LATE FILING NOTICE — quarterly report",
    # Both spellings, for the reason given in FORM_TYPES.
    "SC 13D": "Activist stake disclosure (>5%)",
    "SCHEDULE 13D": "Activist stake disclosure (>5%)",
    "SC 13G": "Passive stake disclosure (>5%)",
    "SCHEDULE 13G": "Passive stake disclosure (>5%)",
    "S-1": "Registration statement",
    "S-3": "Shelf registration",
    "424": "Prospectus supplement — offering",
    "10-Q": "Quarterly report",
    "10-K": "Annual report",
    "20-F": "Annual report (foreign issuer)",
    "40-F": "Annual report (Canadian issuer)",
    "6-K": "Foreign issuer report",
    "8-K": "Material event",
    "144": "Proposed insider sale",
    "DEF 14A": "Proxy statement",
    "PRE 14A": "Proxy statement (preliminary)",
}


def sec_headers(host):
    return {
        "User-Agent": SEC_USER_AGENT,
        "Accept-Encoding": "gzip, deflate",
        "Host": host,
    }


def sec_get_json(url, host, tries=2):
    """GET JSON from an SEC host. Returns parsed JSON, or None if it could not
    be read. Every None has a line above it in the log saying why.

    Timeouts are a (connect, read) tuple. A bare scalar applies to BOTH
    phases separately, so a single stalled request could consume 60s rather
    than 30 — which, multiplied by retries and form types, was enough to
    blow the workflow's 10-minute budget.
    """
    for attempt in range(tries):
        try:
            r = requests.get(url, headers=sec_headers(host), timeout=(8, 20))
            if r.status_code == 200:
                time.sleep(0.15)  # stay well under SEC's 10 req/sec ceiling
                return r.json()
            if r.status_code == 404:
                print(f"  not found: {url}", file=sys.stderr)
                return None
            if r.status_code in (429, 503):
                print(f"  HTTP {r.status_code} for {url}, attempt "
                      f"{attempt + 1} of {tries}", file=sys.stderr)
                time.sleep(3 * (attempt + 1))
                continue
            print(f"  HTTP {r.status_code} for {url}", file=sys.stderr)
            return None
        except requests.RequestException as e:
            print(f"  {type(e).__name__}, retrying", file=sys.stderr)
            time.sleep(2)
        except ValueError:
            print(f"  unparseable JSON from {url}", file=sys.stderr)
            return None
    return None


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            print("state.json unreadable, treating as first run", file=sys.stderr)
    return {"seen": [], "initialized": False}


def save_state(state, items_this_run=0):
    """Persist state, retaining enough history to cover a full run's visibility.

    The retained list MUST be longer than the number of items one run can see,
    or items age out of state, reappear as "new", and get re-posted. Since
    visibility scales with the watchlist, the cap scales with it too.
    """
    # 3x a run's visibility is the real protection; the constant is just a
    # sane minimum. It was 4000 when a run saw ~4,200 ids. With RETAIN_DAYS a
    # run sees ~130, so 4000 would pin the file at ~250KB of dead history.
    floor = max(1000, items_this_run * 3)
    state["seen"] = state["seen"][-floor:]
    STATE_FILE.write_text(json.dumps(state, indent=1))
    print(f"State: {len(state['seen'])} ids retained (cap {floor}).")


def resolve_ciks(tickers):
    """Map tickers to zero-padded CIKs using SEC's official lookup file."""
    raw = sec_get(TICKER_MAP_URL)
    if not raw:
        print("Could not fetch SEC ticker map; aborting.", file=sys.stderr)
        sys.exit(1)
    data = json.loads(raw)
    by_ticker = {
        row["ticker"].upper(): (str(row["cik_str"]).zfill(10), row["title"])
        for row in data.values()
    }
    resolved, missing = {}, []
    for t in tickers:
        hit = by_ticker.get(t.upper())
        if hit:
            resolved[t.upper()] = hit
        else:
            missing.append(t)
    if missing:
        print(f"Not found on EDGAR (check the ticker): {', '.join(missing)}",
              file=sys.stderr)
    return resolved


def form_matches(form, prefixes):
    """EDGAR-style prefix match: '8-K' also matches '8-K/A'."""
    return any(form.startswith(p) for p in prefixes)


def form_core(form):
    """Alphanumeric core of a form type: 'SC 13D/A' -> 'SC13D'.

    Amendment suffixes and spacing are stripped so that two spellings of the
    same filing can be compared for family resemblance.
    """
    return re.sub(r"[^A-Z0-9]", "", form.upper().split("/")[0])


# Obsolete forms that will never be filed again but still sit in old filing
# histories. Flagging them every run would turn the warning into noise, and a
# warning that always fires is one nobody reads.
DRIFT_IGNORE = {
    "10KSB", "10QSB", "10KSB/A", "10QSB/A",   # small-business forms, ended 2009
    "10-KSB", "10-QSB", "10-K405",
}


def drift_candidates(seen_forms):
    """Forms that resemble something tracked but do not match it.

    A form type that matches nothing produces exactly the same output as one
    whose filings never occur: no posts, no error, no log line. `SC 13D` sat in
    FORM_TYPES matching nothing after the SEC renamed the form type to
    `SCHEDULE 13D`, and it was found only when a real activist stake in a
    watchlist company went unreported.

    The rule that catches it without knowing the new spelling in advance: if an
    unmatched form's core CONTAINS a tracked prefix's stem, the two are
    probably the same filing under a changed name. A tracked prefix's stem is
    its core with a leading `SC`, `SCHEDULE`, `NT` or `FORM` stripped, because
    those words are exactly what a rename changes: `SC 13D` -> core `SC13D` ->
    stem `13D`, which is contained in `SCHEDULE 13D` -> core `SCHEDULE13D`.

    **The containment is one-directional, and deliberately so.** An earlier
    version of this docstring said "or vice versa", which the code has never
    done. Adding the reverse — an unmatched core contained in a tracked stem —
    would only catch a rename that SHORTENS the form type, which is not the
    direction renames have gone, and it would fire on every short form type
    that happens to sit inside a tracked one. This detector's whole value is
    that it stays quiet enough to still be read, so the asymmetry is the
    feature. `test_press_monitor.py` pins it, so changing it means changing a
    test that says what it is doing.
    """
    tracked = list(FORM_TYPES) + sorted(INSIDER_ALLOWED_FORMS)
    # Cores short enough to appear inside unrelated forms would match
    # everything, so require a distinctive stem.
    stems = {p: re.sub(r"^(SC|SCHEDULE|NT|FORM)", "", form_core(p)) for p in tracked}
    out = []
    for form in sorted(seen_forms):
        if form in DRIFT_IGNORE:
            continue
        if form_matches(form, tracked) or form in INSIDER_ALLOWED_FORMS:
            continue
        core = form_core(form)
        for prefix, stem in stems.items():
            if len(stem) >= 3 and stem in core:
                out.append((form, prefix))
                break
    return out


def always_post_items(item):
    """Whether this filing carries an item that posts regardless of a release.

    Set intersection, so a filing listing several items works whatever the
    order — an 8-K is routinely `4.02,9.01` or `3.01` alone, and both must
    match. Never depends on a single item or on position.
    """
    if not str(item.get("form") or "").startswith("8-K"):
        return False
    raw = item.get("items") or ""
    codes = {i.strip() for i in raw.split(",") if i.strip()}
    return bool(codes & ALWAYS_POST_ITEMS)


def posts_unannounced(item):
    """Whether this filing is an always-post item the company did NOT announce.

    Two different questions were one flag until 2026-09-09. "Post this
    regardless" is always_post_items above. "Render it amber, meaning the
    company kept quiet about it" is this, and it is the narrower claim: a
    filing that carries BOTH an always-post item and a press-release item was
    announced, and colouring it amber asserts something false about the
    company rather than merely being untidy.

    It never mattered while the set was 1.03, 2.04, 2.06, 3.01, 4.01, 4.02 and
    5.01, because a restatement or a delisting notice almost never arrives with
    a release. It matters the moment an ordinary business item joins the set,
    and 2026-09-09 added two: of 756 Item 1.01 filings on this roster 341
    already post because they carry 2.02, 7.01 or 8.01, and of 275 Item 3.02
    filings 138 do. Without this, all 479 would have rendered amber, telling
    the reader the company said nothing about news it had put out a release on.
    """
    return (always_post_items(item)
            and not carries_press_release(str(item.get("form") or ""),
                                          item.get("items") or ""))


def carries_press_release(form, items):
    """Whether an 8-K's item numbers indicate a press release.

    Replaces fetching each filing's index page to look for an EX-99 exhibit.
    The items are already in the submissions payload, so this is free.
    6-K has no item numbers, so it is never filtered.
    """
    if not form.startswith("8-K"):
        return True
    if not items:
        # Fail open rather than drop it — the right default, since an 8-K with
        # no item codes is unclassifiable rather than uninteresting.
        #
        # UNTESTED PATH. Every 8-K across the fourteen companies' full
        # histories carries item codes — 1,986 of 1,986 at 2026-08-03, and
        # audit_8k_items.py reports the current count — so this branch has never
        # once executed. Same class as count_run() in the threshold list:
        # correct by construction, never exercised by real data. Left as is
        # deliberately; do not "simplify" it away because it never fires.
        return True
    listed = {i.strip() for i in items.split(",") if i.strip()}
    return bool(listed & PRESS_RELEASE_ITEMS)


def form_label(form):
    """Plain-English name for a form, longest matching prefix wins."""
    for prefix in sorted(FORM_LABELS, key=len, reverse=True):
        if form.startswith(prefix):
            label = FORM_LABELS[prefix]
            if not form.endswith("/A"):
                return label
            # An amended 13D/G is often filed because the holder has gone
            # below 5%: 10 of the 11 13G/As read on 2026-12-22 were.
            return f"{label.replace(' (>5%)', '')} (amended)"
    return ""


def filing_title(form, items, description):
    """A title worth reading in Discord.

    For 8-Ks the item codes say what actually happened; SEC's own document
    label is usually just the form name, which the footer already shows.
    """
    if form.startswith("8-K") and items:
        codes = [c.strip() for c in items.split(",") if c.strip()]
        named = [(c, ITEM_LABELS[c]) for c in codes if c in ITEM_LABELS]
        meaningful = [lbl for c, lbl in named if c not in GENERIC_ITEMS]
        chosen = meaningful or [lbl for _, lbl in named]
        if chosen:
            title = ", ".join(dict.fromkeys(chosen))
            return f"{title} (amended)" if form.endswith("/A") else title

    return form_label(form) or description or f"{form} filing"


def company_filings(cik):
    """Every recent filing for a company, in one request.

    None means EDGAR COULD NOT BE READ and [] means it answered and listed
    nothing. They were one value until 2026-12, so a rate limit printed "no
    filings returned", the same words as a company with none.
    """
    data = sec_get_json(SUBMISSIONS.format(cik=cik), "data.sec.gov")
    if not data:
        return None
    recent = (data.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    if not forms:
        return []

    accessions = recent.get("accessionNumber") or []
    dates = recent.get("filingDate") or []
    items = recent.get("items") or []
    descriptions = recent.get("primaryDocDescription") or []
    file_numbers = recent.get("fileNumber") or []
    # The time EDGAR took the filing, alongside the date it is credited to.
    # Both are carried because they answer different questions: see the
    # horizon note in collect_all() for why the two are not interchangeable.
    accepted = recent.get("acceptanceDateTime") or []
    primaries = recent.get("primaryDocument") or []

    out = []
    for i, form in enumerate(forms):
        try:
            acc = accessions[i]
            filed = dates[i]
        except IndexError:
            continue
        out.append({
            "form": form,
            "accession": acc,
            "filed": filed,
            "accepted": accepted[i] if i < len(accepted) else "",
            "items": items[i] if i < len(items) else "",
            "description": descriptions[i] if i < len(descriptions) else "",
            "file_number": file_numbers[i] if i < len(file_numbers) else "",
            "primary": primaries[i] if i < len(primaries) else "",
        })
    return out


def filing_url(cik, accession):
    return ARCHIVE.format(cik=int(cik), acc_nodash=accession.replace("-", ""),
                          acc=accession)


def filing_uid(accession):
    """Match the id format the old Atom feed produced, so switching data
    sources does not make every historical filing look new."""
    return f"urn:tag:sec.gov,2008:accession-number={accession}"


def filed_time(datestr, accepted=None):
    """When a filing became visible, as an epoch second.

    `acceptanceDateTime` is when EDGAR took the filing. `filingDate` is a DATE
    ONLY, so parsing it alone puts publication at 00:00 UTC and charges the
    item for every hour of the day it was actually filed in. Measured across
    the 122 in-window filings on this roster, that discards a MEAN OF 17.7
    HOURS and a median of 20.1, which is 10.5% of the MAX_AGE_DAYS window, and
    nothing gains less than six hours.

    The reason it is so large is the same fact the schedule is built around:
    48% of filings land between 20:00 and 23:00 UTC. A midnight reading throws
    away almost the whole filing day for half the roster. See
    docs/press-monitor.md.

    ACCEPTANCE CAN SIT MORE THAN 24 HOURS AFTER THAT MIDNIGHT, and that is
    correct rather than a parsing fault. SEC assigns the previous business
    day's `filingDate` to a filing accepted after its cutoff, so an item filed
    late on the 29th can carry `filingDate` 2026-07-29 and acceptance
    2026-07-30T01:42Z. Using acceptance simply dates it when it happened; the
    age is still measured backwards from now, so nothing goes negative and
    nothing reads as filed in the future.

    THE FALLBACK IS DEFENSIVE AND UNDEMONSTRATED. `acceptanceDateTime` was
    present on 10,201 of 10,201 filings across all 19 companies, at every form
    type and every age, so no case has ever exercised the midnight path. It is
    kept because a field observed everywhere is not a field the API guarantees,
    and the alternative to a fallback is an exception rather than a slightly
    worse timestamp. Do not read it as handling a known condition.
    """
    if accepted:
        try:
            # Ends in Z and is UTC. See the trap table in CLAUDE.md: this field
            # is NOT Eastern, and the two confirmations that once said it was
            # were both artefacts of reading the web index instead.
            stamp = accepted.replace("Z", "+00:00")
            dt = datetime.fromisoformat(stamp)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except (ValueError, TypeError):
            pass                      # fall through to the date
    try:
        return timegm(date.fromisoformat(datestr).timetuple())
    except (ValueError, TypeError):
        return 0


def is_subject(form, file_number):
    """Whether a filing is about the company whose index it was read from.

    EDGAR lists one filing under every party to it. It gives a file number to
    one side only, and WHICH side depends on the form. Read on 2026-12-22 from
    the recent index of all 22 companies: on 13D/G and 144 the company the
    filing is about has the number, on Forms 3 and 4 the filer has it. The two
    filings of tracked forms listed under two roster companies, both HUT about
    ABTC, show one of each:

        0000950170-25-114068  SCHEDULE 13D  ABTC has it, HUT does not
        0001104659-25-089589  3             HUT has it, ABTC does not

    Only a tie-break between two copies, and a title on 13D/G. A wrong answer
    here costs a label, never a post.
    """
    numbered = filing_subject.on_own_docket(file_number)
    if form.split("/")[0] in ("3", "4", "5"):
        return not numbered
    return numbered


def one_per_filing(items):
    """One copy of each uid, preferring the company the filing is about.

    A filing by one roster company about another arrives once from each index
    with the same accession number, and both copies pass is_unseen() because
    neither has been recorded yet.

    RUN IT AFTER THE FIRST-RUN SUPPRESSION, NOT BEFORE. If the company the
    filing is about was added today, its copy is suppressed and the other
    company's is not. Choosing first would keep the copy about to be
    suppressed and lose the filing from both. Both copies share one uid, so
    recording either records both.
    """
    kept = {}
    for item in items:
        prior = kept.get(item["uid"])
        if prior is None or (item.get("subject") and not prior.get("subject")):
            kept[item["uid"]] = item
    return list(kept.values())


# Companies in a row EDGAR did not serve before the sweep stops asking. One
# that hangs costs 44s, so all 22 would outlast the 780s a pass is allowed, and
# a killed pass saves no counters and tells nobody. Three cost about 130s.
EDGAR_STOP = 3


def collect_all(resolved):
    """One submissions request per company; returns (press, insider, read_ok).

    read_ok maps "TICKER EDGAR" to whether EDGAR answered for that company,
    in the shape report_feed_health() takes. After EDGAR_STOP companies in a
    row that it did not, the rest are not asked and count as unread.
    """
    press, insider, read_ok = [], [], {}
    down = 0
    horizon = date.today() - timedelta(days=RETAIN_DAYS)
    seen_forms = set()
    for ticker, (cik, name) in resolved.items():
        label = f"{ticker} EDGAR"
        if down >= EDGAR_STOP:
            read_ok[label] = False
            continue
        filings = company_filings(cik)
        read_ok[label] = filings is not None
        down = 0 if read_ok[label] else down + 1
        if filings is None:
            print(f"  {ticker}: READ FAILED, EDGAR did not serve this "
                  f"company (status above). Not the same as no filings.")
            continue
        if not filings:
            print(f"  {ticker}: no filings returned")
            continue

        kept = ins = skipped = 0
        for f in filings:
            seen_forms.add(f["form"])
            # DELIBERATELY THE DATE, not the acceptance time. This is a date
            # comparison against a date horizon and does not want a clock: it
            # decides which filings are worth collecting at all, and a filing
            # credited to a date inside the window belongs in the window
            # whatever hour it was taken. The AGE FLOOR is the thing that
            # needs the real time, and it gets it through filed_time().
            #
            # Making these two consistent is the obvious tidy-up and it would
            # be wrong. It would move a boundary that is correct where it is,
            # and shift RETAIN_DAYS by up to a day for no gain.
            try:
                if date.fromisoformat(f["filed"]) < horizon:
                    skipped += 1
                    continue
            except (ValueError, TypeError):
                skipped += 1      # unparseable date: cannot post it anyway
                continue
            form, acc = f["form"], f["accession"]
            base = {
                "uid": filing_uid(acc),
                "accession": acc,
                "link": filing_url(cik, acc),
                "published": filed_time(f["filed"], f.get("accepted")),
                "is_edgar": True,
                # Explicit rather than parsed back out of `source`, because
                # baseline_companies() keys on it and a display string is not
                # an identifier.
                "ticker": ticker,
                "read_from": label,
                # Needed by anything that reads the filing itself rather
                # than the index entry: Form 144 detail, proxy proposals.
                "cik": cik,
                "primary": f.get("primary", ""),
                "subject": is_subject(form, f.get("file_number")),
            }
            title = filing_title(form, f["items"], f["description"])
            # RIOT's own 13Ds about Bitfarms are listed under RIOT. Without
            # this the label reads as somebody taking a stake in RIOT.
            if (form.startswith(filing_subject.HOLDER_FORMS)
                    and not base["subject"]):
                title = f"{title}, in another company"

            if form in INSIDER_ALLOWED_FORMS:
                ins += 1
                insider.append({**base, "form": form,
                                "source": f"{name} ({ticker}) · Form {form}",
                                "title": title})
            elif form_matches(form, FORM_TYPES):
                kept += 1
                press.append({**base, "form": form,
                              "source": f"{name} ({ticker}) · SEC {form}",
                              "title": title,
                              "items": f["items"]})
        print(f"  {ticker}: {len(filings)} filing(s), {skipped} older than "
              f"{RETAIN_DAYS}d -> {kept} tracked, {ins} insider")

    if down >= EDGAR_STOP:
        print(f"  EDGAR did not serve {down} companies in a row; any after "
              f"them were not asked and count as unread this run.")

    drift = drift_candidates(seen_forms)
    if drift:
        print(f"\n  WARNING: {len(drift)} form type(s) resemble something in "
              f"FORM_TYPES but do not match it.")
        print("  A renamed form matches nothing and reports nothing — check "
              "whether these")
        print("  are the same filing under a new EDGAR spelling:")
        for form, prefix in drift:
            print(f"    seen {form!r}  vs tracked {prefix!r}")
    return press, insider, read_ok


def headers_for(url):
    """The header set this host wants. IR_HEADERS unless it is in HOST_HEADERS.

    Only the two feed-fetching paths consult this. `scrape_hut8()`,
    `scrape_galaxy()`, `read_abtc()` and `read_dgxx()` still pass IR_HEADERS
    directly — correct today because none of their hosts is in the table, and
    the thing to change if one ever joins it.
    """
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:      # malformed; requests refuses it in its own words
        host = ""
    return HOST_HEADERS.get(host, IR_HEADERS)


def join_link(page, href):
    """An href made absolute, or "" if it is malformed.

    urljoin raises ValueError on something like "https://[bad/x", and one such
    link on a page must not end the run.
    """
    try:
        return urljoin(page, href)
    except ValueError:
        return ""


def discover_feed(page_url):
    """Find a feed URL from a page's <link rel="alternate"> tags."""
    try:
        r = requests.get(page_url, headers=headers_for(page_url),
                         timeout=(10, 30))
        if r.status_code != 200:
            return None
        tags = re.findall(
            r"<link[^>]+application/(?:rss|atom)\+xml[^>]*>", r.text, re.I
        )
        for tag in tags:
            # Skip comment feeds — WordPress exposes those alongside the real one.
            if "comment" in tag.lower():
                continue
            href = re.search(r"""href=["']([^"']+)["']""", tag)
            if href:
                return join_link(page_url, href.group(1)) or None
    except requests.RequestException:
        pass
    return None


# Read timeout per attempt, in seconds. The retry is deliberately generous:
# A HOST THAT IS MERELY SLOW AND ONE THAT IS HANGING ARE INDISTINGUISHABLE AT
# A SINGLE TIMEOUT, and which one it is decides whether a dead feed needs a
# replacement source or just patience.
#
# IT WAS ADDED FOR BGDE AND THAT IS NOT WHAT WAS WRONG WITH BGDE. Its
# GlobeNewswire feed began timing out at 2026-08-10T16:06Z after reading 20
# items cleanly at 15:05; 90s failed exactly as 30s had, which ruled out
# slowness, and the actual cause was the WAF stalling our browser User-Agent.
# See HOST_HEADERS. Ruling slowness out in one run is a real result and is
# why this stays, but nothing here fixed that outage and a later reader
# should not infer that it did.
#
# What it is kept for is the next host that is genuinely slow rather than
# blocked, which this one turned out not to be. Cost is bounded and worth
# checking against the step's 780s budget: a feed failing both attempts takes
# 10+30 + 2 + 10+90 = 142s rather than 82s. One hanging feed is affordable;
# this is not a licence to add a third attempt.
READ_TIMEOUTS = (30, 90)


# Statuses that mean THE FEED IS FINE AND WILL NOT SERVE US. Separated from
# every other failure because the remedy is completely different: a refusal is
# not a missing URL, and treating it as one sends the reader looking for a
# replacement that does not exist. 2026-10-09 cost three weeks and an
# investigation to that exact confusion; see FeedRead.
REFUSED = (401, 403, 429, 451)

# NAMED, NOT POSITIONAL, for the reason build_snapshot.Row and
# earnings_calendar.Read both carry: on 2026-09-10 a field added to a plain
# tuple left one of two readers unpacking the old width and every live run
# raised ValueError, while four green dry runs missed it.
#
# `status` is the HTTP status when a response came back at all, or a short
# string naming the stage that failed ("fetch", "parse"). It exists because
# parse_feed ALREADY PRINTED "HTTP 403" and then returned the same empty list
# it returns for a dead URL, so the caller's conclusion contradicted the line
# above it: BGDE's feed was reported as "NO FEED — needs a scraper or manual
# URL" for 610 consecutive passes while the feed was live, correct, and
# serving the release that was missed. The truth was on screen and the label
# buried it.
FeedRead = namedtuple("FeedRead", "entries status")


def feed_verdict(read):
    """Why a feed produced no entries, in the words a reader needs.

    THREE OUTCOMES, THREE SENTENCES. They were one sentence until 2026-10-30,
    and that sentence named the wrong remedy for the case that was actually
    happening: "NO FEED — needs a scraper or manual URL" was printed for BGDE
    on 610 consecutive passes while its feed was live, correct, and carrying
    the release that went unposted. Acting on that line means hunting for a
    replacement URL, and there is none to find.

    OUTSIDE collect_all SO IT CAN BE TESTED AT ALL. The branch was inline, and
    inline is why the wrong wording survived 610 passes. `cap_halts` in
    pushpin.py was extracted for the same reason after the same kind of bug.
    """
    if read.status in REFUSED:
        return (f"REFUSED — HTTP {read.status}. The feed is reachable and this "
                f"client is not welcome. NOT a missing URL and NOT a scraper "
                f"job: re-pinning it changes nothing. "
                f"See docs/press-monitor.md.")
    if read.status == 200:
        return ("EMPTY — answered HTTP 200 and parsed to no entries. The URL "
                "resolves; it is serving nothing.")
    return f"NO FEED ({read.status}) — needs a scraper or manual URL"


def parse_feed(url):
    """FeedRead(entries, status). Never blocks indefinitely. Retries once, with
    a longer read timeout on the retry.

    RETURNS WHY, NOT JUST WHETHER. An empty list is the same value for a URL
    that is not a feed, a feed that answered 200 with nothing in it, and a
    feed that refused this client outright. Those need three different
    responses from a human and used to get one sentence.
    """
    r = None
    for attempt, read_timeout in enumerate(READ_TIMEOUTS):
        started = time.time()
        try:
            r = requests.get(url, headers=headers_for(url),
                             timeout=(10, read_timeout))
            if attempt:
                print(f"    recovered on the {read_timeout}s retry, "
                      f"{time.time() - started:.0f}s to first byte")
            break
        except requests.RequestException as e:
            waited = time.time() - started
            if attempt + 1 < len(READ_TIMEOUTS):
                print(f"    {type(e).__name__} after {waited:.0f}s at a "
                      f"{read_timeout}s read timeout, retrying once")
                time.sleep(2)
            else:
                print(f"    fetch failed: {type(e).__name__} after "
                      f"{waited:.0f}s at a {read_timeout}s read timeout")
                return FeedRead([], "fetch")
    if r is None or r.status_code != 200:
        print(f"    HTTP {r.status_code if r is not None else '?'}")
        return FeedRead([], r.status_code if r is not None else "fetch")
    try:
        return FeedRead(feedparser.parse(r.content).entries or [], 200)
    except Exception as e:
        print(f"    parse failed: {type(e).__name__}")
        return FeedRead([], "parse")


def scrape_hut8():
    """HUT's press releases, scraped. Returns items shaped like collect_ir()'s.

    HOW IT FAILS IS THE POINT. A feed that breaks usually errors; a scraper whose
    selectors stop matching returns nothing and looks exactly like a quiet week.
    HUT publishes two to four releases a month, so that could sit for a long time.

    What makes the two states separable here: this page lists roughly nine
    HISTORICAL releases and never empties. A genuinely quiet month still returns
    nine. So zero items from an HTTP 200 cannot mean "no news" — it can only mean
    the markup moved, and it is logged as a parse failure rather than as a count.

    Never raises. One scraper must not take down thirteen feeds and the EDGAR
    sweep with it.
    """
    try:
        r = requests.get(HUT_PAGE, headers=IR_HEADERS, timeout=(10, 30))
    except requests.RequestException as e:
        print(f"  HUT: fetch failed: {type(e).__name__}")
        return []
    if r.status_code != 200:
        print(f"  HUT: HTTP {r.status_code}")
        return []

    # The page carries two overlapping lists — "Featured Press Releases" and
    # "All Press Releases" — and the same release appears in both. Anchors are
    # collected across the whole document and deduplicated by URL below.
    #
    # Both blocks label their parts with class="date" and class="title", but the
    # featured block wraps them in <p> and the all block in <div>, so the tag is
    # deliberately not matched. Extracting by structure beats splitting the
    # concatenated link text, which also carries a "press release" category
    # label in one block and not the other.
    items, seen = [], set()
    for m in re.finditer(
            r'<a[^>]+href="([^"]*/news-insights/press-releases/[^"]+)"[^>]*>',
            r.text):
        end = r.text.find("</a>", m.start())
        if end < 0:
            continue
        inner = r.text[m.end():end]

        def part(name):
            g = re.search(rf'class="{name}"[^>]*>(.*?)</', inner, re.S)
            if not g:
                return None
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", g.group(1))).strip()

        title, when = part("title"), part("date")
        if not title:
            continue
        # Hrefs are relative — "/news-insights/..." — despite looking absolute
        # in a browser. Joining is what makes the URL usable as a uid.
        link = join_link(HUT_PAGE, m.group(1))
        if not link or link in seen:
            continue
        seen.add(link)

        published = 0
        if when:
            try:
                published = timegm(time.strptime(when, "%b %d, %Y"))
            except ValueError:
                pass
        items.append({
            "uid": link,
            "ticker": "HUT",
            "source": "HUT · IR newsroom",
            "title": html.unescape(title),
            "link": link,
            "published": published,
            "is_edgar": False,
        })

    if not items:
        print("  HUT: PARSE FAILURE — HTTP 200 but 0 items. This page lists ~9 "
              "historical releases and never empties, so this is the markup "
              "moving, not a quiet week.")
        return []

    # Document order is not date order: the featured block mixes recent items
    # with older ones. Sort rather than trusting position.
    items.sort(key=lambda i: i["published"], reverse=True)
    print(f"  HUT: {len(items)} items (scraped)")
    check_staleness("HUT", [i["published"] for i in items])
    return items


def scrape_galaxy():
    """GLXY's newsroom posts, scraped. Items shaped like collect_ir()'s.

    Same case as HUT and the same failure treatment: HTTP 200 with zero items
    is a parse failure, not a quiet week. This page carries roughly six
    historical announcements and never empties, so zero can only mean the
    markup moved.

    THE MARKUP, read off the delivered HTML rather than guessed. Each card is

        <li class="post-list2__item grid__item newsroom-announcements newsroom">
          <a class="card2__link" href="/newsroom/<slug>">
            <figure><picture> ~1,500 chars of srcset </picture></figure>
            <p class="card2__eyebrow">August 07, 2026</p>
            <h3 class="card2__title">Galaxy and Sharplink Launch ...</h3></a>

    That image block is why this walks forward from the anchor rather than
    pairing a date to a nearby title: both regex directions fail at any window
    small enough to be safe, and any window large enough to span the picture
    reaches into the next card.

    DOCUMENT ORDER IS NOT DATE ORDER ON THIS PAGE, and that is observed rather
    than defended against in the abstract. In the 2026-08-08 fetch a
    January 15, 2026 card sat at byte 93,171 and an August 07, 2026 card at
    99,430 — the older one FIRST. rows[0] happened to be a newest item that
    day by luck. The sort is what makes it true on purpose.

    THE <li> CLASS IS THE FILTER, and an earlier version of this comment said
    the opposite. It claimed nothing in the markup separated Galaxy's own
    releases from third-party write-ups, which is FALSE and was load-bearing
    for the filter below. The class list does it cleanly, measured over the
    276-card archive on 2026-08-08:

        newsroom-announcements   200 cards, 200 dated,   0 off-domain
        newsroom-media            19 cards,  19 dated,  19 off-domain
        newsroom-our-stories      38 cards,  38 dated,   0 off-domain
        newsroom-video            18 cards,  18 dated,   0 off-domain
        research                   1 card

    The mistake was reading `data-newsroom-media-type` and never looking at the
    class two attributes to its left.

    WHAT THE CLASS ACTUALLY MEANS IS NOT WHAT IT LOOKS LIKE, and this is the
    part to keep. `newsroom-announcements` is a reliable ON-DOMAIN CORPORATE
    POST filter and NOT a reliable "company announcement" filter. Galaxy files
    its own IR releases under `newsroom-media`, because they are hosted on
    investor.galaxy.com — so the ERCOT 830 MW Helios approval, a genuine
    company announcement and one of the most relevant items on the roster,
    sits in the media bucket beside third-party write-ups.

    **So a media card is kept when its link is on investor.galaxy.com**, and
    skipped on every other host. Until 2026-12 all of them were skipped, on
    the reasoning that the IR host's own feed carries those releases. That
    feed has refused this client since 2026-10-09, and nothing here said the
    exclusion had stopped being harmless. The kept cards carry `ir_card`, and
    collect_ir() uses them only on a run where the feed did not answer.

    Selecting on the class rather than on a `/newsroom/<slug>` path match is
    deliberate — the class survives a change to the slug scheme. **The two are
    NOT equivalent, and the difference was a scope change rather than a
    refactor.** The path match also caught `newsroom-our-stories`, which lives
    under the same path, and swapping to the class took the run from 7 items
    to 4.

    **`newsroom-our-stories` IS EXCLUDED ON PURPOSE.** It is editorial — CEO
    letters, "Written in Code: This code is building rails for the world's
    banks" — and this is a press-release channel, so company announcements
    only. Approved 2026-08-09.

    That is written down because the class filter now does it silently, and
    the narrowing looks exactly like a side effect of the selector. It is not.
    **GLXY is the only company on this roster whose newsroom separates
    announcements from editorial in markup**, so the decision exists here and
    nowhere else, and there is no precedent elsewhere in the repo to point at
    or to argue from.

    Never raises. One scraper must not take down fifteen feeds and the EDGAR
    sweep with it.
    """
    try:
        r = requests.get(GLXY_PAGE, headers=IR_HEADERS, timeout=(10, 30))
    except requests.RequestException as e:
        print(f"  GLXY: fetch failed: {type(e).__name__}")
        return []
    if r.status_code != 200:
        print(f"  GLXY: HTTP {r.status_code}")
        return []

    items, cards, seen, skipped = [], [], set(), Counter()
    for cls, body in re.findall(
            r'(?is)<li[^>]*class="([^"]*post-list2__item[^"]*)"[^>]*>'
            r'(.*?)</li>', r.text):

        def part(name):
            g = re.search(rf'class="card2__{name}"[^>]*>(.*?)</', body, re.S)
            if not g:
                return None
            return re.sub(r"\s+", " ",
                          re.sub(r"<[^>]+>", " ", g.group(1))).strip()

        title = part("title")
        if not title:
            continue
        href = re.search(r'href="([^"]+)"', body)
        link = join_link(GLXY_PAGE, href.group(1)) if href else ""
        ir_card = ("newsroom-media" in cls
                   and urlparse(link).hostname == GLXY_IR_HOST)
        if "newsroom-announcements" not in cls and not ir_card:
            kind = next((k for k in ("newsroom-media", "newsroom-our-stories",
                                     "newsroom-video", "research")
                         if k in cls), "other")
            skipped[kind] += 1
            continue

        if not link:
            skipped["no usable link"] += 1
            continue
        uid = link_key(link) if ir_card else link
        if uid in seen:
            continue
        seen.add(uid)

        # The eyebrow carries an optional category span before the date, so the
        # date is extracted from the text rather than being the whole of it.
        published = 0
        d = re.search(r"(?:January|February|March|April|May|June|July|August|"
                      r"September|October|November|December)\s+\d{1,2},\s+"
                      r"\d{4}", part("eyebrow") or "")
        if d:
            try:
                published = timegm(time.strptime(d.group(0), "%B %d, %Y"))
            except ValueError:
                pass
        (cards if ir_card else items).append({
            "uid": uid,
            "ticker": "GLXY",
            "source": "GLXY \u00b7 IR newsroom",
            "title": html.unescape(title),
            "link": link,
            "published": published,
            "is_edgar": False,
            "ir_card": ir_card,
        })

    if not items:
        print(f"  GLXY: PARSE FAILURE \u2014 HTTP 200 but 0 announcements from "
              f"{sum(skipped.values())} other cards. This page lists ~6 "
              f"historical announcements and never empties, so this is the "
              f"markup moving, not a quiet week.")
        return cards

    # A release can have both an announcement and a card. The announcement
    # wins, as it does over the feed.
    if cards:
        cards = suppress_cross_host(cards, items, "GLXY IR cards")
    items += cards

    # Observed, not defensive: see the docstring. An older card really does
    # come first in this page's markup.
    items.sort(key=lambda i: i["published"], reverse=True)
    print(f"  GLXY: {len(items)} items (scraped), {len(cards)} of them on "
          f"{GLXY_IR_HOST}; skipped "
          + ", ".join(f"{v} {k}" for k, v in sorted(skipped.items())))
    check_staleness("GLXY", [i["published"] for i in items])
    return items


def read_abtc():
    """ABTC's releases, read from its Sanity dataset. collect_ir()'s shape.

    THE DATE FIELD IS `date`, NOT `_createdAt`, AND THAT IS NOT A STYLE CHOICE.
    Sanity stamps `_createdAt` and `_updatedAt` mechanically; `date` is the
    editorial publication date the site displays. One document observed on
    2026-08-08 settles it:

        _createdAt  2026-06-03T23:36:38Z
        _updatedAt  2026-06-26T19:22:03Z
        date        2026-04-22T11:37:00.000Z

    Created in June, edited in June, published in April. **Using `_createdAt`
    would have been six weeks wrong on that release**, and it is the field that
    looks more canonical, so this is exactly the substitution a later reader
    makes while tidying. It is recorded here so that reader has the case rather
    than the preference.

    COMPLETENESS IS ESTABLISHED BY THREE INDEPENDENT COUNTS AGREEING, which is
    worth more than any single check because a paginated endpoint returning a
    page looks identical to a complete one returning everything:

        22 pressRelease  +  6 investorPresentation   = 28   (Sanity)
        28 /news-and-insights/ slugs                        (delivered HTML)
        28 release pages with lastmod                       (sitemap.xml)

    So the dataset is the whole set, not a page of it, and no pagination
    parameter is needed or used.

    THE COUNT FLOOR IS THE FAILURE TREATMENT. Twenty-two documents that never
    empty means a zero-length result can only be a renamed type, a moved
    dataset or a project made private — never a quiet month. That matters
    because ABTC publishes irregularly and a silent zero would otherwise sit
    indefinitely looking like no news. Same reasoning as scrape_hut8(), and
    stronger: this is a count from a JSON contract rather than an assumption
    about page furniture.

    VENDOR HOST, SAME CAVEAT AS DGXX. `6zk22fw5.apicdn.sanity.io` is a hosted
    CMS endpoint, undocumented and belonging to a third party. It is a JSON
    contract, so more stable than a scrape — but ABTC could make the project
    private, rename the type or move the dataset without any idea they had
    broken anything downstream. The three states below get three distinct log
    lines for that reason.

    Never raises. One vendor hostname must not take down fifteen feeds, two
    scrapers and the EDGAR sweep.
    """
    query = ('*[_type == "pressRelease"] | order(date desc) [0...25]'
             '{_id, title, "slug": slug.current, date, _createdAt}')
    headers = dict(IR_HEADERS, Accept="application/json")
    try:
        r = requests.get(ABTC_API, params={"query": query}, headers=headers,
                         timeout=(10, 30))
    except requests.RequestException as e:
        # State 1: did not resolve. What a project deletion or a DNS change
        # looks like from here.
        print(f"  ABTC: FETCH FAILED ({type(e).__name__}) — the Sanity host "
              f"did not respond. If this persists the project has moved or "
              f"been made private; it is not a contract on abtc.com.")
        return []
    if r.status_code != 200:
        # State 2: answered and refused. A project switched to private returns
        # 401/403 here rather than an empty result, so it is separable.
        print(f"  ABTC: HTTP {r.status_code} from the Sanity API — "
              f"{'the dataset is no longer public' if r.status_code in (401, 403) else 'unexpected status'}")
        return []
    try:
        rows = (r.json() or {}).get("result") or []
    except ValueError:
        print("  ABTC: non-JSON response from the Sanity API")
        return []

    if len(rows) < ABTC_FLOOR:
        # State 3: answered with too little. The type held 22 documents when
        # this was written and the archive only grows, so a handful means the
        # type was renamed or the dataset moved — NOT a quiet month.
        print(f"  ABTC: FLOOR BREACHED — {len(rows)} document(s), expected at "
              f"least {ABTC_FLOOR}. This type held 22 and an archive does not "
              f"shrink, so the schema moved rather than the company going "
              f"quiet.")
        return []

    items, no_slug = [], 0
    for row in rows:
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        slug = str(row.get("slug") or "").strip()
        if slug:
            link = ABTC_RELEASE.format(slug=slug)
        else:
            # Not constructed-and-hoped: the 28 slugs in the delivered HTML are
            # exactly these paths, which is what makes the URL verified rather
            # than derived. With no slug there is nothing per-release to point
            # at, and the list page is the honest fallback.
            no_slug += 1
            link = ABTC_PAGE

        published = 0
        when = str(row.get("date") or "")[:10]
        if when:
            try:
                published = timegm(time.strptime(when, "%Y-%m-%d"))
            except ValueError:
                pass
        items.append({
            # The document id, not the link: a slug can be edited after
            # publication and the id cannot, so a retitled release does not
            # repost.
            "uid": f"abtc:{row.get('_id')}",
            "ticker": "ABTC",
            "source": "ABTC \u00b7 IR newsroom",
            "title": html.unescape(title),
            "link": link,
            "published": published,
            "is_edgar": False,
        })

    # The floor again, on what survived. Rows that arrive without a usable
    # title are skipped above, so a renamed field gives 22 rows and no items.
    if len(items) < ABTC_FLOOR:
        print(f"  ABTC: PARSE FAILURE: {len(rows)} document(s) arrived and "
              f"only {len(items)} had a title, expected at least "
              f"{ABTC_FLOOR}. A field was renamed or emptied; this is not a "
              f"quiet month.")
        return []

    if no_slug:
        print(f"  ABTC: {no_slug} item(s) had no slug and link to the list "
              f"page")
    print(f"  ABTC: {len(items)} items (Sanity CMS)")
    check_staleness("ABTC", [i["published"] for i in items])
    return items


def check_staleness(label, published, override_days=None):
    """Warn when a source parses cleanly but has stopped producing anything new.

    One check for all fourteen sources — feeds, the scraper and the CMS reader
    alike. The strictest treatment had been built for the newest source and the
    twelve oldest had none, which was backwards.

    `override_days` raises the horizon where better evidence exists than the
    fetched window. Only DGXX passes one; see DGXX_STALE_DAYS.

    Logs and returns. Never raises, never suppresses items: a stale source may
    simply be quiet, its items still deduplicate normally, and one source going
    dark must not affect the other thirteen or the EDGAR sweep.
    """
    times = sorted((t for t in published if t), reverse=True)
    if not times:
        return
    age = (time.time() - times[0]) / 86400

    # Collapse to distinct UTC days before measuring. Three releases in one
    # morning are one publication event, and their zero-day gaps drag the
    # median down until a normal quiet spell looks like a failure. Measured:
    # HUT's median reads 5.5d uncollapsed and 18d collapsed, MARA's 4.4d and
    # 8d — so this is load-bearing, not tidiness.
    days = sorted({int(t // 86400) for t in times}, reverse=True)

    if len(days) < STALE_MIN_DAYS:
        print(f"    {label}: insufficient history to judge staleness — "
              f"{len(days)} publication day(s), newest {age:.0f}d old")
        return

    gaps = sorted(days[i] - days[i + 1] for i in range(len(days) - 1))
    mid = len(gaps) // 2
    median = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2

    computed = STALE_MULTIPLE * median
    horizon = max(computed, STALE_FLOOR_DAYS, override_days or 0)

    # Name whichever term actually set the horizon, so the log explains itself.
    if override_days and horizon == override_days:
        basis = f"measured {override_days}d horizon for this source"
    elif horizon == computed:
        basis = f"{median:.0f}d median gap x{STALE_MULTIPLE}"
    else:
        basis = f"{STALE_FLOOR_DAYS}d floor, above its {median:.0f}d median gap"

    if age > horizon:
        print(f"    {label}: STALE — parses cleanly, but the newest item is "
              f"{age:.0f}d old against a {horizon:.0f}d horizon ({basis}). "
              f"A source that has stopped updating looks exactly like a quiet "
              f"one in every other log line — check whether it moved.")


def read_dgxx():
    """DGXX's releases, read from its CMS. Same item shape as collect_ir()'s.

    TWO QUERY PARAMETERS ARE LOAD-BEARING, and neither announces itself:

      sort=date:desc  The default order is NOT by date. An unsorted page 1
                      returns a 2025 item first, so taking rows[0] as "newest"
                      would be wrong and would look right. Same trap as
                      document order on the Hut 8 page.
      populate=*      `pdf_file` is absent from the default field set. Without
                      it every item parses fine and has nothing to link to.

    Linking is to the PDF because it is the only per-release URL that EXISTS in
    the payload. There is no slug field (Strapi returns 400 Invalid key slug),
    and reconstructing the web URL as slugify(title)+"-"+documentId resolves
    only 6 of 8 — while digipowerx.com soft-404s, returning HTTP 200 with the
    wrong content, so a wrong link would be indistinguishable from a right one.
    A value that is present beats a rule that mostly works.

    THREE DISTINCT FAILURES, three distinct log lines. DGXX's median gap between
    releases is 8 days, so a silent failure would sit a long time before anyone
    wondered. The hostname is a Strapi Cloud default rather than a contract on
    the company's own domain, and a redeploy would move it without warning.

    Never raises. Twelve feeds, a scraper and the EDGAR sweep must not go down
    with one vendor hostname.
    """
    headers = dict(IR_HEADERS, Accept="application/json")
    params = {"sort": "date:desc", "populate": "*",
              "pagination[pageSize]": "25"}
    try:
        r = requests.get(DGXX_API, params=params, headers=headers,
                         timeout=(10, 30))
    except requests.RequestException as e:
        # State 1: did not resolve. This is what a Strapi Cloud redeploy looks
        # like — the hostname simply stops existing.
        print(f"  DGXX: FETCH FAILED ({type(e).__name__}) — the CMS host did "
              f"not respond. If this persists, the vendor hostname has moved; "
              f"it is not a contract on digipowerx.com.")
        return []
    if r.status_code != 200:
        print(f"  DGXX: HTTP {r.status_code} from the CMS API")
        return []
    try:
        rows = (r.json() or {}).get("data") or []
    except ValueError:
        print("  DGXX: non-JSON response from the CMS API")
        return []

    if not rows:
        # State 2: answered, but with nothing. Not a quiet month — this endpoint
        # serves the whole history, 197 items reaching back to 2020.
        print("  DGXX: EMPTY RESPONSE — HTTP 200 with 0 items. This endpoint "
              "serves the full history, so zero means the schema or the "
              "collection moved, not that nothing was published.")
        return []

    items, no_pdf = [], 0
    for row in rows:
        # Strapi v4 nests under "attributes"; v5 is flat. Handle both.
        a = row.get("attributes") if isinstance(row.get("attributes"), dict) else row
        title = str(a.get("title") or "").strip()
        if not title:
            continue
        doc = str(row.get("documentId") or a.get("documentId") or "")

        pdf = a.get("pdf_file") or row.get("pdf_file")
        link = pdf.get("url") if isinstance(pdf, dict) else None
        if not link:
            no_pdf += 1
            link = DGXX_PAGE          # nothing per-release to point at

        published = 0
        when = str(a.get("date") or "")[:10]
        if when:
            try:
                published = timegm(time.strptime(when, "%Y-%m-%d"))
            except ValueError:
                pass

        items.append({
            "uid": f"dgxx:{doc}" if doc else link,
            # The label says PDF because the link is one. Every other item in
            # the channel opens a web page; a reader should know before
            # clicking, not after.
            "ticker": "DGXX",
            "source": "DGXX · IR newsroom (PDF)",
            "title": html.unescape(title),
            "link": link,
            "published": published,
            "is_edgar": False,
        })

    if not items:
        # The same check on what survived: rows arrived and none had a title.
        print(f"  DGXX: PARSE FAILURE: {len(rows)} row(s) arrived and none "
              f"had a title. A field was renamed or emptied; this is not a "
              f"quiet month.")
        return []

    if no_pdf:
        # Not fatal, but it is how "populate=* stopped working" would surface.
        print(f"  DGXX: {no_pdf} of {len(items)} item(s) carried no pdf_file "
              f"and fall back to the newsroom index. If this is all of them, "
              f"check that populate=* is still honoured.")

    items.sort(key=lambda i: i["published"], reverse=True)
    print(f"  DGXX: {len(items)} items (CMS API)")
    # State 3 — the failure that caught both the dead GlobeNewswire feed and the
    # abandoned sitemap — is now the shared check, with DGXX's measured horizon
    # as a floor because it rests on more history than this window shows.
    check_staleness("DGXX", [i["published"] for i in items],
                    override_days=DGXX_STALE_DAYS)
    return items


# GLXY is read twice — investor.galaxy.com's feed and www.galaxy.com's
# newsroom — so the same release can arrive under two URLs. Seven days, and
# the window is doing more work than it looks like it is; see
# suppress_cross_host().
CROSS_HOST_DAYS = 7
_TITLE_STOP = re.compile(r"\b(?:a|an|the|and|of|to|for|in|on|with|its|at)\b")


def norm_title(t):
    """Lowercase, punctuation and stopwords out. For EXACT comparison only."""
    t = re.sub(r"&[a-z]+;|&#\d+;", " ", (t or "").lower())
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", _TITLE_STOP.sub(" ", t)).strip()


def link_key(link):
    """A link reduced to host and path, so two copies of it compare equal.

    "" for one that is missing or malformed, which matches nothing."""
    try:
        p = urlparse(link or "")
    except ValueError:
        return ""
    if not p.hostname:
        return ""
    return f"https://{p.hostname}{p.path.rstrip('/')}"


def mark_twins(items):
    """Give each GLXY item the other ids its release goes by, as `twins`.

    ONE GALAXY RELEASE CAN ARRIVE THREE WAYS under three ids: an announcement
    and a card on the newsroom page, and a number in the feed. Each comes and
    goes, so whichever is read second would post again. main() records the
    twins beside the uid, and is_unseen() looks them up, so the order does not
    matter.

    Two kinds. The link, which is a card's uid. And the exact title with its
    date, recorded for that day and the next, so two copies dated the same day
    or one day apart share one: the feed carries a UTC time and the page a
    bare date.

    WHAT STILL POSTS TWICE: copies that share no link and were retitled, are
    dated further apart than a day, or have no readable date.
    """
    for item in items:
        twins = [link_key(item["link"])]
        title = norm_title(item["title"])
        if title and item["published"]:
            for when in (item["published"], item["published"] + 86400):
                day = datetime.fromtimestamp(when, timezone.utc).date()
                twins.append(f"{day} {title}")
        item["twins"] = [t for t in twins if t]


def suppress_cross_host(feed_items, newsroom_items, label):
    """Drop feed items the newsroom already yielded in THIS run.

    WHAT MAKES THIS SAFE IS THE SCOPE, NOT THE MATCHING. Same run, same
    company, two known sources, exact normalised title, and within
    CROSS_HOST_DAYS. Every one of those narrows the population being compared
    until an accidental match cannot happen — and the bias throughout is to
    post twice rather than to suppress.

    THE REASON NOTHING FUZZY IS USED HERE, measured over 23,771 pairs of
    Galaxy releases on 2026-08-08:

        0.984   "Galaxy Digital Announces First Quarter 2022 Financial Results"
                "Galaxy Digital Announces First Quarter 2021 Financial Results"
        0.951   Third Quarter 2021 against First Quarter 2021

    Two genuinely DIFFERENT releases at 98.4% similarity, and the
    near-collisions cluster in quarterly results — the highest-value items the
    channel carries. **A similarity threshold anywhere below 1.000 suppresses
    Q1 2027 as a duplicate of Q1 2026, silently, once a quarter.** The probe
    that measured this reported "worst true match 1.000 vs closest false pair
    0.984 -> a threshold exists", which was a 0.016 margin in one sample
    presented as a finding. It is not a threshold and nothing here uses one.

    THE DATE WINDOW IS WHAT KILLS THAT HAZARD, and it does so BY CONSTRUCTION
    rather than by tuning: Q1 2021 and Q1 2022 are a year apart, so they can
    never both be inside seven days of each other whatever their titles say.

    ONE THING WAS NOT MEASURED AND SHOULD BE SAID PLAINLY. The false-positive
    rate of EXACT title matching is unknown. The probe excluded pairs with
    identical normalised titles as archive duplicates — an assumption, not a
    check — so a pair of genuinely distinct releases sharing a title would not
    have shown up. **The seven-day window is what makes that moot in
    practice**, because two distinct releases would have to share a title
    within a week. Widening the window reintroduces the hole, and that is the
    reason not to.

    HOW BIG THE OVERLAP ACTUALLY IS: 2 of 10 feed items on the live run of
    2026-08-09, against 4 newsroom items. Six of ten was measured against the
    276-card archive at /all-news/announcements, which is NOT what the scraper
    reads — a number true about an adjacent population, and the third time
    this repo has been caught by one.

    DEGRADES TO POSTING TWICE, NEVER TO SUPPRESSING. If the newsroom produced
    nothing this run — fetch failure, parse failure, markup moved — matching
    against it would be matching against an empty set, so it is SKIPPED
    entirely and every feed item posts. A partial scrape is left to run: it
    can only fail to match, which posts a duplicate, and a duplicate is
    visible where a suppression is not.
    """
    if not newsroom_items:
        print(f"  {label}: cross-host dedupe SKIPPED — the newsroom produced "
              f"0 items, so all {len(feed_items)} feed items post. This is "
              f"not {len(feed_items)} unique releases; it is the newsroom "
              f"being unavailable, and duplicates are expected.")
        return feed_items

    index = {}
    for it in newsroom_items:
        index.setdefault(norm_title(it["title"]), []).append(it["published"])

    kept, dropped = [], []
    for it in feed_items:
        when = it["published"]
        twins = index.get(norm_title(it["title"]), [])
        # A missing timestamp on either side cannot satisfy the window, so it
        # falls through to posting. That is the intended direction.
        near = [p for p in twins if when and p
                and abs(p - when) <= CROSS_HOST_DAYS * 86400]
        (dropped if near else kept).append(it)

    print(f"  {label}: cross-host dedupe kept {len(kept)}, suppressed "
          f"{len(dropped)} already carried by the newsroom "
          f"(of {len(newsroom_items)} newsroom items)")
    for it in dropped:
        print(f"    suppressed: {it['title'][:64]}")
    return kept


def baseline_forms(state, items, insider_items, today=None):
    """Suppress everything of a form type tracked for the first time.

    THE SECOND AXIS. Adding to `FORM_TYPES` or `INSIDER_ALLOWED_FORMS` makes
    every filing of that type unseen at once, exactly as adding a ticker makes
    every filing of that company unseen. When `144` joined the insider forms
    on 2026-08-13 that was covered only by MAX_AGE_DAYS happening to be seven
    — protection that is incidental rather than designed, and `holder_events`,
    which has no age floor at all, is the component that proved what that is
    worth.

    TWO NAMESPACES, because the two sets feed different channels with
    different caps and a form can legitimately be tracked for one and not the
    other. They are also matched differently: `FORM_TYPES` by prefix through
    `form_matches`, `INSIDER_ALLOWED_FORMS` exactly. Both matchers stay here
    rather than moving to `first_run`, which is the same division the company
    axis uses.

    A FORM ALREADY COVERED BY AN ESTABLISHED ENTRY IS NOT NEW — see
    `first_run.newly_tracked`. Adding `S-3/A` beside `S-3` adds no filings,
    and suppressing them would silence a form the channel has carried for
    months.

    Returns (suppressed_press_uids, suppressed_insider_uids). Mutates `state`.
    """
    out = []
    for items_in, keys, namespace, matcher in (
            (items, list(FORM_TYPES), "forms",
             lambda v, k: form_matches(v, [k])),
            (insider_items, sorted(INSIDER_ALLOWED_FORMS), "insider_forms",
             operator.eq)):
        backfill = first_run.backfilled(state, namespace)
        new = set(first_run.baseline(state, keys, namespace=namespace,
                                     today=today))
        if backfill:
            print(first_run.backfill_note("press_monitor", len(keys),
                                          "form types"))
            out.append(set())
            continue
        if not new:
            out.append(set())
            continue
        # From the RECORD, not from `keys`: an edit that REPLACES a key
        # drops it out of `keys` and the replacement then looks newly
        # tracked for filings the old key already covered.
        old = set(state[namespace]) - new
        per, blocked = Counter(), set()
        for i in items_in:
            hit = first_run.newly_tracked(str(i.get("form") or ""), new, old,
                                          matcher)
            if hit:
                per[hit] += 1
                blocked.add(i["uid"])
        print(first_run.summary(f"press_monitor {namespace}", sorted(new), per,
                                "form type"))
        out.append(blocked)
    return out[0], out[1]


def baseline_companies(state, roster, items, today=None):
    """Suppress everything from a company appearing for the first time.

    ADDING A TICKER MUST PRODUCE NO BACKDATED POSTS AT ALL. Filings and press
    releases arrive as they happen and never retroactively. MAX_AGE_DAYS
    almost did that and not quite: an item published six days before a roster
    addition is unseen and inside the window, so it posted. On 2026-08-05 that
    produced a handful of backdated posts alongside the twenty items the age
    floor correctly swallowed.

    THE DECISION NOW LIVES IN `first_run`, and only the FILTER is here. This
    rule was written for this component when it was the only one that needed
    it; on 2026-08-14 `holder_events` posted 86 messages from the same shape
    and five components turned out to share it. What suppression means still
    differs everywhere — accessions, letters, armed flags, a share count — so
    that stayed put and only "which keys has this component never recorded"
    moved out.

    THE RECORD IS KEYED BY CIK, and it used to be keyed by ticker. A rename
    made an established company read as brand new, which is not a rounding
    error here: the items are marked seen by the caller BEFORE this runs, so
    a suppressed item can never come back. `roster` is `watchlist.ciks()`.

    It still lives in state.json, beside `initialized`, because it is the same
    kind of fact and that file is already committed by the workflow, already
    has a merge driver and is already never hand-edited.

    NOT "the company has no ids in `seen`", and the reason is measurable.
    `seen` is capped at max(1000, items_this_run * 3) and is SATURATED at
    exactly 1000 today, so ids are actively being evicted; and an EDGAR uid is
    a bare accession number carrying no company, so the question cannot be
    asked of the file at all. A company whose ids had aged out would look brand new and
    have its real backlog suppressed without a word — the exact failure this
    exists to prevent, arriving through the mechanism meant to prevent it.

    IF state.json IS LOST ENTIRELY the namespace is absent, so nothing is new
    and `initialized` is false too, meaning the whole-file first-run path
    fires first and posts nothing. Degrades as before rather than into
    something new.

    Returns (new_companies, suppressed_items). Mutates `state`.
    """
    # The pre-migration record, keyed by ticker and superseded by `companies`.
    # Dropped in code rather than by hand because a state file is an output.
    state.pop("baselined", None)

    # Asked BEFORE the call, which is the whole of the ordering hazard: it
    # answers about the NEXT baseline, so afterwards it is always False and
    # the note never prints.
    backfill = first_run.backfilled(state)
    new = first_run.baseline_by_cik(state, roster, today=today)
    if backfill:
        print(first_run.backfill_note("press_monitor", len(roster)))
        return [], []
    if not new:
        return [], []

    suppressed = [i for i in items if i.get("ticker") in set(new)]
    per = Counter(i.get("ticker") for i in suppressed)
    print(first_run.summary("press_monitor", new, per))
    return new, suppressed


# Consecutive failed reads before a feed is called an outage rather than a
# blip. DERIVED, over 57 successful press-monitor runs from 2026-08-04T18:25Z
# to 2026-08-11T14:24Z, roughly a thousand feed-reads across 19 sources:
#
#   every TRANSIENT episode was exactly 1 run — four of them, SLNH once and
#   BGDE three times
#   every REAL episode was 4 runs or 24 — both BGDE, the 24 still open
#
# Nothing in the window landed between. Thresholds of 2, 3 and 4 therefore
# fire on exactly the same two episodes, so the value is insensitive across
# that range and 2 is taken for the earliest detection at no cost in false
# alarms. WHAT IT FIRES AT: 2 notices in 7 days on this roster.
#
# Re-derive it if the roster gains a source that fails differently. A feed
# that flaps in twos would make this cry wolf, and the measurement above is
# the only thing standing behind the number.
#
# IT NOW ALSO DECIDES FOR THE SITE READERS AND EDGAR, which were not in that
# measurement. DGXX's one episode ran over 900 passes; EDGAR's one observed
# failure, two companies on 2026-11-20, lasted a single pass.
FEED_FAIL_ALERT = 2


def _source_name(label):
    """A health label as a reader should see it. A bare ticker is a feed."""
    return label if " " in label else f"{label} feed"


# Discord refuses a message over 2,000 characters outright, so a long list
# would cost the whole notice. The margin is for the emoji, which some
# counters read as two.
NOTICE_LIMIT = 1900


def bounded_notice(head, items):
    """`head`, then one line per item, then a count of whatever did not fit."""
    lines = []
    for i in items:
        when = i.get("published")
        day = (datetime.fromtimestamp(when, timezone.utc).date().isoformat()
               if when else "no date")
        lines.append(f"- {i.get('ticker') or '?'} {day} "
                     f"{(i.get('title') or 'Untitled')[:100]}")
    for shown in range(len(lines), -1, -1):
        rest = len(lines) - shown
        text = "\n".join([head] + lines[:shown]
                         + ([f"...and {rest} more."] if rest else []))
        if len(text) <= NOTICE_LIMIT:
            return text
    return text[:NOTICE_LIMIT]


def missed_while_dark(items, label, since, now):
    """What `label` published while it was dark and the age limit now drops.

    `items` must be the never-seen ones, so nothing already posted can appear.
    `since` narrows that further, because an id also leaves `seen` by eviction
    and an old release then looks new again: anything already past the limit
    when the source went dark was not lost to the outage. `since` is None for
    an outage that began before this was recorded, and then all of them count.

    An undated item is left out. undated_notice() reports those.
    """
    floor = since - MAX_AGE_DAYS * 86400 if since else 1
    lost = [i for i in items if i.get("read_from") == label
            and (i.get("published") or 0) >= floor and not within_age(i, now)]
    return sorted(lost, key=lambda i: i["published"], reverse=True)


def report_feed_health(state, feed_ok, unseen=(), now=None):
    """Say something out loud when a source goes dark, once per episode.

    THE OUTAGE THIS EXISTS FOR WAS SILENT. BGDE's feed stopped answering at
    2026-08-10T16:06Z and the workflow went on succeeding, because a feed
    returning nothing is not an error — 22 hours later it was noticed only
    because an expected release never appeared. `failure-notice.yml` cannot
    catch this by construction: it fires on a failed run, and these runs pass.

    Once per episode, not once per run: the open BGDE outage would otherwise
    have posted 24 times and taught the reader to mute the channel, which is
    the failure mode that file's own header warns about.

    THREE KINDS OF LABEL, ONE RULE. A bare ticker is that company's feed,
    "DGXX site" one of the four page and CMS readers, "MARA EDGAR" that
    company's filing index. The last two were left out until 2026-12, and DGXX
    then answered 403 for seven weeks with nobody told. Everything that goes
    dark on the same pass shares ONE message, so losing EDGAR or the network
    outright is one notice and not twenty-two.

    `unseen` is this run's never-seen items. On a recovery the ones the age
    limit is about to drop are named, here and in the log: "answering again"
    alone read as nothing having been lost.

    A NOTICE COUNTS ONLY ONCE DISCORD HAS TAKEN IT. The network failure that
    takes out the sources is likely to take the notice with it. An outage
    stays unalerted until then, so the next pass says it. A recovery cannot be
    worked out again, because its items are in `seen` by then, so its text
    waits in `ops_pending`.
    """
    now = time.time() if now is None else now
    health = state.setdefault("feeds", {})
    dark, back, missed, undatable = [], [], [], False
    for label in sorted(feed_ok):
        rec = health.setdefault(label, {"fails": 0, "alerted": False})
        if feed_ok[label]:
            # The count and not `alerted`: an outage whose notice never got
            # through still has losses to name.
            if rec["fails"] >= FEED_FAIL_ALERT:
                back.append(f"{_source_name(label)} ({rec['fails']} failed "
                            f"reads)")
                lost = missed_while_dark(unseen, label, rec.get("since"), now)
                missed += lost
                undatable |= bool(lost) and not rec.get("since")
            rec["fails"], rec["alerted"] = 0, False
            rec.pop("since", None)
            continue
        if not rec["fails"]:
            rec["since"] = int(now)
        rec["fails"] += 1
        if rec["fails"] >= FEED_FAIL_ALERT and not rec["alerted"]:
            dark.append(label)

    if dark:
        edgar = [d for d in dark if d.endswith(" EDGAR")]
        other = [d for d in dark if d not in edgar]
        lines = []
        if other:
            lines.append(
                f"⚠️ **Nothing read on {FEED_FAIL_ALERT} consecutive runs:** "
                f"{', '.join(map(_source_name, other))}. Those releases now "
                f"reach Discord only if another source or an 8-K carries "
                f"them.")
        if edgar:
            companies = [k for k in feed_ok if k.endswith(" EDGAR")]
            if any(feed_ok[k] for k in companies):
                who = ", ".join(d[:-len(" EDGAR")] for d in edgar)
            else:
                # Including any that only went dark on this pass, or the next
                # one would announce the same outage again for them.
                who = f"any of the {len(companies)} companies"
                dark += companies
            lines.append(
                f"⚠️ **EDGAR could not be read on {FEED_FAIL_ALERT} "
                f"consecutive runs**, now for {who}. No filing of theirs can "
                f"post until it answers. The run log has the status.")
        if _ops_notice("\n".join(lines)):
            for label in dark:
                health[label]["alerted"] = True

    pending = state.pop("ops_pending", [])
    if back:
        head = f"✅ **Answering again:** {', '.join(back)}."
        if missed:
            missed.sort(key=lambda i: i["published"], reverse=True)
            head += (f"\n**{len(missed)} item(s) read for the first time are "
                     f"older than {MAX_AGE_DAYS} days, so they are recorded "
                     f"and NOT posted:**")
            if undatable:
                head += (" (part of this outage began before its start was "
                         "recorded, so a very old one may have been posted "
                         "long ago)")
            if any(i.get("read_from") == "GLXY" for i in missed):
                head += " (a GLXY one may have posted from its newsroom)"
            print(f"  feed health: {len(missed)} item(s) missed while dark:")
            for i in missed:
                print(f"    {bounded_notice('', [i]).strip()}")
        pending.append(bounded_notice(head, missed))
    # Bounded, because each try can take 15s of a pass. The log has them all.
    pending = [text for text in pending if not _ops_notice(text)][-3:]
    if pending:
        state["ops_pending"] = pending

    # A RETIRED LABEL KEEPS ITS RECORD FOREVER OTHERWISE, and the summary
    # below reads every STORED record rather than only the ones checked, so a
    # feed that is deliberately switched off prints as failing on every run for
    # good. DRK was suspended on 2026-09-10 sitting at 212 fails with `alerted`
    # already set, which would have printed `failing: {'DRK': 212}` for as long
    # as the repo lives and then, on restore, posted "answering again after 212
    # consecutive failed reads" about runs that never asked. Both are exactly
    # the noise this function exists to prevent, so it cleans up after itself.
    #
    # SAFE BECAUSE THE CONDITION IS CONFIGURATION, NOT OUTCOME. collect_ir sets
    # feed_ok[label] for every configured feed either way, False when the read
    # failed, so a feed that is merely broken is present rather than absent and
    # cannot be pruned. That distinction is the whole reason this is not the
    # first_run prune trap, where dropping on "not measured this run" lost real
    # events on a transient failure.
    #
    # The empty guards cover the one case that is not configuration: an
    # IR_FEEDS that failed to build at all would otherwise wipe every record at
    # once, turning a config error into a silent loss of the alert state. Both
    # are needed, since feed_ok also holds the site readers and EDGAR.
    if feed_ok and IR_FEEDS:
        retired = sorted(set(health) - set(feed_ok))
        for label in retired:
            health.pop(label)
        if retired:
            print(f"  feed health: dropped the stored record for "
                  f"{', '.join(retired)}, no longer a configured feed. "
                  f"A feed that is restored later starts from clean counters.")

    # ALWAYS, even when everything is healthy. A check that prints only when
    # it fires is indistinguishable from a check that never ran, which is the
    # ambiguity this whole change exists to remove — and it would be absurd to
    # reintroduce it in the fix for it. Silence here would also have hidden
    # that a dry run can never advance the counter, because state is not saved.
    failing = {l: r["fails"] for l, r in health.items() if r["fails"]}
    print(f"  feed health: {len(feed_ok)} source(s) checked, "
          f"{sum(1 for v in feed_ok.values() if v)} answered"
          + (f", failing: {failing}" if failing else "")
          + (" [dry run: counters are not saved, so they cannot reach "
             f"{FEED_FAIL_ALERT}]" if DRY_RUN else ""))


def _ops_notice(text):
    """Post to the ops channel. Never raises, never blocks a run.

    Returns whether Discord took it. When Discord itself is down this fails
    along with everything else, and one log line is all there is to say.

    Mentions are switched off because release titles go through here, and in
    message text, unlike an embed title, an "@everyone" would ping.
    """
    print(f"  ops notice: {text}")
    if DRY_RUN:
        print("  ops notice: dry run, not posted.")
        return False
    if not OPS_WEBHOOK_URL:
        print("  ops notice: WEBHOOK_URL_OPS is not set, not posted.")
        return False
    try:
        r = requests.post(OPS_WEBHOOK_URL,
                          json={"content": text,
                                "allowed_mentions": {"parse": []}},
                          timeout=15)
    except requests.RequestException as e:
        print(f"  ops notice: webhook failed, {type(e).__name__}")
        return False
    if r.status_code >= 300:
        print(f"  ops notice: webhook returned {r.status_code}")
        return False
    return True


def collect_ir():
    """(items, feed_ok), where feed_ok maps each configured feed, and each of the
    four site readers as "TICKER site", to whether it yielded anything this
    run. Items leave here keyed by company, see key_by_company().

    AN EMPTY LIST IS A FAILURE FOR A SITE READER TOO. All four read an archive
    that never empties, and each returns [] only after printing which way it
    failed."""
    feed_ok = {}
    items = []
    # The scrapers and CMS readers run FIRST because one feed is deduped
    # against one of them: GLXY is read both from investor.galaxy.com's feed
    # and from www.galaxy.com's newsroom. Nothing else depends on the order.
    glxy_newsroom = scrape_galaxy()       # server-side HTML, scraped
    mark_twins(glxy_newsroom)
    # Its health rests on these alone. scrape_galaxy() returns the cards even
    # when it found no announcement, which is its parse failure.
    announced = [i for i in glxy_newsroom if not i.get("ir_card")]
    scraped = []
    for label, got in (
            ("HUT site", scrape_hut8()),      # server-side HTML, scraped
            ("GLXY site", glxy_newsroom),
            ("DGXX site", read_dgxx()),       # public Strapi, read as JSON
            ("ABTC site", read_abtc())):      # public Sanity, read as JSON
        feed_ok[label] = bool(announced if got is glxy_newsroom else got)
        scraped += [dict(i, read_from=label) for i in got]

    for label, url in IR_FEEDS.items():
        print(f"  {label}...")
        read = parse_feed(url)
        entries = read.entries
        source_url = url

        # NOT ON A REFUSAL. Discovery re-fetches the same host to look for a
        # <link rel="alternate"> on the page, which is useful when the URL was
        # wrong and pointless when the host is refusing this client: it cannot
        # answer the discovery request either. It also doubles the request rate
        # against a host that has just said no.
        if not entries and read.status not in REFUSED:
            # Not a feed, or a dead URL. Try to find the real feed on the page.
            found = discover_feed(url)
            if found and found != url:
                second = parse_feed(found)
                if second.entries:
                    entries, read = second.entries, second
                    source_url = found
                    print(f"  {label}: discovered feed at {found}")

        if not entries:
            print(f"  {label}: {feed_verdict(read)}")
            feed_ok[label] = False
            continue

        feed_ok[label] = True
        print(f"  {label}: {len(entries)} items")
        check_staleness(label, [entry_time(e) for e in entries])
        batch = [{
            "uid": entry.get("id") or entry.get("link"),
            "ticker": label,
            "read_from": label,
            "source": f"{label} · IR newsroom",
            "title": entry.get("title", "Untitled"),
            "link": entry.get("link", ""),
            "published": entry_time(entry),
            "is_edgar": False,
        } for entry in entries]
        if label == "GLXY":
            # The feed answered, so it is the source for everything on its
            # own host and the newsroom's cards for that host stand down.
            mark_twins(batch)
            scraped = [i for i in scraped if not i.get("ir_card")]
            batch = suppress_cross_host(batch, announced, label)
        items += batch

    return key_by_company(items + scraped), feed_ok


def key_by_company(items):
    """Turn each source's own id into "TICKER:id". Mutates and returns items.

    A FEED'S ID IS UNIQUE WITHIN THAT FEED AND NOWHERE ELSE. The platform
    behind BKKT, BTDR, CIFR, GLXY, IREN and VIP numbers its releases, the
    ranges overlap, and `seen` is one list for the whole roster. While ids were
    stored bare, BTDR's 9446 entered the list on 2026-08-10 and Vulcan's own
    9446 was then almost certainly taken for already posted, unlogged.

    Applied once, to everything collect_ir returns, so a new reader cannot
    forget it. EDGAR items do not pass through here and must not: an accession
    number is globally unique, and one that concerns two roster companies is
    one filing.

    `feed_id` keeps the bare id for the changeover, see is_unseen().
    `former_uids` is the same id under each symbol the company used to have.
    Without it a rename would change every key at once and repost that
    company's last week, which the bare ids were immune to.

    `twins`, set by mark_twins(), are other ids of the same release and are
    keyed here too.

    An item with no id keeps none, rather than becoming "BKKT:None", which
    would look like a real key shared by every such item.
    """
    alternates = watchlist.alt_by_ticker()
    for item in items:
        raw, ticker = item["uid"], item["ticker"]
        if not raw:
            continue
        item["feed_id"] = raw
        item["former_uids"] = [f"{t}:{raw}" for t in alternates.get(ticker, [])]
        item["twins"] = [f"{ticker}:{t}" for t in item.get("twins", [])]
        item["uid"] = f"{ticker}:{raw}"
    return items


def entry_time(entry):
    """Best-effort UTC timestamp for a feed entry. 0 if unavailable."""
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            try:
                return timegm(value)
            except (TypeError, ValueError):
                continue
    return 0


def entry_form(entry, fallback=""):
    """The form type EDGAR labels this entry with, e.g. '4' or '8-K'."""
    for tag in entry.get("tags") or []:
        term = tag.get("term")
        if term:
            return term.strip()
    return fallback


def seen_accessions(seen_uids):
    """The accession numbers inside a state file's seen ids.

    A uid is only meaningful to the source that minted it, so if the shape of
    a uid ever changes, every historical filing looks new at once and the
    channel gets a flood. The accession number does not change: it is the
    SEC's own identifier for a filing, and `filing_uid` holds the Atom-era
    format for the same reason.

    So this is the second half of that guard. `filing_uid` keeps the format
    stable going forwards; this reads the accession back out of whatever ids
    the state file already holds, so a uid that has changed shape still
    matches on its accession. Ids with no accession segment are dropped rather
    than contributing a bare uid, which would match nothing and cost a lookup.
    """
    return {u.rsplit("accession-number=", 1)[-1]
            for u in seen_uids if "accession-number=" in u}


def is_unseen(item, seen_uids, accessions, keyed_from=0):
    """Whether this item has never been posted, by uid OR by accession.

    Two independent identifiers, because either alone has a failure mode. A
    uid alone reposts everything if the uid format changes; an accession alone
    covers only EDGAR, since IR feed items have none.

    An item with no uid is never new. That is the conservative arm: an item we
    cannot record as seen would post on every run forever, so it is dropped
    instead. `item["uid"]` is indexed rather than fetched with `.get` because
    every collector sets the key, and an item missing it is a bug in a
    collector that should be loud rather than silently filtered.

    THE CHANGEOVER FROM BARE FEED IDS. Until 2026-12 a feed item was recorded
    under its bare id, so ignoring those would repost every release of the last
    MAX_AGE_DAYS at once. Honouring them for good keeps the bug for as long as
    they last, which is long: the list holds 1,000 ids and takes in about ten a
    day. So a bare id counts only for an item published before `keyed_from`,
    the moment this file first ran with company keys. Anything published later
    was never recorded bare, so a match on it can only be another company's.

    It expires by itself. MAX_AGE_DAYS after `keyed_from`, nothing old enough
    to be matched this way is young enough to post, however long its feed was
    refused.

    A dateless item reads as 0 and so counts as published before. That costs
    no release, since within_age() drops it either way, and it stops the ops
    channel being told again about an item recorded before the changeover.
    """
    if not item["uid"] or item["uid"] in seen_uids:
        return False
    if any(u in seen_uids for u in item.get("former_uids", ())):
        return False
    if any(u in seen_uids for u in item.get("twins", ())):
        return False
    if (item.get("feed_id") in seen_uids
            and (item.get("published") or 0) < keyed_from):
        return False
    return item.get("accession") not in accessions


def within_age(item, now):
    """Whether this item is inside the posting window.

    The floor is absolute: an item older than MAX_AGE_DAYS never posts however
    few items there are, because a backlog arriving at once is how a source
    that has been quiet for a month announces itself, and posting it reads as
    a month of news breaking today.

    **An item with no timestamp is dropped, not kept.** It falls to `0`, which
    is 1970, so it reads as ancient rather than as undated. This is worth
    knowing because it runs against the bias everywhere else in this component,
    which is to post twice rather than drop something real, and because
    `entry_time` returns exactly that `0` for a feed entry whose timestamp will
    not parse. So a parse failure silently costs a real item. It is current
    behaviour and this refactor keeps it; changing it is a separate decision
    that needs a measurement of how often that `0` actually occurs.
    """
    return (item.get("published") or 0) >= now - MAX_AGE_DAYS * 86400


# ------------------------------------------------------- PROXY SHARE CEILING
#
# Nothing else in this repo tracks the share CEILING. dilution.py tracks
# shares outstanding; S-3 and 424 catch a raise once it is under way. A proxy
# proposing to lift the authorized count precedes the ceiling actually moving
# by a MEDIAN OF 108 DAYS (measured 2026-08-13 over five proposals: 63, 83,
# 108, 141, 167), and it happens to roughly one roster company a year in four.
# See probe_proxy_shares.py and docs/press-monitor.md.

# THE PROPOSAL, not the description of existing capital stock. Every proxy
# says how many shares are authorized; only some ask to change it. Measured
# across 28 proxies: 26 mention it, 7 propose it.
PROPOSES_INCREASE = re.compile(
    r"(increase|amend\w*\s+\w{0,12}\s*to\s+increase)[^.]{0,120}?"
    r"(number of authorized|authorized shares|authorized (?:shares of )?common)",
    re.I | re.S)
# A REVERSE SPLIT DOES NOT RAISE THE CEILING. It lowers the issued count, so
# the unissued headroom rises RELATIVELY, and proxies describe that as an
# effect in these words. Two roster proxies carry it; one matched the rule
# above and one did not, on word order alone, so this is not a rare edge.
INCREASE_IS_AN_EFFECT = re.compile(
    r"reverse\s+(stock\s+)?split|relative(ly)?\s+(increase|amount)"
    r"|increase\s+the\s+relative|but\s+unissued", re.I)
EFFECT_WINDOW = 200
# "from 500,000,000 to 1,000,000,000". Two of seven measured proposals carry
# the pair close enough to read; the rest are still worth posting without it.
AUTHORIZED_FROM_TO = re.compile(
    r"from\s+([\d,]{7,})\s+(?:shares\s+)?to\s+([\d,]{7,})", re.I)
PROXY_FORMS = ("DEF 14A", "PRE 14A")


def proposes_increase(text):
    """The match for a genuine proposal to raise the ceiling, or None.

    EVERY candidate is tested, not just the first. A proxy that proposes a
    reverse split AND an authorized increase is a common combination, and
    rejecting the document on its first effect-qualified sentence would lose
    the real proposal further down it.
    """
    for m in PROPOSES_INCREASE.finditer(text or ""):
        around = text[max(0, m.start() - EFFECT_WINDOW):m.end() + EFFECT_WINDOW]
        if not INCREASE_IS_AN_EFFECT.search(around):
            return m
    return None


def proxy_title(text):
    """The headline for a proxy proposing a higher ceiling, or "".

    "" means this proxy is not proposing one and must not post at all. Unlike
    every other form this component carries, a proxy is only interesting when
    it says a particular thing: posting all of them would be one or two a
    year per company saying nothing.
    """
    m = proposes_increase(text)
    if not m:
        return ""
    pair = AUTHORIZED_FROM_TO.search(text[m.start():m.start() + 600])
    if pair:
        return (f"Proposes raising authorized shares: "
                f"{pair.group(1)} -> {pair.group(2)}")
    return "Proposes raising authorized shares"


def filing_document(cik, accession, primary):
    """The URL of a filing's SOURCE document, not EDGAR's rendered view.

    EDGAR's `primaryDocument` for a structured filing points at the
    XSL-rendered HTML. Parsing that as XML fails in a way that reads as "this
    filing is not structured after all", which is how three companies were
    once written off here. The source sits in the same accession directory
    with the stylesheet segment removed.
    """
    parts = [p for p in (primary or "").split("/")
             if p and not p.lower().startswith("xsl")]
    if not parts:
        return ""
    return (f"https://www.sec.gov/Archives/edgar/data/{cik.lstrip('0')}/"
            f"{accession.replace('-', '')}/{'/'.join(parts)}")


def form_144_source(cik, accession, primary):
    """The URL of a Form 144's SOURCE xml, or "" if it is not xml.

    Same stylesheet-stripping as `filing_document`, plus the requirement that
    what is left is actually XML: a 144 whose primary document is HTML cannot
    be parsed for seller and size, and no fetch is better than one whose
    failure would read as a filing carrying no detail.
    """
    url = filing_document(cik, accession, primary)
    return url if url.lower().endswith(".xml") else ""


# Leaf elements of the Form 144 schema, read off a real filing rather than
# guessed. An earlier tolerant version of this — "the first leaf ending in
# name, skipping anything under issuer" — returned the BROKER, because the
# schema nests the seller inside `issuerInfo`.
F144_FIELDS = {
    "nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold": "seller",
    "relationshipToIssuer": "relationship",
    "noOfUnitsSold": "shares",
    "aggregateMarketValue": "value",
    "noOfUnitsOutstanding": "outstanding",
    "approxSaleDate": "sale_date",
}


def _leaf(node):
    return node.tag.split("}", 1)[-1]


def _sum_blocks(blocks):
    """The size of a sale filed as several securitiesInformation blocks.

    A NOTICE REPEATS THE WHOLE BLOCK PER BROKER OR PER CLASS. Read off a real
    one on 2026-12-22, RIOT 0001415889-23-009032: 258,196 shares through one
    broker and 16,500 through another, so the sale is their sum. The first
    block alone understated it by 6%.

    A figure missing from any block is left out rather than totalled short.
    `outstanding` survives only when every block gives the same class and the
    same number, because a fraction over two different denominators is not a
    fraction of anything. That filing gives 3,333,268 and 3,316,768.
    """
    rows = [{_leaf(n): (n.text or "").strip() for n in b.iter()}
            for b in blocks]
    out = {"blocks": len(rows)}
    for leaf, key in (("noOfUnitsSold", "shares"),
                      ("aggregateMarketValue", "value")):
        numbers = [_as_number(r.get(leaf)) for r in rows]
        out[key] = None if None in numbers else sum(numbers)
    stated = {(r.get("securitiesClassTitle"), r.get("noOfUnitsOutstanding"))
              for r in rows}
    out["outstanding"] = stated.pop()[1] if len(stated) == 1 else None
    return out


def parse_144(xml_text):
    """{seller, relationship, shares, value, outstanding, sale_date} or {}.

    With `blocks` as well, and totals for the figures, when the notice covers
    more than one block. See _sum_blocks().

    Never raises. A 144 that will not parse must still post as a bare filing
    line rather than taking down the run: the fact that an affiliate filed an
    intent to sell is worth more than the detail of how much.
    """
    try:
        root = ET.fromstring(xml_text or "")
    except ET.ParseError:
        return {}
    out = {}
    for node in root.iter():
        key = F144_FIELDS.get(_leaf(node))
        if key and key not in out and (node.text or "").strip():
            out[key] = node.text.strip()
    blocks = [n for n in root.iter() if _leaf(n) == "securitiesInformation"]
    if len(blocks) > 1:
        out.update(_sum_blocks(blocks))
    return out


def sale_title(details):
    """The headline for a proposed sale, or "" if there is nothing to say.

    WHY THE PERCENTAGE IS COMPUTED HERE. A share count alone invites the
    reader to supply a baseline from intuition, and for a roster whose share
    counts run from 78 million to 3 billion that intuition is wrong. The 144
    carries `noOfUnitsOutstanding` in the same filing, so the fraction costs
    nothing and is the only figure comparable across companies.
    """
    seller = details.get("seller")
    if not seller:
        return ""
    bits = []
    shares = _as_number(details.get("shares"))
    if shares is not None:
        bits.append(f"{shares:,.0f} sh")
    value = _as_number(details.get("value"))
    if value is not None:
        bits.append(f"${value / 1e6:.2f}M" if value >= 1e6 else f"${value:,.0f}")
    outstanding = _as_number(details.get("outstanding"))
    if shares is not None and outstanding:
        bits.append(f"{shares / outstanding * 100:.3f}% of shares out")
    if details.get("blocks"):
        bits.append(f"in {details['blocks']} blocks")
    who = seller.title() if seller.isupper() else seller
    relationship = details.get("relationship")
    if relationship:
        who = f"{who} ({relationship})"
    return f"Proposed sale — {who}" + (f": {', '.join(bits)}" if bits else "")


def _as_number(text):
    """A number from an EDGAR text field, or None. Never raises."""
    try:
        return float(str(text).replace(",", ""))
    except (TypeError, ValueError):
        return None


def keep_proxy(item):
    """True if this proxy proposes a higher ceiling, retitling it; False if it
    was read and does not; None if it COULD NOT BE READ.

    Unlike every other tracked form, a proxy is only worth posting when it
    says a particular thing. Measured across 28 proxies, 26 mention authorized
    shares and 7 propose raising the count, so posting them all would be one
    or two a year per company saying nothing, and the seven that matter would
    be buried among them.

    Fetches the body, which is why this runs at the end of the candidate loop
    rather than in `collect_all`: only an item that has already survived the
    seen check, the baseline suppression and the age floor is worth a request.
    Proxies are rare — under one a week across the roster.

    FAILS CLOSED, which is the opposite of `carries_press_release`. A proxy
    that cannot be fetched or read is not posted, because the alternative is
    posting "Proxy statement" with no reason to read it, every time a fetch
    fails.

    BUT NOT FOR GOOD. None and False were one value until 2026-12, so an
    unread proxy was logged as proposing nothing and never tried again. The
    caller now leaves a None out of `seen` and the next pass retries it. What
    ends that is the age limit, which runs before this: past MAX_AGE_DAYS the
    filing is recorded and never reaches here.
    """
    url = filing_document(item.get("cik", ""), item.get("accession", ""),
                          item.get("primary", ""))
    if not url:
        print(f"  proxy: {item.get('ticker')} names no primary document")
        return None
    try:
        r = requests.get(url, headers=sec_headers("www.sec.gov"),
                         timeout=(8, 30))
        time.sleep(0.15)
    except requests.RequestException as e:
        print(f"  proxy: {type(e).__name__} for {item.get('ticker')}")
        return None
    if r.status_code != 200:
        print(f"  proxy: HTTP {r.status_code} for {item.get('ticker')}")
        return None
    text = page_text.extract_text(r.text)
    if not (text or "").strip():
        print(f"  proxy: no text in the document for {item.get('ticker')}")
        return None
    title = proxy_title(text)
    if not title:
        return False
    item["title"] = title
    # The same amber as an unannounced material filing, and for the same
    # reason: a reader's prior on a main-channel post is that the company
    # announced something, and a proposal to raise the share ceiling is
    # filed rather than announced.
    item["unannounced"] = True
    print(f"  proxy: {item.get('ticker')} — {title}")
    return True


def enrich_144(items):
    """Give each Form 144 a title carrying who, how much, and what fraction.

    Fetches one small XML per filing, and ONLY for items already selected for
    posting: the age floor and the per-run cap have both run by this point,
    so the cost is bounded by what the channel will actually carry — measured
    at two to three Form 144s a week across the whole roster.

    Fails open in every direction. A filing that will not fetch, will not
    parse, or carries no seller keeps the plain "Proposed insider sale" title
    it already has. An affiliate's intent to sell is worth posting even when
    the detail is unavailable, and this must never be the reason a run dies.
    """
    enriched = 0
    for item in items:
        if not str(item.get("form", "")).startswith("144"):
            continue
        url = form_144_source(item.get("cik", ""), item.get("accession", ""),
                              item.get("primary", ""))
        if not url:
            continue
        try:
            r = requests.get(url, headers=sec_headers("www.sec.gov"),
                             timeout=(8, 20))
            time.sleep(0.15)
            body = r.text if r.status_code == 200 else ""
        except requests.RequestException as e:
            print(f"  form 144: {type(e).__name__} for {item.get('ticker')}")
            continue
        title = sale_title(parse_144(body))
        if title:
            item["title"] = title
            enriched += 1
    if enriched:
        print(f"  form 144: {enriched} enriched with seller and size.")
    return enriched


def undated_items(items):
    """Items carrying no usable timestamp, counted per ticker.

    Measured 2026-08-13 across all twenty IR sources: 0 of 223 items. So this
    counts nothing in normal traffic, and that is the point — it exists for
    the case where a source's date format changes, which is invisible in every
    other check this component has.

    A feed serving entries whose dates will not parse passes
    `report_feed_health`, because entries WERE returned; passes
    `check_staleness`, which treats all-zero timestamps as no timestamps and
    logs nothing; and then loses every item to `within_age`, which reads the
    `0` as 1970. `main()` marks items seen before the age floor runs, so each
    one is recorded as seen and can never return. Three silent passes and a
    permanent loss, from a source answering 200 the whole time.

    Counted over items that are still fresh at the point of the drop, so each
    lost item is reported exactly once: on the next run it is seen, so it is
    not fresh, so it is not counted again. That is what keeps a broken source
    from raising the same notice every fifteen minutes forever.
    """
    counts = {}
    for item in items:
        if not item.get("published"):
            key = item.get("ticker") or "?"
            counts[key] = counts.get(key, 0) + 1
    return counts


def undated_notice(counts):
    """The ops line for a batch of undated items, or "" if there were none.

    Names every ticker and its count rather than a bare total, because the
    shape of the loss is the diagnosis: one item from one source is an odd
    release, while every item from one source is that source's date format
    having changed underneath us.
    """
    if not counts:
        return ""
    total = sum(counts.values())
    named = ", ".join(f"{t} {n}" for t, n in sorted(counts.items()))
    return (f"⚠️ **{total} item(s) with no readable date** — dropped by the "
            f"age floor and recorded as seen, so they cannot return: {named}. "
            "A source's date format has probably changed.")


def passes_keywords(item):
    if not KEYWORDS:
        return True
    haystack = item["title"].lower()
    return any(k.lower() in haystack for k in KEYWORDS)


# What became of one post. Four outcomes because each needs something different
# from the caller, and all are non-empty strings, so compare, never truth-test.
SENT = "sent"
REJECTED = "rejected"         # Discord answered no: bad webhook or bad item
UNAVAILABLE = "unavailable"   # Discord down, unreachable or still limiting
UNCONFIRMED = "unconfirmed"   # went out, no answer: may be in the channel

# A blip lasts seconds, so three tries with 2s and 4s between them. Small on
# purpose: a pass is killed at 780s, and a killed pass saves nothing.
POST_TRIES = 3
# Posts in a row that Discord did not serve before a batch stops trying. The
# rest go back for the next run. It is what keeps a dead Discord inside that
# 780s, and limits how many items a hanging one can leave UNCONFIRMED.
OUTAGE_STOP = 3


def post(item, webhook, color=0x1F6FEB):
    """Post one item to a webhook. Payload shape inferred from the host.

    A 5xx, or a connection that was never made, is retried here. A READ
    TIMEOUT OR A DROPPED CONNECTION IS NOT: the request had gone out, so
    Discord may have posted it and only the answer was lost, and a second try
    would put it in the channel twice.
    """
    if "discord.com" in webhook or "discordapp.com" in webhook:
        payload = {
            "embeds": [{
                "title": item["title"][:250],
                "url": item["link"],
                "footer": {"text": item["source"]},
                "color": color,
            }]
        }
    else:  # Slack incoming webhook
        payload = {
            "text": f"*{item['source']}*\n<{item['link']}|{item['title']}>"
        }
    limited = False
    for attempt in range(POST_TRIES):
        last = attempt + 1 == POST_TRIES
        try:
            r = requests.post(webhook, json=payload, timeout=(8, 20))
        except requests.ReadTimeout:
            print("  webhook took the post and did not answer; it may have "
                  "gone out, so it is not sent again", file=sys.stderr)
            return UNCONFIRMED
        except requests.ConnectionError as e:
            if not webhook_post.never_sent(e):
                print("  webhook dropped the connection without answering; "
                      "the post may have gone out, so it is not sent again",
                      file=sys.stderr)
                return UNCONFIRMED
            # The class name only: the message holds the webhook URL.
            print(f"  webhook unreachable: {type(e).__name__}, attempt "
                  f"{attempt + 1} of {POST_TRIES}", file=sys.stderr)
            if not last:
                time.sleep(2 * (attempt + 1))
            continue
        except requests.RequestException as e:
            print(f"  webhook failed: {type(e).__name__}", file=sys.stderr)
            return REJECTED

        if r.status_code == 429:
            # Discord tells us how long to wait. Honour it rather than dropping
            # the item: a burst during earnings season is exactly when this
            # fires. Once only, because the wait can be 30s.
            wait = 5.0
            try:
                wait = float(r.json().get("retry_after", 5))
            except (ValueError, AttributeError, TypeError):
                pass
            wait = min(wait + 0.5, 30.0)
            if not limited and not last:
                limited = True
                print(f"  rate limited, waiting {wait:.1f}s", file=sys.stderr)
                time.sleep(wait)
                continue
            print("  still rate limited; will retry next run", file=sys.stderr)
            return UNAVAILABLE

        if r.status_code >= 500:
            print(f"  webhook returned {r.status_code}, attempt "
                  f"{attempt + 1} of {POST_TRIES}", file=sys.stderr)
            if not last:
                time.sleep(2 * (attempt + 1))
            continue

        if r.status_code >= 300:
            print(f"  webhook returned {r.status_code}: {r.text[:200]}",
                  file=sys.stderr)
            return REJECTED

        time.sleep(1.0)  # stay inside Discord's per-webhook burst limit
        return SENT
    return UNAVAILABLE


def send_batch(batch, webhook, color=None):
    """Post a list. Returns (number sent, failed items, unconfirmed items).

    `failed` did not go out and is safe to try again. A REJECTED item does not
    count towards OUTAGE_STOP: Discord answered, quickly, and three items it
    always refuses must not hold back everything queued behind them.
    """
    sent, failed, unconfirmed, down = 0, [], [], 0
    for n, item in enumerate(batch):
        if down >= OUTAGE_STOP:
            print(f"  Discord did not serve {down} posts in a row; leaving "
                  f"the other {len(batch) - n} for the next run.")
            failed += batch[n:]
            break
        result = post(item, webhook, color=color or (
            UNANNOUNCED_COLOR if item.get("unannounced") else 0x1F6FEB))
        down = down + 1 if result in (UNAVAILABLE, UNCONFIRMED) else 0
        if result == SENT:
            sent += 1
        elif result == UNCONFIRMED:
            unconfirmed.append(item)
        else:
            failed.append(item)
    return sent, failed, unconfirmed


def report_unsent(state, failed, unconfirmed):
    """Tell ops about posts that did not go out. Returns whether state changed.

    A failed item is named once, not on each of the passes that retry it.
    `unsent_told` holds the ones ops has heard about, and an item joins it
    only if the notice was delivered: with Discord down this fails like the
    posts did, and ops is told when it comes back if the item still fails.
    It leaves once it is in `seen`, posted or too old, and not merely because
    its source missed a pass.

    An UNCONFIRMED item is in `seen` and never sent again, so its notice is
    the only trace it leaves. One Discord did not take waits in `ops_pending`,
    which report_feed_health sends on the next pass.
    """
    before = state.get("unsent_told", [])
    done = set(state["seen"])
    told = [u for u in before if u not in done][-200:]
    new = [i for i in failed if i["uid"] not in before]
    if new and _ops_notice(bounded_notice(
            f"⚠️ **{len(new)} item(s) could not be posted to Discord.** Each "
            f"is retried every run until it is {MAX_AGE_DAYS} days old, then "
            f"dropped. A deleted webhook or a refused item will not fix "
            f"itself; the run log has the reason.", new)):
        told += [i["uid"] for i in new]
    kept = False
    if unconfirmed:
        text = bounded_notice(
            f"⚠️ **{len(unconfirmed)} item(s) may not have been posted.** "
            f"Discord took each one and never answered. They are NOT sent "
            f"again, because they may be in the channel. Please check for:",
            unconfirmed)
        if not _ops_notice(text):
            state["ops_pending"] = (state.get("ops_pending", []) + [text])[-3:]
            kept = True
    if told:
        state["unsent_told"] = told
    else:
        state.pop("unsent_told", None)
    return kept or told != before


# Used by both probe_body_dates.py and record_disclosed_dates() below. It
# lives here because it needs headers_for(), and the per-host header
# knowledge that function carries is not worth duplicating or splitting —
# see HOST_HEADERS.
BODY_TIMEOUT = (10, 15)
BODY_MAX_BYTES = 400_000


def announcement_body(link):
    """The text of a release page, or None. Never raises.

    Extraction lives in page_text so it can be tested without feedparser.
    Streams the response and stops reading once BODY_MAX_BYTES is reached, so
    the cap bounds the download itself — not just how much of an already
    fully-buffered response gets decoded. Without stream=True, requests.get
    reads the whole body before this function ever sees it, and a slice
    afterwards would be a cap on decoding, not on the fetch.
    """
    if not link:
        return None
    try:
        r = requests.get(link, headers=headers_for(link), timeout=BODY_TIMEOUT,
                         stream=True)
    except requests.RequestException as e:
        print(f"    body fetch failed: {type(e).__name__} for {link[:70]}")
        return None
    try:
        if r.status_code != 200:
            print(f"    body fetch HTTP {r.status_code} for {link[:70]}")
            return None
        raw = bytearray()
        try:
            for chunk in r.iter_content(chunk_size=65536):
                raw.extend(chunk)
                if len(raw) >= BODY_MAX_BYTES:
                    break
        except requests.RequestException as e:
            print(f"    body fetch failed mid-read: {type(e).__name__} for "
                  f"{link[:70]}")
            return None
    finally:
        r.close()
    html = bytes(raw[:BODY_MAX_BYTES]).decode("utf-8", "replace")
    return page_text.extract_text(html, limit=BODY_MAX_BYTES)


def record_disclosed_dates(items, fresh_uids):
    """Extract announced reporting dates from item titles and store them.

    Runs over EVERY item, not only the ones that will post. An announcement
    dropped by the age floor or by MAX_POSTS_PER_RUN is still a valid date,
    and the calendar has no other way to learn it.

    `fresh_uids` gates the BODY FETCH only, never the title path. Over every
    item it would re-fetch the same dozen pages on each pass, about eight
    times an hour, indefinitely, for an answer that does not change. That
    gate is also why the body measurement this rule is built on never
    sampled anything from here: the announcements were all old. Backfilling
    is probe_body_dates.py's job, and this is not that.
    """
    today = datetime.now(timezone.utc).date()
    companies, status = ed.load()
    if status == "unreadable":
        # An unreadable store is a SOURCE FAILURE, not a blank slate. Saving
        # now would overwrite it with only what this run's feeds yielded,
        # destroying records for any company whose announcement has since
        # scrolled out of the feed window — see the CRITICAL note above
        # save_state() for the same principle applied to state.json. Skip the
        # write entirely and leave the file exactly as it is; nothing here
        # recovers a corrupt file, and nothing here should make it worse.
        print("  earnings dates: existing file is unreadable — SKIPPING the "
              "write this run so it is not overwritten with a partial "
              "rebuild. Dates were not recorded this run; "
              "earnings_dates.json is left untouched.")
        return
    elif status == "missing":
        print("  earnings dates: no file yet — this run creates it.")

    counts = {"ok": 0, "no-date": 0, "past": 0, "no-match": 0}
    body = {"eligible": 0, "fetched": 0, "failed": 0,
            "ok": 0, "several": 0, "no-candidates": 0, "past": 0,
            "no-baseline": 0}
    no_date_examples = []
    for item in items:
        entry = EXTRA_CIKS.get(item.get("ticker") or "")
        if not entry:
            continue
        body_hit = False
        published = item.get("published")
        released = (datetime.fromtimestamp(published, timezone.utc).date()
                    if published else None)
        when, reason = ed.extract(item.get("title"), today, released)
        counts[reason] += 1
        if reason == "no-date":
            if len(no_date_examples) < 3:
                # The informative miss: an announcement whose date is in the
                # body rather than the title. probe_body_dates.py measures
                # this population in full; this is the sample in the log.
                no_date_examples.append(
                    f"{item['ticker']}: {item.get('title')!r}")
            # A title naming a forthcoming event is the only population the
            # rule was measured over. A results release is dense with dates
            # and was never in scope.
            if ed.names_a_scheduled_event(item.get("title")):
                body["eligible"] += 1
                if item.get("uid") in fresh_uids:
                    text = announcement_body(item.get("link"))
                    if text is None:
                        body["failed"] += 1
                    else:
                        body["fetched"] += 1
                        found, why = ed.date_from_body(text, released, today)
                        body[why] += 1
                        if found is not None:
                            when, reason = found, "ok"
                            body_hit = True
        if when is None:
            continue
        iso = (datetime.fromtimestamp(published, timezone.utc).isoformat()
               if published else None)
        source = "body" if body_hit else "title"
        if ed.upsert(companies, entry[0], item["ticker"], when,
                     item.get("uid"), item.get("title"), iso, source=source):
            print(f"  earnings dates: {item['ticker']} -> {when} "
                  f"({source}) from {item.get('title')!r}")

    print(f"  earnings dates: {counts['ok']} recorded from titles, "
          f"{counts['no-date']} announcement(s) with no parsable date, "
          f"{counts['past']} rejected as past, {len(companies)} on file.")
    if no_date_examples:
        print("  earnings dates: no-date example(s): "
              + "; ".join(no_date_examples))
    # A RUN THAT STORES NOTHING IS NOT EVIDENCE THE RULE WORKS. The previous
    # body measurement logged "Bodies fetched 0" for months and read as
    # working. `eligible` is the number that separates "no candidate item
    # this run" from "fetched and found nothing", so it is printed even when
    # every other number is zero.
    # `fetched` and `failed` are the two arms of the freshness gate, so their
    # sum is what "new enough" means. Printing `fetched` alone said "0 new
    # enough to fetch" on a run where items WERE new enough and every fetch
    # failed, which points at the gate when the fault is the source. A sum
    # cannot drift from the branches the way a third counter could.
    tried = body["fetched"] + body["failed"]
    print(f"  earnings dates: body rule — {body['eligible']} in scope "
          f"({tried} new enough to fetch), {body['failed']} fetch "
          f"failed; {body['ok']} stored, {body['several']} had several "
          f"dates, {body['no-candidates']} had none, {body['past']} were "
          f"past, {body['no-baseline']} had no release date to check "
          f"against.")
    if DRY_RUN:
        print("  earnings dates: dry run — nothing written.")
        return
    ed.save(companies)


# Exit status for "state is saved, and nothing that should have been posted
# was". NOT 1: monitor.yml persists nothing after any other failure, and this
# run's state is good. It commits the state, then fails the run.
EXIT_NOTHING_SENT = 3


def main():
    if DRY_RUN:
        print("DRY RUN — nothing posted, state not saved.\n")
    elif not WEBHOOK_URL:
        sys.exit("WEBHOOK_URL is not set.")
    if not SEC_USER_AGENT:
        sys.exit("SEC_USER_AGENT is not set. Use: 'Your Name your@email.com'")

    state = load_state()
    seen = set(state["seen"])
    # Older state may hold ids in a different shape. Index by accession number
    # so a change of data source can't make every historical filing look new.
    accessions = seen_accessions(state["seen"])
    # When feed ids became company keys, recorded by the first run that writes
    # them rather than written here as a date: a constant that turned out to be
    # earlier than the deploy would repost whatever was published in between.
    keyed_from = state.setdefault("feed_ids_keyed_from", int(time.time()))

    resolved = {}
    if TICKERS:
        print(f"Resolving {len(TICKERS)} tickers...")
        resolved = resolve_ciks(TICKERS)
    for label, (cik, name) in EXTRA_CIKS.items():
        resolved[label] = (cik.zfill(10), name)
        print(f"  {label}: pinned to CIK {cik.zfill(10)} ({name})")
    print(f"Checking EDGAR for {len(resolved)} companies...")
    items, edgar_insider, edgar_ok = collect_all(resolved)
    print(f"Checking {len(IR_FEEDS)} IR feeds...")
    ir_items, feed_ok = collect_ir()
    items += ir_items

    insider_items = []
    if INSIDER_WEBHOOK_URL:
        insider_items = edgar_insider
        print(f"Insider channel: {len(insider_items)} Form 4 filing(s).")
    else:
        print("WEBHOOK_URL_INSIDER not set — skipping insider channel.")

    all_items = items + insider_items
    fresh = [i for i in items if is_unseen(i, seen, accessions, keyed_from)]
    insider_fresh = [i for i in insider_items
                     if is_unseen(i, seen, accessions, keyed_from)]
    print(f"{len(all_items)} items seen, {len(fresh)} new, "
          f"{len(insider_fresh)} new insider.")

    # First run: record everything, post nothing. Avoids a wall of backlog.
    if not state.get("initialized"):
        state["seen"] = [i["uid"] for i in all_items if i["uid"]]
        state["initialized"] = True
        if DRY_RUN:
            print(f"First run: would baseline {len(state['seen'])} id(s). "
                  f"State not saved.")
            return
        save_state(state, len(all_items))
        print("First run complete — baseline recorded, nothing posted.")
        return

    # After the first-run return: a baseline run has no history to judge a
    # feed against, and calling every feed healthy or broken on that run
    # would either mute a real outage or invent one.
    #
    # One `now` for this and for the age floor below, so what is named here as
    # about to be dropped is exactly what the floor drops.
    now = time.time()
    report_feed_health(state, {**feed_ok, **edgar_ok}, fresh + insider_fresh,
                       now)

    # This must never be able to cost a press post. record_disclosed_dates()
    # touches a second file that has nothing to do with whether an item
    # posts, and it runs before the posting loop below — an unhandled
    # exception here (an ed.save() OSError, an unexpected item shape) would
    # abort main() and silence the whole channel for a failure that has
    # nothing to do with press items.
    try:
        record_disclosed_dates(all_items,
                               {i["uid"] for i in fresh + insider_fresh})
    except Exception as e:
        print(f"  earnings dates: FAILED this run — {type(e).__name__}: {e}. "
              f"Dates were not recorded this run; continuing to post.",
              file=sys.stderr)

    # Mark everything fresh as seen up front. Items we don't post this run are
    # still recorded, so a big backlog can't re-flood on the next run.
    for item in fresh + insider_fresh:
        seen.add(item["uid"])
        state["seen"].append(item["uid"])

    # What is left was recognised by an old bare id or a former ticker. Record
    # it under its current key too, or it stays recognised only by a rule that
    # reads its date, and a feed that restamps an edited release would repost
    # it. Once per item, about 180 at the changeover against a cap of 1,000.
    rekeyed = 0
    for item in ir_items:
        if item["uid"] and item["uid"] not in seen:
            seen.add(item["uid"])
            state["seen"].append(item["uid"])
            rekeyed += 1
    if rekeyed:
        print(f"{rekeyed} feed item(s) already recorded under an older id, "
              f"now under TICKER:id.")

    # The other id of a release read two ways, whichever copy was posted.
    for item in ir_items:
        for uid in item.get("twins", ()):
            if uid not in seen:
                seen.add(uid)
                state["seen"].append(uid)

    # A company appearing for the first time posts nothing at all, press or
    # insider. This runs AFTER the marking above, so its items are recorded as
    # seen exactly like any other suppressed item and cannot return next run.
    # THIS RECORDS A COMPANY THIS RUN MAY NEVER HAVE READ, and that is a
    # KNOWN EXPOSURE rather than an oversight. A roster addition landing on a
    # run where that company's EDGAR request fails is recorded as established,
    # and its filings post on the next run. `edgar_ok` can now tell that case
    # from a quiet company, and nothing here uses it yet.
    #
    # `dilution`, `crossings` and `holder_events` fixed the identical shape on
    # 2026-08-18 by pruning unmeasured keys before saving. THAT FIX IS UNSAFE
    # HERE, and an earlier version of this comment gave the wrong reason: it
    # claimed the record and the suppression are separate in those three. They
    # are NOT — in `holder_events` and `dilution` a suppressed item is already
    # in `seen` or already overwritten, which is the same hazard as here, and
    # pruning on unmeasured-alone genuinely lost real events until `has_state`
    # was added. What is different is that those three can ASK whether they
    # have ever measured a company — a stored count, armed flags, an era floor
    # — so `has_state` makes the prune safe. This component cannot: EDGAR uids
    # carry no company and `seen` is capped and evicting, which is the measured
    # reason `baselined` was never keyed off it. With no such question to ask,
    # a prune here is unmeasured-alone by construction, and that is the version
    # that loses items.
    #
    # WHAT BOUNDS IT: MAX_AGE_DAYS, to seven days of that company's items. The
    # fix left to make is to hold a new company out of the record, and suppress
    # its items, on a run where `edgar_ok` says it was not read.
    new_companies, _suppressed = baseline_companies(
        state, EXTRA_CIKS, fresh + insider_fresh)
    if new_companies:
        blocked = set(new_companies)
        fresh = [i for i in fresh if i.get("ticker") not in blocked]
        insider_fresh = [i for i in insider_fresh
                         if i.get("ticker") not in blocked]

    # The form axis, AFTER the company axis so that filings from a company
    # that is also new are counted once, under the heading that explains them.
    # Same placement rationale as above: everything here was marked seen at
    # the top of this block, so nothing suppressed can return next run.
    press_blocked, insider_blocked = baseline_forms(state, fresh,
                                                    insider_fresh)
    if press_blocked:
        fresh = [i for i in fresh if i["uid"] not in press_blocked]
    if insider_blocked:
        insider_fresh = [i for i in insider_fresh
                         if i["uid"] not in insider_blocked]

    # One filing listed under two roster companies posts once. AFTER both
    # suppressions above, see one_per_filing().
    fresh = one_per_filing(fresh)
    insider_fresh = one_per_filing(insider_fresh)

    # An item with no readable date is about to be dropped by the age floor
    # below, having already been marked seen, so it can never return. Report
    # it here, between the baseline suppression and the floor, because that is
    # the exact population the floor is about to lose.
    undated = undated_items(fresh + insider_fresh)
    if undated:
        _ops_notice(undated_notice(undated))
    elif fresh or insider_fresh:
        print(f"  dates: all {len(fresh) + len(insider_fresh)} new item(s) "
              f"carried a readable date.")

    # Age floor first: old filings are already marked seen, and are dropped
    # here regardless of how many there are. One `now` for both lists, set
    # above, so a slow run cannot put two items either side of a moving
    # boundary.
    fresh_recent = [i for i in fresh if within_age(i, now)]
    insider_recent = [i for i in insider_fresh if within_age(i, now)]
    aged = (len(fresh) - len(fresh_recent)) + (len(insider_fresh) - len(insider_recent))
    if aged:
        print(f"{aged} item(s) older than {MAX_AGE_DAYS}d — recorded, not posted.")

    candidates = [i for i in fresh_recent if passes_keywords(i)]
    candidates.sort(key=lambda i: i.get("published") or 0, reverse=True)
    candidates = candidates[: MAX_POSTS_PER_RUN * 2]

    to_post = []
    dropped = []
    unread = []
    for n, item in enumerate(candidates):
        if len(to_post) >= MAX_POSTS_PER_RUN:
            # Untried rather than rejected, and lost in exactly the same way:
            # these are already in `seen`. Recorded for the same reason as
            # every other drop below.
            dropped.extend(
                (rest, f"not tried, {MAX_POSTS_PER_RUN}-post cap reached")
                for rest in candidates[n:])
            break
        # BEFORE the exhibit filter, not inside it. These filings usually
        # arrive without a press release, so running them through
        # carries_press_release() first would defeat the whole change.
        if always_post_items(item):
            # Posted either way. The amber flag is the narrower claim that the
            # company did not announce it, so it is computed rather than
            # assumed. See posts_unannounced.
            item["unannounced"] = posts_unannounced(item)
        elif str(item.get("form", "")).startswith(PROXY_FORMS):
            # A proxy posts only if it proposes raising the share ceiling.
            # keep_proxy fetches the body, so it sits last among these arms
            # and after every filter above it.
            verdict = keep_proxy(item)
            if verdict is None:
                unread.append(item)
                continue
            if not verdict:
                dropped.append((item, "proxy proposes no share-ceiling increase"))
                continue
        elif PRESS_RELEASE_EXHIBIT_ONLY and item.get("form") in EXHIBIT_CHECK_FORMS:
            if not carries_press_release(item["form"], item.get("items", "")):
                dropped.append((item, "no press-release item code"))
                continue
        to_post.append(item)

    n_unannounced = sum(1 for i in to_post if i.get("unannounced"))
    print(f"{len(candidates)} candidate(s) checked, {len(to_post)} to post"
          + (f" ({n_unannounced} unannounced material filing(s))"
             if n_unannounced else "") + ".")

    # A DROPPED CANDIDATE IS GONE FOR GOOD, because items are marked seen
    # before any of the filters above run. Until 2026-09-09 this printed
    # nothing: a Sphere 3D Item 1.01 was dropped on 2026-09-08 and the entire
    # record of it was "1 candidate(s) checked, 0 to post". Establishing which
    # company it had been took an hour of diffing per-company filing counts
    # between two runs, and the answer was not recoverable from any single log.
    # One line per drop is the difference between a question and an
    # archaeology exercise.
    if dropped:
        print(f"  {len(dropped)} candidate(s) dropped and already marked seen, "
              f"so they will not be offered again:")
        for item, why in dropped[:10]:
            print(f"    {item.get('source') or '?'} "
                  f"{item.get('form') or '?'} "
                  f"[{item.get('items') or 'no item codes'}] {why}")
        if len(dropped) > 10:
            print(f"    ...and {len(dropped) - 10} more")

    if unread:
        print(f"  {len(unread)} proxy statement(s) COULD NOT BE READ, so "
              f"whether they raise the share ceiling is unknown. Left out of "
              f"state; the next run retries until they are {MAX_AGE_DAYS}d "
              f"old:")
        for item in unread:
            print(f"    {item.get('source') or '?'} {item.get('link') or ''}")

    # Ahead of BOTH output paths, so a dry run shows the title a live run
    # would post. The enrichment fetches, so it is deliberately last: every
    # filter that could drop these items has already run.
    insider_recent.sort(key=lambda i: i.get("published") or 0, reverse=True)
    enrich_144(insider_recent[:MAX_INSIDER_POSTS_PER_RUN])

    if DRY_RUN:
        for item in to_post:
            tag = "unannounced" if item.get("unannounced") else "press"
            print(f"  [{tag:<11}] {item['source']} — {item['title'][:60]}")
        for item in sorted(insider_recent,
                           key=lambda i: i.get("published") or 0,
                           reverse=True)[:MAX_INSIDER_POSTS_PER_RUN]:
            print(f"  [insider] {item['source']} — {item['title'][:60]}")
        n_ins = min(len(insider_recent), MAX_INSIDER_POSTS_PER_RUN)
        print(f"\nDry run: would post {len(to_post)} press "
              f"and {n_ins} insider item(s). State not saved.")
        return
    sent, failed, unconfirmed = send_batch(to_post, WEBHOOK_URL)
    print(f"Posted {sent} press item(s).")

    # Insider channel: no exhibit check, separate cap, separate webhook.
    if insider_recent:
        insider_recent.sort(key=lambda i: i.get("published") or 0, reverse=True)
        batch = insider_recent[:MAX_INSIDER_POSTS_PER_RUN]
        over_cap = insider_recent[MAX_INSIDER_POSTS_PER_RUN:]
        sent_i, failed_i, unconfirmed_i = send_batch(
            batch, INSIDER_WEBHOOK_URL, color=0xD29922)
        sent += sent_i
        failed += failed_i
        unconfirmed += unconfirmed_i
        print(f"Posted {sent_i} insider item(s).")

        # THE DISCARD IS DELIBERATE, THE SILENCE WAS NOT. Everything beyond the
        # cap was marked seen up front and is never posted, which
        # docs/press-monitor.md states as design: a backlog must not queue up
        # and drip into the channel for hours. That is not in question here.
        #
        # What was wrong is that until 2026-09-10 the only line this block
        # printed was "Posted 25 insider item(s)." and the true count appeared
        # NOWHERE in the run. It could not even be reconstructed: the earlier
        # "N new insider" figure is taken before the age floor, and the
        # age-floor line merges press and insider into a single number. So an
        # operator could not tell a 25-item day from a 60-item day, and the 35
        # that went are unrecoverable.
        #
        # The press channel eighty lines above has logged its own cap overflow
        # since the 2026-09-09 commit; this is the half of that change which
        # was not carried across. The trigger is measured rather than imagined:
        # roughly 18 insider filings on this roster share a single filing date,
        # CRWV alone contributed 83 of 160 in one 30-day window, and a grant
        # date or a lock-up expiry files one Form 4 per insider on one day.
        if over_cap:
            print(f"  {len(over_cap)} insider item(s) beyond the "
                  f"{MAX_INSIDER_POSTS_PER_RUN}-post cap, marked seen and not "
                  f"posted. Deliberate, and they do not return:")
            for item in over_cap[:10]:
                print(f"    {item.get('source') or '?'} "
                      f"{item.get('form') or '?'} "
                      f"{(item.get('title') or '')[:44]}")
            if len(over_cap) > 10:
                print(f"    ...and {len(over_cap) - 10} more")

    # Un-mark anything that failed to post so the next run tries again.
    # Without this, a rate-limited item is lost permanently. A proxy that could
    # not be read goes back the same way. An UNCONFIRMED post does not: it may
    # be in the channel already, so ops is asked to look instead.
    if failed or unread:
        # With its twins, or the retry would be refused as already seen.
        lost = {u for i in failed + unread
                for u in (i["uid"], *i.get("twins", ()))}
        state["seen"] = [u for u in state["seen"] if u not in lost]
    if failed:
        print(f"{len(failed)} item(s) failed to post; will retry next run.")
    if unconfirmed:
        print(f"{len(unconfirmed)} item(s) sent without an answer from "
              f"Discord; not retried.")

    save_state(state, len(all_items))

    # After the save, so nothing here can cost the record of what went out.
    if report_unsent(state, failed, unconfirmed):
        save_state(state, len(all_items))
    if not sent and (failed or unconfirmed):
        print("DISCORD CONFIRMED NO POST. State is saved, and the lines above "
              "say what is retried; marking the run failed.", file=sys.stderr)
        sys.exit(EXIT_NOTHING_SENT)


if __name__ == "__main__":
    main()
