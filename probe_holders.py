#!/usr/bin/env python3
"""
Probe: can holder concentration be backfilled from EDGAR Schedule 13D/G?

TEMPORARY. Posts nothing, writes nothing, decides nothing. It answers four
questions in order, because each one bounds the next:

  inventory   how many 13D/G filings exist per company, both spellings, split
              initial vs amendment. Decides whether this is a small table or a
              different component entirely.
  structured  does primary_doc.xml carry reporting person, aggregate amount,
              percent of class and CUSIP as ELEMENTS rather than prose — and
              is the XML changeover the same date as the form-string
              changeover of 2024-12-16? They may not be.
  legacy      is the pre-changeover HTML parseable? A clean negative bounds
              any component to the structured era rather than leaving the
              question open.
  timeline    THE ONE THAT DECIDES IT. Reconstruct above-5% holders over time.
              If every company sits at the same three institutions forever,
              the component reports a constant and there is nothing to build.

    HOLDERS_PHASE=inventory python -u probe_holders.py
    HOLDERS_PHASE=structured HOLDERS_TICKERS=DRK,MARA python -u probe_holders.py

Needs SEC_USER_AGENT. Run it through the workflow.

A CENSUS OVER A TAG LIST IS ONLY AS GOOD AS THE TAG LIST, AND IT FAILS AS A
PLAUSIBLE NUMBER RATHER THAN AS AN ERROR.

The census phase reported "group filings: 233 (100%)" and "310 distinct
reporting persons". Both were wrong. It took the first element anywhere in the
document whose tag was in a candidate list, and `personName` under
`coverPageHeader/authorizedPersons/notificationInfo` precedes the reporting
persons in document order — so every filing was credited to its notification
contact, the filing agent's clerk.

Nothing errored. Both numbers were the right order of magnitude and would have
been reported as findings. What caught it was a single visibly wrong name:
DRK's July 13D read "Joshua Kilgore" where the filer is Endeavor Blockchain,
LLC. **Without that name being recognisable, the contamination was invisible.**

So: when a census counts occurrences of a tag, check that the tag it found is
the tag it meant, on a case whose answer is known independently. A count over
the wrong element looks exactly like a count over the right one.

WHAT THIS PROBE MUST NOT CONCLUDE
Two things are known before it starts and no output here can overturn them:

  * A 13D/G reports a HOLDER'S position, not a company's ownership structure.
    Anyone below 5% never files, so any concentration figure built from these
    has a floor and is not an institutional total.
  * A stale 13G is not a departure. A holder dropping below 5% files a final
    amendment; a holder who simply stops filing may still hold. That is the
    young-versus-failed distinction again, and it decides whether a component
    could report a holder LEAVING at all.
"""

import json
import os
import statistics
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime

import watchlist

UA = os.environ.get("SEC_USER_AGENT", "").strip()
if not UA:
    raise SystemExit("SEC_USER_AGENT is not set.")

PHASE = os.environ.get("HOLDERS_PHASE", "inventory").strip()
ONLY = [t.strip().upper() for t in
        os.environ.get("HOLDERS_TICKERS", "").split(",") if t.strip()]

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
OLDER = "https://data.sec.gov/submissions/{name}"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{nodash}/{doc}"

# Both spellings. "SCHEDULE 13D" does not start with "SC 13D" — the fourth
# character is H, not a space — which is how 117 filings went silently
# unmatched for eight months. See press_monitor.FORM_TYPES.
FAMILIES = ("SC 13D", "SC 13G", "SCHEDULE 13D", "SCHEDULE 13G")

# Never a silent cap.
MAX_DOCS = int(os.environ.get("HOLDERS_MAX_DOCS", "400"))
GAP = 0.12


def fetch(url, as_json=True):
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept-Encoding": "gzip, deflate"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        enc = r.headers.get("Content-Encoding")
    if enc == "gzip":
        import gzip
        raw = gzip.decompress(raw)
    return json.loads(raw) if as_json else raw.decode("utf-8", "replace")


def all_filings(cik):
    """Every filing on the index, recent page plus older files."""
    data = fetch(SUBMISSIONS.format(cik=cik))
    rows = []

    def add(block):
        forms = block.get("form") or []
        for i, form in enumerate(forms):
            def at(k):
                seq = block.get(k) or []
                return seq[i] if i < len(seq) else ""
            rows.append({"form": form, "filed": at("filingDate"),
                         "accession": at("accessionNumber"),
                         "doc": at("primaryDocument"),
                         "desc": at("primaryDocDescription")})

    add((data.get("filings") or {}).get("recent") or {})
    for extra in (data.get("filings") or {}).get("files") or []:
        time.sleep(GAP)
        add(fetch(OLDER.format(name=extra["name"])))
    return rows, data.get("name")


def is_13x(form):
    return any(form.startswith(f) for f in FAMILIES)


def family(form):
    for f in FAMILIES:
        if form.startswith(f):
            return f
    return None


# EDGAR's `primaryDocument` for a structured 13D/G is
# `xslSCHEDULE_13D_X02/primary_doc.xml` — the XSL-RENDERED HTML VIEW, not the
# XML. Fetching it returns HTML and ElementTree dies on the first unclosed tag,
# which reads exactly like "the filing is not structured after all". The raw
# document sits in the same accession directory with the stylesheet segment
# removed.
XSL_SEGMENT = re.compile(r"^xsl[A-Z0-9_]+/", re.I)


def raw_xml_path(doc):
    return XSL_SEGMENT.sub("", doc)


def roster():
    ciks = watchlist.ciks()
    return {t: v for t, v in ciks.items() if not ONLY or t in ONLY}


# ------------------------------------------------------------- INVENTORY ----


def phase_inventory():
    print("=" * 78)
    print("INVENTORY — 13D/G across full EDGAR history, both spellings")
    print("=" * 78)
    print(f"{'':6}{'13D':>5}{'13D/A':>7}{'13G':>5}{'13G/A':>7}{'total':>7}"
          f"{'initial':>9}   {'earliest':<12}{'newest':<12} legacy->structured")
    grand = Counter()
    per_company = {}
    changeover = {}
    for ticker, (cik, _name) in sorted(roster().items()):
        try:
            rows, _entity = all_filings(cik)
        except Exception as e:                                  # noqa: BLE001
            print(f"{ticker:<6} FAILED {type(e).__name__}")
            continue
        hits = [r for r in rows if is_13x(r["form"])]
        per_company[ticker] = hits
        c = Counter()
        for r in hits:
            fam = family(r["form"])
            amend = r["form"].endswith("/A")
            key = ("13D" if "13D" in fam else "13G") + ("/A" if amend else "")
            c[key] += 1
            grand[key] += 1
        dates = sorted(r["filed"] for r in hits if r["filed"])
        # The form-string changeover, measured per company rather than assumed:
        # the oldest SCHEDULE-spelling filing against the newest SC-spelling one.
        old = [r["filed"] for r in hits if family(r["form"]).startswith("SC ")]
        new = [r["filed"] for r in hits
               if family(r["form"]).startswith("SCHEDULE")]
        span = ""
        if old and new:
            span = f"{max(old)} -> {min(new)}"
            changeover[ticker] = (max(old), min(new))
        elif new:
            span = f"structured only, from {min(new)}"
        elif old:
            span = "legacy only"
        initial = c["13D"] + c["13G"]
        print(f"{ticker:<6}{c['13D']:>5}{c['13D/A']:>7}{c['13G']:>5}"
              f"{c['13G/A']:>7}{sum(c.values()):>7}{initial:>9}   "
              f"{(dates[0] if dates else '-'):<12}"
              f"{(dates[-1] if dates else '-'):<12}{span}")

    total = sum(grand.values())
    initial = grand["13D"] + grand["13G"]
    print()
    print(f"  {total} filings across {len(per_company)} companies — "
          f"{initial} initial, {total - initial} amendments "
          f"({(total - initial) / total * 100:.0f}% amendments)"
          if total else "  no filings")
    print(f"  13D {grand['13D']} + {grand['13D/A']} amendments · "
          f"13G {grand['13G']} + {grand['13G/A']} amendments")
    if changeover:
        lastold = max(v[0] for v in changeover.values())
        firstnew = min(v[1] for v in changeover.values())
        print(f"\n  FORM-STRING CHANGEOVER, measured: newest 'SC 13x' anywhere "
              f"is {lastold}, oldest 'SCHEDULE 13x' anywhere is {firstnew}")

    by_year = Counter()
    for hits in per_company.values():
        for r in hits:
            if r["filed"]:
                by_year[r["filed"][:4]] += 1
    print("\n  by year: " + "  ".join(f"{y} {n}"
                                      for y, n in sorted(by_year.items())))
    return per_company


# ------------------------------------------------------------ STRUCTURED ----


def dump_tree(elem, path="", out=None, depth=0):
    out = out if out is not None else []
    tag = elem.tag.split("}")[-1]
    here = f"{path}/{tag}"
    text = (elem.text or "").strip()
    if text:
        out.append((here, text[:80]))
    for child in elem:
        dump_tree(child, here, out, depth + 1)
    return out


def phase_structured():
    print("=" * 78)
    print("STRUCTURED ERA — does primary_doc.xml carry the fields?")
    print("=" * 78)
    fetched = 0
    first_xml = {}
    for ticker, (cik, _name) in sorted(roster().items()):
        rows, _ = all_filings(cik)
        hits = sorted((r for r in rows if is_13x(r["form"])),
                      key=lambda r: r["filed"])
        if not hits:
            continue
        print(f"\n--- {ticker} — {len(hits)} filings, "
              f"{sum(1 for h in hits if h['doc'].endswith('.xml'))} with an "
              f".xml primary document")
        # primaryDocument tells us the shape without a fetch.
        shapes = Counter(("xml" if r["doc"].endswith(".xml")
                          else "htm" if r["doc"] else "none") for r in hits)
        print(f"    primaryDocument shapes: {dict(shapes)}")
        xmls = [r for r in hits if r["doc"].endswith(".xml")]
        htms = [r for r in hits if not r["doc"].endswith(".xml")]
        if xmls:
            first_xml[ticker] = xmls[0]["filed"]
            print(f"    oldest .xml {xmls[0]['filed']} ({xmls[0]['form']})"
                  f"   newest .htm "
                  f"{max((h['filed'] for h in htms), default='-')}")
        if fetched >= MAX_DOCS or not xmls:
            continue
        sample = xmls[-1]
        url = ARCHIVE.format(cik=int(cik),
                             nodash=sample["accession"].replace("-", ""),
                             doc=raw_xml_path(sample["doc"]))
        try:
            raw = fetch(url, as_json=False)
            fetched += 1
        except Exception as e:                                  # noqa: BLE001
            print(f"    fetch failed: {type(e).__name__}")
            continue
        print(f"    sample {sample['form']} {sample['filed']} {url}")
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as e:
            print(f"    NOT XML: {e}")
            continue
        for path, text in dump_tree(root):
            print(f"      {path} = {text}")
        time.sleep(GAP)
    print(f"\n  oldest .xml primary document per company:")
    for t, d in sorted(first_xml.items(), key=lambda kv: kv[1]):
        print(f"    {t:<6} {d}")
    if first_xml:
        print(f"  earliest anywhere: {min(first_xml.values())}")
    print(f"\n  documents fetched: {fetched}"
          + (f" — HIT THE {MAX_DOCS} CEILING, sample is truncated"
             if fetched >= MAX_DOCS else ""))


# ---------------------------------------------------------------- LEGACY ----

PCT_PATTERNS = [
    r"PERCENT OF CLASS REPRESENTED BY AMOUNT IN ROW.{0,80}?([\d.]+)\s*%",
    r"Percent of [Cc]lass.{0,120}?([\d.]+)\s*%",
    r"([\d.]+)\s*%\s*of the (?:outstanding )?[Cc]ommon [Ss]tock",
]


def strip_html(doc):
    doc = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", doc)
    doc = re.sub(r"(?s)<[^>]+>", " ", doc)
    import html as _h
    return re.sub(r"\s+", " ", _h.unescape(doc)).strip()


def phase_legacy():
    print("=" * 78)
    print("LEGACY ERA — is the pre-changeover HTML parseable?")
    print("=" * 78)
    print("Expecting a negative. A clean one bounds any component to the")
    print("structured era instead of leaving the question open.\n")
    tried = 0
    parsed = 0
    for ticker, (cik, _name) in sorted(roster().items()):
        rows, _ = all_filings(cik)
        htms = sorted((r for r in rows if is_13x(r["form"])
                       and r["doc"] and not r["doc"].endswith(".xml")),
                      key=lambda r: r["filed"], reverse=True)
        for sample in htms[:2]:
            if tried >= MAX_DOCS:
                break
            url = ARCHIVE.format(cik=int(cik),
                                 nodash=sample["accession"].replace("-", ""),
                                 doc=sample["doc"])
            try:
                raw = fetch(url, as_json=False)
                tried += 1
            except Exception as e:                              # noqa: BLE001
                print(f"  {ticker} {sample['filed']}: fetch {type(e).__name__}")
                continue
            text = strip_html(raw)
            found = []
            for pat in PCT_PATTERNS:
                for m in re.finditer(pat, text, re.I):
                    found.append((pat[:34], m.group(1)))
            ok = "PARSED" if found else "no match"
            if found:
                parsed += 1
            print(f"  {ticker} {sample['form']:<14} {sample['filed']} "
                  f"{len(text) // 1000:>4}k chars  {ok}"
                  + (f"  {found[:4]}" if found else ""))
            if not found:
                idx = text.upper().find("PERCENT OF CLASS")
                if idx >= 0:
                    print(f"        ...{text[idx:idx + 200]}...")
                else:
                    print("        'PERCENT OF CLASS' does not appear at all")
            time.sleep(GAP)
    print(f"\n  {parsed}/{tried} legacy documents yielded a percent-of-class "
          f"by regex")


# -------------------------------------------------------------- TIMELINE ----

# Field names are not guessed — they are whatever the structured phase reports.
# These are probed in order and the one that hits is printed, the same shape
# regsho_volume.py uses for FINRA's shifting column names.
NAME_TAGS = ["reportingPersonName", "filerName", "name", "personName",
             "companyName", "rptOwnerName"]
PCT_TAGS = ["percentOfClass", "classPercent", "percentClass"]
AMT_TAGS = ["aggregateAmountOwned", "amountBeneficiallyOwned", "aggregateAmount"]
# Measured from a real filing, not guessed: the tag is
# issuerCusipNumber, nested under coverPageHeader/issuerInfo/issuerCusips.
CUSIP_TAGS = ["issuerCusipNumber", "issuerCUSIP", "cusip", "cusipNumber"]


def first_text(root, names):
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag in names and (el.text or "").strip():
            return tag, el.text.strip()
    return None, None


def all_text(root, names):
    out = []
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag in names and (el.text or "").strip():
            out.append(el.text.strip())
    return out


def phase_timeline():
    print("=" * 78)
    print("TIMELINE — does holder concentration actually move?")
    print("=" * 78)
    print("The question that decides whether there is anything to build. A")
    print("roster of three institutions that never change is a constant.\n")
    fetched = 0
    for ticker, (cik, _name) in sorted(roster().items()):
        rows, _ = all_filings(cik)
        xmls = sorted((r for r in rows if is_13x(r["form"])
                       and r["doc"].endswith(".xml")),
                      key=lambda r: r["filed"])
        if not xmls:
            print(f"\n--- {ticker}: no structured filings")
            continue
        print(f"\n--- {ticker}: {len(xmls)} structured filings "
              f"{xmls[0]['filed']} .. {xmls[-1]['filed']}")
        events = []
        for r in xmls:
            if fetched >= MAX_DOCS:
                print(f"    HIT THE {MAX_DOCS}-DOCUMENT CEILING — "
                      f"this company is truncated")
                break
            url = ARCHIVE.format(cik=int(cik),
                                 nodash=r["accession"].replace("-", ""),
                                 doc=raw_xml_path(r["doc"]))
            try:
                root = ET.fromstring(fetch(url, as_json=False))
                fetched += 1
            except Exception as e:                              # noqa: BLE001
                print(f"    {r['filed']} {r['form']}: {type(e).__name__}")
                continue
            _t, holder = first_text(root, NAME_TAGS)
            pcts = all_text(root, PCT_TAGS)
            amts = all_text(root, AMT_TAGS)
            _c, cusip = first_text(root, CUSIP_TAGS)
            events.append((r["filed"], r["form"], holder, pcts, amts, cusip))
            time.sleep(GAP)
        for filed, form, holder, pcts, amts, cusip in events:
            print(f"    {filed}  {form:<14} {str(holder)[:38]:<38} "
                  f"pct={','.join(pcts[:3]) or '-':<14} "
                  f"amt={','.join(amts[:2]) or '-':<22} cusip={cusip or '-'}")

        # Above-5% holders over time, from the filings themselves.
        latest = {}
        for filed, form, holder, pcts, _a, _c in events:
            if not holder:
                continue
            try:
                pct = max(float(p) for p in pcts) if pcts else None
            except ValueError:
                pct = None
            latest[holder] = (filed, pct, form)
        print(f"    distinct reporting persons: {len(latest)}")
        for holder, (filed, pct, form) in sorted(latest.items(),
                                                 key=lambda kv: kv[1][0]):
            print(f"      {holder[:46]:<46} last {filed} "
                  f"{('%.2f%%' % pct) if pct is not None else '   -  '} {form}")
    print(f"\n  documents fetched: {fetched}")


NUMERIC = re.compile(r"^[\d,]+(?:\.\d+)?%?$")


def phase_census():
    """How much of the structured era is actually MACHINE-READABLE?

    The elements exist. Their CONTENTS do not always: a meaningful minority of
    filings put prose into percentOfClass and aggregateAmountOwned — "The
    information required by this item is set forth above on the cover page" is
    the common one, and some carry a whole explanatory paragraph. Structured is
    not the same as clean, and the difference decides whether a component reads
    these or parses them.
    """
    print("=" * 78)
    print("CENSUS — of the structured era, how much parses?")
    print("=" * 78)
    print(f"{'':6}{'xml':>5}{'read':>6}{'pct ok':>8}{'prose':>7}{'group':>7}"
          f"   {'holders':>8}  span")
    fetched = 0
    totals = Counter()
    for ticker, (cik, _n) in sorted(roster().items()):
        rows, _ = all_filings(cik)
        xmls = sorted((r for r in rows if is_13x(r["form"])
                       and r["doc"].endswith(".xml")), key=lambda r: r["filed"])
        if not xmls:
            print(f"{ticker:<6}{0:>5}   —      —      —      —          —")
            continue
        ok = prose = group = 0
        holders, read = set(), 0
        for r in xmls:
            if fetched >= MAX_DOCS:
                break
            url = ARCHIVE.format(cik=int(cik),
                                 nodash=r["accession"].replace("-", ""),
                                 doc=raw_xml_path(r["doc"]))
            try:
                root = ET.fromstring(fetch(url, as_json=False))
                fetched += 1
                read += 1
            except Exception:                                   # noqa: BLE001
                continue
            names = all_text(root, NAME_TAGS)
            holders.update(names)
            if len(names) > 1:
                group += 1
            pcts = all_text(root, PCT_TAGS)
            if pcts and all(NUMERIC.match(p) for p in pcts):
                ok += 1
            elif pcts:
                prose += 1
            time.sleep(GAP)
        totals["xml"] += len(xmls)
        totals["read"] += read
        totals["ok"] += ok
        totals["prose"] += prose
        totals["group"] += group
        totals["holders"] += len(holders)
        print(f"{ticker:<6}{len(xmls):>5}{read:>6}{ok:>8}{prose:>7}{group:>7}"
              f"   {len(holders):>8}  {xmls[0]['filed']}..{xmls[-1]['filed']}")
    print()
    r = totals["read"] or 1
    print(f"  {totals['xml']} structured filings, {totals['read']} read")
    print(f"  percentOfClass fully numeric in {totals['ok']} "
          f"({totals['ok'] / r * 100:.0f}%), prose in {totals['prose']} "
          f"({totals['prose'] / r * 100:.0f}%)")
    print(f"  group filings (more than one reporting person): "
          f"{totals['group']} ({totals['group'] / r * 100:.0f}%)")
    print(f"  distinct reporting persons summed across companies: "
          f"{totals['holders']}")
    if fetched >= MAX_DOCS:
        print(f"  HIT THE {MAX_DOCS}-DOCUMENT CEILING — counts are truncated")


# --------------------------------------------------------------- QUESTIONS --

# THE SCHEMA, READ OFF THE TREE DUMP RATHER THAN GUESSED. Two parallel
# structures carry the same facts, and the census only read one of them:
#
#   /formData/reportingPersons/reportingPersonInfo/     repeats, one per person
#       reportingPersonName, reportingPersonCIK, percentOfClass,
#       aggregateAmountOwned, sole/shared voting/dispositive power
#
#   /formData/coverPageHeaderReportingPersonDetails/    repeats, one per person
#       reportingPersonName, classPercent,
#       reportingPersonBeneficiallyOwnedAggregateNumberOfShares
#
# The second IS the cover page. That matters for question 1: when
# percentOfClass carries prose, classPercent may still be numeric, and the
# fallback is then reading the right element rather than regexing the wrong
# one.
# THE TWO STRUCTURES ARE NOT ALTERNATIVES WITHIN A FILING — THEY ARE ONE PER
# FORM FAMILY, and reading only the first is the tag-list mistake a third time.
# Measured 2026-08-07 over 233 structured filings: every one carries blocks of
# exactly one kind and none of the other.
#
#   SCHEDULE 13D, 13D/A   ->  reportingPersons/reportingPersonInfo
#   SCHEDULE 13G, 13G/A   ->  coverPageHeaderReportingPersonDetails
#
# A pass reading only reportingPersonInfo found zero blocks in 156 of 233
# filings and duly reported "no prose percentOfClass anywhere" — an answer
# about two-thirds of nothing. The block-count histogram is printed for that
# reason: `0x156` is what exposed it, and a census that does not show its own
# denominator cannot.
RP_BLOCK = "reportingPersonInfo"
CP_BLOCK = "coverPageHeaderReportingPersonDetails"
# (name, percent, amount) field names, per variant.
VARIANTS = {
    RP_BLOCK: ("reportingPersonName", "percentOfClass", "aggregateAmountOwned"),
    CP_BLOCK: ("reportingPersonName", "classPercent",
               "reportingPersonBeneficiallyOwnedAggregateNumberOfShares"),
}


def person_blocks(root):
    """[(name, percent_raw, amount_raw, variant)] across both schemas."""
    out = []
    for block_name, (n_tag, p_tag, a_tag) in VARIANTS.items():
        for b in blocks(root, block_name):
            out.append((field(b, n_tag), field(b, p_tag), field(b, a_tag),
                        block_name))
    return out

NUMERIC = re.compile(r"^\s*-?[\d,]*\.?\d+\s*%?\s*$")
# Last resort only, and measured against the cover page rather than trusted.
PROSE_PCT = re.compile(r"([\d]{1,3}(?:\.\d+)?)\s*%")


def tag_of(el):
    return el.tag.split("}")[-1]


def blocks(root, name):
    return [el for el in root.iter() if tag_of(el) == name]


def field(block, *names):
    for el in block.iter():
        if tag_of(el) in names and (el.text or "").strip():
            return el.text.strip()
    return None


def as_number(text):
    if text is None:
        return None
    t = text.strip().rstrip("%").replace(",", "")
    try:
        return float(t)
    except ValueError:
        return None


def phase_questions():
    """Settle the three open questions, each measured rather than assumed."""
    print("=" * 78)
    print("THE THREE OPEN QUESTIONS")
    print("=" * 78)

    # (company, holder) -> [(filed, pct, form)]
    history = defaultdict(list)
    prose_cases = []
    missing = []
    per_filing = []
    fetched = 0

    for ticker, (cik, _name) in sorted(roster().items()):
        rows, _ = all_filings(cik)
        xmls = sorted((r for r in rows if is_13x(r["form"]) and r["doc"]),
                      key=lambda r: r["filed"])
        xmls = [r for r in xmls if r["doc"].endswith(".xml")]
        for r in xmls:
            if fetched >= MAX_DOCS:
                print(f"  HIT THE {MAX_DOCS}-DOCUMENT CEILING at {ticker}")
                break
            url = ARCHIVE.format(cik=int(cik),
                                 nodash=r["accession"].replace("-", ""),
                                 doc=raw_xml_path(r["doc"]))
            try:
                root = ET.fromstring(fetch(url, as_json=False))
                fetched += 1
            except Exception:                               # noqa: BLE001
                continue
            time.sleep(GAP)

            people = person_blocks(root)
            kinds = Counter(v for _n, _p, _a, v in people)
            per_filing.append((ticker, r["filed"], r["form"], len(people),
                               dict(kinds)))

            for name, pct_raw, _amt, variant in people:
                num = as_number(pct_raw) if pct_raw and NUMERIC.match(pct_raw)                     else None
                if name:
                    history[(ticker, name)].append((r["filed"], num, r["form"]))
                if pct_raw is not None and num is None:
                    m = PROSE_PCT.search(pct_raw)
                    prose_cases.append({
                        "ticker": ticker, "filed": r["filed"], "name": name,
                        "form": r["form"], "variant": variant,
                        "prose": " ".join(pct_raw.split())[:70],
                        "regex": float(m.group(1)) if m else None,
                    })
                if pct_raw is None and name:
                    missing.append((ticker, r["filed"], r["form"], variant))

    # ------------------------------------------------------------ Q1 -------
    print(chr(10) + "-" * 78)
    print("Q1  the prose rate — measured over BOTH schema variants")
    print("-" * 78)
    total_blocks = sum(p[3] for p in per_filing)
    print(f"  {total_blocks} reporting-person blocks across "
          f"{len(per_filing)} filings")
    print(f"  percent field absent entirely: {len(missing)}")
    print(f"  percent field non-numeric (prose): {len(prose_cases)} "
          f"({len(prose_cases) / total_blocks * 100:.1f}%)"
          if total_blocks else "")
    byvariant = Counter(c["variant"] for c in prose_cases)
    print(f"  by variant: {dict(byvariant) or 'none'}")
    got = [c for c in prose_cases if c["regex"] is not None]
    print(f"  a percentage recoverable from the prose by regex: {len(got)} "
          f"of {len(prose_cases)}")
    for c in prose_cases[:20]:
        print(f"    {c['ticker']:<6}{c['filed']}  {c['form']:<15}"
              f"regex={str(c['regex']):>6}  {str(c['name'])[:22]:<22} "
              f"{c['prose'][:40]}")
    if len(prose_cases) > 20:
        print(f"    ... and {len(prose_cases) - 20} more")

    # ------------------------------------------------------------ Q2 -------
    print("\n" + "-" * 78)
    print("Q2  group filings — the real rate, from the repeating block")
    print("-" * 78)
    multi = [p for p in per_filing if p[3] > 1]
    print(f"  {len(per_filing)} filings read")
    print(f"  more than one reportingPersonInfo block: {len(multi)} "
          f"({len(multi) / len(per_filing) * 100:.0f}%)"
          if per_filing else "")
    sizes = Counter(p[3] for p in per_filing)
    print(f"  blocks per filing: "
          + ", ".join(f"{n}x{c}" for n, c in sorted(sizes.items())))
    variants = Counter()
    for p in per_filing:
        for k, n in p[4].items():
            variants[k] += n
    print(f"  blocks by schema variant: {dict(variants)}")
    empty = [p for p in per_filing if p[3] == 0]
    print(f"  filings yielding NO person block under either schema: "
          f"{len(empty)}" + (f"  {[(e[0], e[1], e[2]) for e in empty[:4]]}"
                             if empty else ""))
    people = {k[1] for k in history}
    print(f"  distinct reporting persons, deduplicated by name: {len(people)}")
    print(f"  distinct (company, holder) pairs: {len(history)}")
    for probe in ("Citadel", "Susquehanna", "Vanguard", "FMR", "Endeavor",
                  "Armistice", "BlackRock"):
        hits = sorted({n for n in people if probe.lower() in n.lower()})
        if hits:
            print(f"    {probe}: {len(hits)} entity name(s)")
            for h in hits:
                print(f"      {h}")

    # ------------------------------------------------------------ Q3 -------
    print("\n" + "-" * 78)
    print("Q3  ageing a holder out — is there a threshold at all?")
    print("-" * 78)
    gaps = []
    explicit_exit, still, lapsed = [], [], []
    newest = max((d for v in history.values() for d, _p, _f in v), default="")
    for (ticker, name), rec in history.items():
        rec.sort()
        for a, b in zip(rec, rec[1:]):
            d0 = date.fromisoformat(a[0])
            d1 = date.fromisoformat(b[0])
            gaps.append((d1 - d0).days)
        last_date, last_pct, _form = rec[-1]
        age = (date.fromisoformat(newest) - date.fromisoformat(last_date)).days
        if last_pct is not None and last_pct == 0:
            explicit_exit.append((ticker, name, last_date))
        elif age <= 200:
            still.append((ticker, name, age, len(rec)))
        else:
            lapsed.append((ticker, name, age, len(rec)))
    if gaps:
        gaps.sort()
        med = statistics.median(gaps)
        print(f"  {len(gaps)} consecutive-filing gaps across "
              f"{len(history)} (company, holder) pairs")
        print(f"  percentiles  p10 {gaps[len(gaps)//10]}d  p50 {med:.0f}d  "
              f"p90 {gaps[len(gaps)*9//10]}d  max {gaps[-1]}d")
        print(f"  calibrate_staleness formula, max(6 x median, 60): "
              f"{max(6 * med, 60):.0f} days")
    print(f"\n  EXPLICIT EXITS — a final filing reporting 0%: "
          f"{len(explicit_exit)}")
    for t, n, d in explicit_exit[:10]:
        print(f"    {t:<6} {d}  {n[:50]}")
    print(f"\n  holders whose last filing is <=200 days old: {len(still)}")
    print(f"  holders silent longer than that: {len(lapsed)}")
    print("\n  THE SEPARATION TEST — median own-gap of each group. If these")
    print("  overlap, no threshold distinguishes gone from quiet.")
    for label, group in (("still filing", still), ("silent", lapsed)):
        owngaps = []
        for t, n, _age, _cnt in group:
            rec = sorted(history[(t, n)])
            g = [(date.fromisoformat(b[0]) - date.fromisoformat(a[0])).days
                 for a, b in zip(rec, rec[1:])]
            if g:
                owngaps.append(statistics.median(g))
        if owngaps:
            owngaps.sort()
            print(f"    {label:<14} n={len(owngaps):<4} "
                  f"median own-gap p10 {owngaps[len(owngaps)//10]:.0f}d  "
                  f"p50 {statistics.median(owngaps):.0f}d  "
                  f"p90 {owngaps[len(owngaps)*9//10]:.0f}d")
        else:
            print(f"    {label:<14} no holder with two or more filings")
    singles = sum(1 for v in history.values() if len(v) == 1)
    print(f"\n  holders with a SINGLE filing and no gap to measure: "
          f"{singles} of {len(history)}")
    print(f"  documents fetched: {fetched}")


SUFFIXES = {"LLC", "LP", "INC", "INC.", "LTD", "LTD.", "CORP", "CORP.", "CO",
            "PLC", "SA", "SARL", "AG", "NV", "BV", "PTE", "GMBH", "LLP",
            "L.P.", "L.L.C.", "S.A.", "GROUP", "HOLDINGS", "HOLDING",
            "COMPANY", "THE", "&", "DE", "C.V."}


def name_stem(name):
    """First meaningful token. A HYPOTHESIS about grouping, never the answer."""
    words = re.sub(r"[^\w\s&.]", " ", name.upper()).split()
    for w in words:
        if w not in SUFFIXES and len(w) > 2:
            return w
    return words[0] if words else name.upper()


def phase_groups():
    """Bound the filer-group overstatement, and date each structured era.

    THE NAME IS THE HYPOTHESIS; CO-FILING IS THE EVIDENCE. Two entities that
    appear as reporting persons on the SAME filing are one filer group — that
    is what a group filing is. Two unrelated firms sharing a word never
    co-file. So the same discriminator that separated a rename from a
    collision, and a placeholder from a second security, settles this too:
    look at whether they occur together, not at whether they look alike.

    Name-stem matching alone would merge two unrelated firms sharing a word,
    silently, which is the alias-collision shape watchlist.validate() exists to
    catch.
    """
    print("=" * 78)
    print("GROUPS AND ERA STARTS")
    print("=" * 78)
    cofile = defaultdict(set)     # name -> names it has ever co-filed with
    names = set()
    era = {}
    fetched = 0

    for ticker, (cik, _name) in sorted(roster().items()):
        rows, _ = all_filings(cik)
        xmls = sorted((r for r in rows if is_13x(r["form"])
                       and r["doc"].endswith(".xml")),
                      key=lambda r: r["filed"])
        if xmls:
            era[ticker] = (xmls[0]["filed"], xmls[-1]["filed"], len(xmls))
        for r in xmls:
            if fetched >= MAX_DOCS:
                break
            url = ARCHIVE.format(cik=int(cik),
                                 nodash=r["accession"].replace("-", ""),
                                 doc=raw_xml_path(r["doc"]))
            try:
                root = ET.fromstring(fetch(url, as_json=False))
                fetched += 1
            except Exception:                                   # noqa: BLE001
                continue
            time.sleep(GAP)
            here = {n for n, _p, _a, _v in person_blocks(root) if n}
            names |= here
            for n in here:
                cofile[n] |= (here - {n})

    # Connected components over the co-filing graph.
    seen, components = set(), []
    for n in sorted(names):
        if n in seen:
            continue
        stack, comp = [n], set()
        while stack:
            cur = stack.pop()
            if cur in comp:
                continue
            comp.add(cur)
            stack.extend(cofile[cur] - comp)
        seen |= comp
        components.append(sorted(comp))

    multi = [c for c in components if len(c) > 1]
    print(f"\n  {len(names)} distinct reporting-person names")
    print(f"  {len(components)} filer groups by CO-FILING "
          f"({len(multi)} of them with more than one name)")
    print(f"  names inside a multi-name group: "
          f"{sum(len(c) for c in multi)} "
          f"({sum(len(c) for c in multi) / len(names) * 100:.0f}%)")
    print(f"\n  the multi-name groups, largest first:")
    for c in sorted(multi, key=len, reverse=True):
        print(f"    [{len(c)}] {c[0]}")
        for n in c[1:]:
            print(f"        {n}")

    # Where would a name-stem rule disagree?
    print(f"\n  WHERE A NAME-STEM RULE WOULD DISAGREE WITH CO-FILING")
    by_stem = defaultdict(set)
    for n in names:
        by_stem[name_stem(n)].add(n)
    comp_of = {n: i for i, c in enumerate(components) for n in c}
    wrong_merge, missed = [], []
    for stem, group in sorted(by_stem.items()):
        if len(group) < 2:
            continue
        comps = {comp_of[n] for n in group}
        if len(comps) > 1:
            wrong_merge.append((stem, sorted(group)))
    for c in multi:
        if len({name_stem(n) for n in c}) > 1:
            missed.append(c)
    print(f"    stems that would MERGE entities which never co-file: "
          f"{len(wrong_merge)}")
    for stem, group in wrong_merge:
        print(f"      {stem}: {group}")
    print(f"    co-filing groups a stem rule would MISS: {len(missed)}")
    for c in missed:
        print(f"      {c}")

    print(f"\n  STRUCTURED ERA PER COMPANY")
    print(f"    {'':6}{'first':<12}{'last':<12}{'filings':>8}  months")
    today = date.fromisoformat(max(v[1] for v in era.values()))
    for t in sorted(era, key=lambda k: era[k][0]):
        first, last, n = era[t]
        months = (today - date.fromisoformat(first)).days / 30.44
        print(f"    {t:<6}{first:<12}{last:<12}{n:>8}  {months:5.1f}")
    for t in sorted(set(roster()) - set(era)):
        print(f"    {t:<6}{'—':<12}{'—':<12}{0:>8}   none")
    print(f"\n  documents fetched: {fetched}")


# EDGAR writes this one as US MM/DD/YYYY, not ISO — unlike filingDate in the
# submissions payload, which is ISO. A parser that assumes one format across a
# payload that mixes both reports "unparseable" for a field that is perfectly
# populated, which is what the first pass of this measurement did for all 76
# 13D filings.
def parse_event_date(raw):
    text = (raw or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def phase_eventdate():
    """Is coverPageHeader/dateOfEvent usable as the basis for a latency claim?

    THE WHOLE LATENCY DESIGN RESTS ON THIS FIELD, and four artefacts in this
    probe already came from a field being assumed present rather than measured.
    So: fill rate, split by form family, and — the part that matters — what it
    contains when it is present but useless.

    Three ways it can be present and still defeat the design, none of which
    fails loudly:

      empty        an empty or whitespace element
      placeholder  a sentinel like 1900-01-01 that parses fine
      == filed     equal to the filing date, which makes every lag zero and
                   reads as "disclosed the same day" for every filing
    """
    print("=" * 78)
    print("dateOfEvent — fill rate and usability")
    print("=" * 78)
    rows = []
    fetched = 0
    for ticker, (cik, _name) in sorted(roster().items()):
        subs, _ = all_filings(cik)
        xmls = sorted((r for r in subs if is_13x(r["form"])
                       and r["doc"].endswith(".xml")),
                      key=lambda r: r["filed"])
        for r in xmls:
            if fetched >= MAX_DOCS:
                break
            url = ARCHIVE.format(cik=int(cik),
                                 nodash=r["accession"].replace("-", ""),
                                 doc=raw_xml_path(r["doc"]))
            try:
                root = ET.fromstring(fetch(url, as_json=False))
                fetched += 1
            except Exception:                                   # noqa: BLE001
                continue
            time.sleep(GAP)
            raw = None
            for el in root.iter():
                # 13D's tag, then 13G's. Reading only the first is how this
                # once reported the date absent from every 13G.
                if tag_of(el) in ("dateOfEvent",
                                  "eventDateRequiresFilingThisStatement"):
                    raw = el.text
                    break
            rows.append((ticker, r["filed"], r["form"], raw))

    fam = lambda f: "13D" if "13D" in f else "13G"              # noqa: E731
    buckets = defaultdict(Counter)
    lags = defaultdict(list)
    oddities = []
    for ticker, filed, form, raw in rows:
        k = fam(form)
        if raw is None:
            buckets[k]["absent"] += 1
            oddities.append((ticker, filed, form, "ABSENT", raw))
            continue
        if not raw.strip():
            buckets[k]["empty"] += 1
            oddities.append((ticker, filed, form, "EMPTY", repr(raw)))
            continue
        ev = parse_event_date(raw)
        if ev is None:
            buckets[k]["unparseable"] += 1
            oddities.append((ticker, filed, form, "UNPARSEABLE", raw))
            continue
        fd = date.fromisoformat(filed)
        lag = (fd - ev).days
        if ev.year < 2000:
            buckets[k]["placeholder"] += 1
            oddities.append((ticker, filed, form, "PLACEHOLDER", raw))
        elif lag < 0:
            buckets[k]["future"] += 1
            oddities.append((ticker, filed, form, f"AFTER FILING {lag}d", raw))
        elif lag == 0:
            buckets[k]["same day"] += 1
            lags[k].append(lag)
        else:
            buckets[k]["usable"] += 1
            lags[k].append(lag)

    total = len(rows)
    print(f"\n  {total} structured filings read\n")
    print(f"  {'':14}{'13D':>8}{'13G':>8}{'both':>8}")
    keys = ["usable", "same day", "absent", "empty", "unparseable",
            "placeholder", "future"]
    for k in keys:
        d, g = buckets["13D"][k], buckets["13G"][k]
        if d or g:
            print(f"  {k:<14}{d:>8}{g:>8}{d + g:>8}")
    good = sum(buckets[f][k] for f in ("13D", "13G")
               for k in ("usable", "same day"))
    print(f"\n  usable for a lag: {good}/{total} "
          f"({good / total * 100:.1f}%)" if total else "")

    for k in ("13D", "13G"):
        v = sorted(lags[k])
        if not v:
            continue
        print(f"\n  {k} lag, filed minus event, in days")
        print(f"    n={len(v)}  min {v[0]}  p10 {v[len(v)//10]}  "
              f"p50 {statistics.median(v):.0f}  p90 {v[len(v)*9//10]}  "
              f"max {v[-1]}")
        print(f"    zero-day: {sum(1 for x in v if x == 0)}  "
              f"within 5d: {sum(1 for x in v if x <= 5)}  "
              f"over 45d: {sum(1 for x in v if x > 45)}")
    if lags["13D"] and lags["13G"]:
        print(f"\n  THE DESIGN'S PREMISE — 13D prompt, 13G scheduled:")
        print(f"    13D median {statistics.median(lags['13D']):.0f}d "
              f"against 13G median {statistics.median(lags['13G']):.0f}d")

    if oddities:
        print(f"\n  UNUSABLE OR SUSPICIOUS — {len(oddities)}")
        for t, f, form, why, raw in oddities[:20]:
            print(f"    {t:<6}{f}  {form:<15}{why:<18}{str(raw)[:24]}")
        if len(oddities) > 20:
            print(f"    ... and {len(oddities) - 20} more")
    print(f"\n  documents fetched: {fetched}")


# -------------------------------------------------------------- SUBJECTS ----


def indexed(cik):
    """(rows, older_pages, ragged): every filing, its page and file number.

    A local variant of all_filings() rather than a change to it, for two
    reasons. It keeps `fileNumber`, which nothing in this repo reads today and
    which this phase exists to evaluate as a zero-fetch discriminator. And it
    records WHICH page each row arrived on, so "how much sits outside the
    recent window" is answered in the same pass rather than by a second sweep.

    It also counts RAGGED PARALLEL ARRAYS. EDGAR's submissions payload is
    column-oriented, and holder_events.filings_for() guards the index with
    `seq[i] if i < len(seq) else ""`, a guard that turns a short column into
    an empty string rather than an error. An empty filingDate poisons the era
    floor through min(), an empty primaryDocument builds an archive URL ending
    in a slash, and an empty accession is recorded as seen. Nothing has ever
    measured whether the columns are ever short, so this counts it.
    """
    data = fetch(SUBMISSIONS.format(cik=cik))
    rows, ragged = [], Counter()

    def add(block, page):
        forms = block.get("form") or []
        n = len(forms)
        for key in ("filingDate", "accessionNumber", "primaryDocument",
                    "fileNumber"):
            seq = block.get(key) or []
            if len(seq) != n:
                ragged[f"{key}: {len(seq)} against {n} forms on {page}"] += 1
        for i, form in enumerate(forms):
            def at(k):
                seq = block.get(k) or []
                return seq[i] if i < len(seq) else ""
            rows.append({"form": form, "filed": at("filingDate"),
                         "accession": at("accessionNumber"),
                         "doc": at("primaryDocument"),
                         "file_no": at("fileNumber"), "page": page})

    add((data.get("filings") or {}).get("recent") or {}, "recent")
    older = (data.get("filings") or {}).get("files") or []
    for extra in older:
        time.sleep(GAP)
        add(fetch(OLDER.format(name=extra["name"])), extra["name"])
    return rows, older, ragged


def tagged_paths(root, wanted_lower):
    """[(path, exact_tag, value)] for every element whose tag lowercases to it.

    RETURNS THE ANCESTOR PATH ON PURPOSE. This probe's own header records what
    a bare whole-tree tag scan cost last time: `personName` under
    authorizedPersons precedes the reporting persons in document order, so
    every filing was credited to the filing agent's clerk and reported two
    plausible numbers with no error. A tag name is not evidence about where the
    value came from. The path is.

    It also returns the EXACT spelling rather than the one asked for, because
    tag_of() is case sensitive and the two form families are not known to agree
    on the case of this field.
    """
    parent = {child: p for p in root.iter() for child in p}
    out = []
    for el in root.iter():
        tag = tag_of(el)
        if tag.lower() != wanted_lower:
            continue
        chain, cur = [], el
        while cur is not None:
            chain.append(tag_of(cur))
            cur = parent.get(cur)
        out.append(("/".join(reversed(chain)), tag, (el.text or "").strip()))
    return out


def as_cik(text):
    """CIKs are compared as integers, never as strings.

    watchlist pins them zero-padded to ten and EDGAR writes them both ways in
    the same payload. A string comparison would report every filing as a
    mismatch, which is a wrong answer that looks like a dramatic finding.
    """
    raw = str(text or "").strip()
    if not raw:
        # NOT ZERO. An empty element is "this filing does not say", and
        # int("") via a lstrip fallback yields 0, which compares unequal to
        # every roster CIK and would report the whole corpus as mismatched.
        # A wrong answer that looks like a dramatic finding is the one this
        # probe's own header warns about.
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def subject_cik(hits):
    """The first issuer CIK that actually carries a value, as an int.

    An element can be present and empty, which is a different fact from being
    absent, and neither is a CIK. Both return None here and the caller counts
    them together as "cannot determine", which is the branch whose policy the
    fix turns on.
    """
    for _path, _tag, val in hits or []:
        got = as_cik(val)
        if got is not None:
            return got
    return None


def phase_subjects():
    """WHICH COMPANY IS A 13D/G ACTUALLY ABOUT?

    holder_events labels every filing with the ticker of the roster loop it was
    read under and never reads the subject. EDGAR lists a Schedule 13D/G under
    every reporting person's CIK as well as the subject's, so a roster company
    that files about somebody else is recorded as holding a stake in ITSELF.
    That is not hypothetical: run 31810564097 published nine such embeds on
    2026-08-14, opening "RIOT, activist stake disclosed, Riot Platforms, Inc.,
    16.30% of class".

    This phase settles what a fix may key on. It posts nothing and writes
    nothing. Six questions, and the order matters because each bounds the next:

      structure   WHERE does the subject CIK live in the document, by ancestor
                  path and exact spelling, per form family. A fix that freezes
                  the wrong tuple of spellings is the 117-filing rename again.
      mismatch    which stored filings are about somebody else
      converse    does each mismatched accession ALSO appear under the subject
                  it names? Without this the mismatch table is n=1 reasoning
                  about EDGAR's indexing, dressed up as a census.
      era         what each company's era floor becomes once those are dropped
      window      how much sits outside filings.recent, per company
      filenumber  is there an index-level discriminator that would make the
                  whole thing answerable at zero document fetches
    """
    ros = roster()
    per_ticker, docs_read, no_doc = {}, 0, []
    ragged_all, index_keys = Counter(), None

    print("Reading every 13D/G under each roster CIK, paginated.\n")

    for ticker, (cik, _name) in sorted(ros.items()):
        try:
            rows, older, ragged = indexed(cik)
        except Exception as e:                                  # noqa: BLE001
            print(f"  {ticker}: FAILED {type(e).__name__}: {e}")
            continue
        for k, n in ragged.items():
            ragged_all[f"{ticker} {k}"] += n
        structured = [r for r in rows
                      if r["form"].startswith(("SCHEDULE 13D", "SCHEDULE 13G"))]
        per_ticker[ticker] = {"cik": cik, "rows": rows, "older": older,
                              "structured": structured, "read": []}
        recent = sum(1 for r in structured if r["page"] == "recent")
        print(f"  {ticker}: {len(rows)} filings over "
              f"{1 + len(older)} page(s), {len(structured)} structured "
              f"({recent} on the recent page, "
              f"{len(structured) - recent} only on older pages)")

    # A CENSUS OVER NOTHING PRINTS AS GOOD NEWS. The first run of this phase
    # unpacked roster() wrongly, all 22 index reads raised, and the sections
    # below still ran and reported "0 filings are about another company" and
    # "TOTAL unseen: 0". Both are what a clean bill of health looks like and
    # both were measured over an empty set. So it refuses instead, which is
    # the rule the components follow: an empty result and a failed fetch are
    # different measurements and must never share an output.
    if not per_ticker:
        print("\nREFUSING TO SUMMARISE. No index could be read, so every "
              "count below would be zero over an empty set, which reads "
              "exactly like "
              "a clean bill of health. Fix the errors above and re-run.")
        return

    print()
    for ticker, rec in sorted(per_ticker.items()):
        for row in rec["structured"]:
            if docs_read >= MAX_DOCS:
                break
            if not row["doc"] or not row["accession"]:
                no_doc.append((ticker, row["accession"], row["form"],
                               row["doc"]))
                continue
            url = ARCHIVE.format(cik=int(rec["cik"]),
                                 nodash=row["accession"].replace("-", ""),
                                 doc=raw_xml_path(row["doc"]))
            time.sleep(GAP)
            docs_read += 1
            try:
                root = ET.fromstring(fetch(url, as_json=False))
            except Exception as e:                              # noqa: BLE001
                rec["read"].append({**row, "error": type(e).__name__})
                continue
            hits = tagged_paths(root, "issuercik")
            names = tagged_paths(root, "issuername")
            cusips = tagged_paths(root, "issuercusipnumber")
            people = [n for n, _p, _a, _v in person_blocks(root) if n]
            rec["read"].append({**row, "error": None, "issuer_hits": hits,
                                "issuer_name": names[0][2] if names else None,
                                "issuer_cusip": cusips[0][2] if cusips else None,
                                "people": people})

    if docs_read >= MAX_DOCS:
        print(f"HIT THE {MAX_DOCS}-DOCUMENT CEILING. Every count below is a "
              f"floor, not a census. Re-run with a higher HOLDERS_MAX_DOCS.\n")

    if not docs_read:
        print("\nREFUSING TO SUMMARISE. Indexes were read but NO document "
              "was fetched, so the subject census below would be empty and "
              "would read as nothing is misattributed. That is the opposite "
              "of what it would mean.")
        return

    # ------------------------------------------------------------ structure
    print("=" * 70)
    print("1. WHERE THE SUBJECT CIK LIVES, by ancestor path and exact spelling")
    print("=" * 70)
    paths, spellings, by_family = Counter(), Counter(), defaultdict(Counter)
    absent = []
    for ticker, rec in sorted(per_ticker.items()):
        for r in rec["read"]:
            if r.get("error"):
                continue
            fam = "13D" if r["form"].startswith("SCHEDULE 13D") else "13G"
            if not r["issuer_hits"]:
                absent.append((ticker, r["accession"], r["form"]))
                by_family[fam]["(none)"] += 1
                continue
            for path, tag, _val in r["issuer_hits"]:
                paths[path] += 1
                spellings[tag] += 1
                by_family[fam][tag] += 1
    for path, n in paths.most_common():
        print(f"  {n:5}  {path}")
    print("\n  exact spellings seen:")
    for tag, n in spellings.most_common():
        print(f"  {n:5}  {tag}")
    print("\n  by form family:")
    for fam in sorted(by_family):
        inner = ", ".join(f"{t} {n}" for t, n in by_family[fam].most_common())
        print(f"    {fam}: {inner}")
    print(f"\n  filings carrying NO issuer CIK at all: {len(absent)}")
    for t, a, f in absent[:20]:
        print(f"    {t} {a} {f}")
    if len(absent) > 20:
        print(f"    ...and {len(absent) - 20} more")
    print("  That count sizes the cannot-determine branch, which decides "
          "whether\n  an unknown subject may be attributed or must be refused.")

    # ------------------------------------------------------------- mismatch
    print("\n" + "=" * 70)
    print("2. FILINGS READ UNDER A COMPANY THEY ARE NOT ABOUT")
    print("=" * 70)
    mismatches = []
    for ticker, rec in sorted(per_ticker.items()):
        mine = as_cik(rec["cik"])
        for r in rec["read"]:
            if r.get("error") or not r["issuer_hits"]:
                continue
            subj = subject_cik(r["issuer_hits"])
            if subj is not None and subj != mine:
                mismatches.append((ticker, mine, subj, r))
    by_owner = {as_cik(v["cik"]): k for k, v in per_ticker.items()}
    if not mismatches:
        print("  none. If this prints with a full census above, the whole "
              "premise\n  of the fix is refuted and nothing should be changed.")
    for ticker, mine, subj, r in mismatches:
        who = by_owner.get(subj)
        print(f"  {ticker} (CIK {mine}) {r['form']} {r['filed']} "
              f"{r['accession']}")
        print(f"      subject: CIK {subj} "
              f"{'= roster ' + who if who else '(not on the roster)'} "
              f"{r['issuer_name'] or ''}")
        print(f"      signed:  {', '.join(r['people'][:4]) or '(none read)'}")
    print(f"\n  {len(mismatches)} of {sum(len(v['read']) for v in per_ticker.values())} "
          f"filings read are about another company.")

    # ------------------------------------------------------------- converse
    print("\n" + "=" * 70)
    print("3. THE CONVERSE, which is what makes section 2 a census rather "
          "than a story")
    print("=" * 70)
    print("  For each mismatch whose subject is ALSO on the roster, does the")
    print("  accession appear under the subject's own CIK? If it does, EDGAR")
    print("  indexes under both and the fix may skip the filer copy safely.")
    print("  If it does NOT, skipping the filer copy DELETES the only copy,")
    print("  which is the dangerous direction.\n")
    if not mismatches:
        print("  nothing to check.")
    for ticker, _mine, subj, r in mismatches:
        who = by_owner.get(subj)
        if not who:
            print(f"  {r['accession']}: subject CIK {subj} is off-roster, "
                  f"not checkable here")
            continue
        theirs = {x["accession"] for x in per_ticker[who]["structured"]}
        mark = "PRESENT" if r["accession"] in theirs else "ABSENT, DANGER"
        print(f"  {r['accession']}: under {who} as well? {mark}")

    # ------------------------------------------------------------------ era
    print("\n" + "=" * 70)
    print("4. ERA FLOOR BEFORE AND AFTER DROPPING THE MISMATCHES")
    print("=" * 70)
    print("  era is min(filed) over structured filings and is stored as")
    print("  min(prior, oldest), so it can only ever move EARLIER. A floor set")
    print("  by a filing about another company cannot repair itself.\n")
    dropped = defaultdict(set)
    for ticker, _m, _s, r in mismatches:
        dropped[ticker].add(r["accession"])
    for ticker, rec in sorted(per_ticker.items()):
        kept = [r["filed"] for r in rec["structured"]
                if r["filed"] and r["accession"] not in dropped[ticker]]
        allf = [r["filed"] for r in rec["structured"] if r["filed"]]
        before = min(allf) if allf else None
        after = min(kept) if kept else None
        flag = "  <-- MOVES" if before != after else ""
        print(f"  {ticker:5} before {before}   after {after}{flag}")

    # --------------------------------------------------------------- window
    print("\n" + "=" * 70)
    print("5. WHAT SITS OUTSIDE filings.recent, per company")
    print("=" * 70)
    print("  holder_events reads only the recent page. Anything counted here")
    print("  is invisible to it today, and becomes visible the moment the")
    print("  pagination fix lands, which is why that fix needs a suppression")
    print("  axis of its own.\n")
    for ticker, rec in sorted(per_ticker.items()):
        outside = [r for r in rec["structured"] if r["page"] != "recent"]
        if not outside:
            continue
        print(f"  {ticker}: {len(outside)} structured 13D/G on older pages, "
              f"oldest {min(r['filed'] for r in outside)}")
        for r in outside[:6]:
            print(f"      {r['filed']} {r['form']} {r['accession']}")
        if len(outside) > 6:
            print(f"      ...and {len(outside) - 6} more")
    print("\n  page inventory:")
    for ticker, rec in sorted(per_ticker.items()):
        print(f"    {ticker:5} recent + {len(rec['older'])} older page(s), "
              f"{len(rec['rows'])} filings total")

    # ----------------------------------------------------------- file number
    print("\n" + "=" * 70)
    print("6. IS fileNumber AN INDEX-LEVEL DISCRIMINATOR?")
    print("=" * 70)
    print("  A 13D/G carries a 005- file number. If it belongs to the SUBJECT,")
    print("  the subject is answerable from the index at ZERO document fetches,")
    print("  era can be computed correctly in place, and build_snapshot,")
    print("  press_monitor and weekly_digest get the rule for free. Nothing in")
    print("  this repo reads fileNumber today, so this is a lead to measure.\n")
    agree = disagree = unknown = 0
    for ticker, rec in sorted(per_ticker.items()):
        for r in rec["read"]:
            if r.get("error") or not r["issuer_hits"]:
                continue
            fn = (r.get("file_no") or "").strip()
            if not fn:
                unknown += 1
                continue
            subj = subject_cik(r["issuer_hits"])
            who = by_owner.get(subj)
            same_company = (subj == as_cik(rec["cik"]))
            print(f"  {ticker:5} {r['accession']} file {fn:16} "
                  f"subject {'self' if same_company else (who or subj)}")
            if same_company:
                agree += 1
            else:
                disagree += 1
    print(f"\n  filings where subject is self: {agree}, "
          f"where it is another company: {disagree}, no file number: {unknown}")
    # PER ROW, NOT PER AGGREGATE. The three counts above are consistent with
    # "every filing lacking a 005- file number is one filed ABOUT SOMEBODY
    # ELSE", and that is a deduction from totals rather than a measurement of
    # the rows. Believing it on that basis would be the trap this repo names:
    # a number true about something adjacent to the question is not an answer
    # to the question. So the two sets are compared element by element, and
    # BOTH asymmetric differences are named, because each refutes the rule in a
    # different direction.
    no_fn = set()
    for _t, rec in sorted(per_ticker.items()):
        for r in rec["read"]:
            if r.get("error") or not r["issuer_hits"]:
                continue
            if not (r.get("file_no") or "").strip():
                no_fn.add(r["accession"])
    mismatch_accs = {r["accession"] for _t, _m, _s, r in mismatches}
    print(f"\n  accessions with NO file number: {len(no_fn)}")
    print(f"  accessions read under the wrong company: {len(mismatch_accs)}")
    print(f"  IDENTICAL SETS: {no_fn == mismatch_accs}")
    only_fn = sorted(no_fn - mismatch_accs)
    only_mm = sorted(mismatch_accs - no_fn)
    if only_fn:
        print(f"  no file number but CORRECTLY attributed ({len(only_fn)}), so "
              f"absence does not imply misattribution:")
        for a in only_fn[:10]:
            print(f"    {a}")
    if only_mm:
        print(f"  misattributed but HAS a file number ({len(only_mm)}), so a "
              f"file number does not imply correctness:")
        for a in only_mm[:10]:
            print(f"    {a}")
    if no_fn == mismatch_accs and no_fn:
        print("  On this corpus the two are the same set. That is a "
              "measurement of 350")
        print("  filings on one day, not a guarantee about how EDGAR fills "
              "the field.")

    # THE LEGACY SPELLINGS WERE NEVER FETCHED, so nothing above says anything
    # about them. build_snapshot publishes SC 13D and SC 13G counts beside the
    # SCHEDULE ones, and applying a rule measured on one population to the
    # other is the trap this repo names. Their file numbers are INDEX data, so
    # sizing the exclusion costs no request even though the subject cannot be
    # confirmed without one.
    print("\n  file numbers by form family, ALL 13D/G including legacy:")
    fam_total, fam_blank = Counter(), Counter()
    blank_rows = []
    for ticker, rec in sorted(per_ticker.items()):
        for r in rec["rows"]:
            fam = family(r["form"])
            if fam is None:
                continue
            fam_total[fam] += 1
            if not (r.get("file_no") or "").strip():
                fam_blank[fam] += 1
                blank_rows.append((ticker, fam, r["filed"], r["accession"]))
    for fam in sorted(fam_total):
        print(f"    {fam:14} {fam_total[fam]:4} filing(s), "
              f"{fam_blank[fam]:3} with no file number")
    legacy_blank = [b for b in blank_rows if b[1].startswith("SC 13")]
    print(f"\n  LEGACY rows with no file number: {len(legacy_blank)}")
    for t, fam, filed, acc in sorted(legacy_blank):
        print(f"    {t} {fam} {filed} {acc}")

    # IS IT AGE OR IS IT SUBJECT? A blank file number could mean "not on this
    # issuer's docket", which is the rule being adopted, or simply that EDGAR
    # populated the field less consistently on older filings, in which case the
    # rule mis-fires on age. The two are distinguished by comparing the dates
    # of the blanks against the dates of the ones that DO carry a number, per
    # family. If the blanks are old and the numbered ones are recent, age is
    # the explanation and the rule is wrong for legacy filings.
    print("\n  blank against numbered, by family and date range:")
    for fam in sorted(fam_total):
        dated = [(r["filed"], bool((r.get("file_no") or "").strip()))
                 for _t, rec in per_ticker.items() for r in rec["rows"]
                 if family(r["form"]) == fam and r["filed"]]
        blank = sorted(d for d, has in dated if not has)
        numbered = sorted(d for d, has in dated if has)
        print(f"    {fam:14} blank {len(blank):3}"
              + (f" [{blank[0]} .. {blank[-1]}]" if blank else " [none]")
              + f"   numbered {len(numbered):3}"
              + (f" [{numbered[0]} .. {numbered[-1]}]" if numbered else ""))
    print("  Overlapping ranges mean age does NOT explain the blanks. Blanks")
    print("  confined to the older end would mean it does, and the rule would")
    print("  be wrong for the legacy spellings.")
    print("  A non-zero count here does NOT mean these are misattributed: the")
    print("  subject is only knowable from the document, and legacy filings "
          "carry\n  no structured one. It sizes what a file-number rule would "
          "exclude,\n  which is the number that matters before applying it "
          "to a published count.")

    if index_keys:
        print(f"\n  submissions recent keys: {index_keys}")

    # ------------------------------------------------------------- integrity
    print("\n" + "=" * 70)
    print("7. RAGGED COLUMNS AND MISSING DOCUMENTS")
    print("=" * 70)
    if ragged_all:
        for k, n in ragged_all.most_common():
            print(f"  {n:4}  {k}")
        print("  A short column reaches holder_events as an empty string, not")
        print("  an error. Empty filingDate poisons the era floor through min.")
    else:
        print("  No ragged parallel arrays on any page of any roster CIK.")
        print("  That is a measurement of today's payload, not a guarantee.")
    print(f"\n  rows with an empty accession or primaryDocument: {len(no_doc)}")
    for t, a, f, d in no_doc[:10]:
        print(f"    {t} accession={a!r} form={f} doc={d!r}")

    fetch_errors = [(t, r) for t, rec in per_ticker.items()
                    for r in rec["read"] if r.get("error")]
    print(f"\n  documents that would not fetch or parse: {len(fetch_errors)}")
    for t, r in fetch_errors[:10]:
        print(f"    {t} {r['accession']} {r['error']}")

    # ------------------------------------------------------------------ gate
    print("\n" + "=" * 70)
    print("8. THE PAGINATION GATE, against what holder_events has already seen")
    print("=" * 70)
    try:
        with open("holder_state.json", encoding="utf-8") as fh:
            seen = set(json.load(fh).get("seen", []))
    except Exception as e:                                      # noqa: BLE001
        print(f"  could not read holder_state.json: {type(e).__name__}")
        seen = None
    if seen is not None:
        print(f"  holder_state.json carries {len(seen)} accessions, "
              f"{len(set(seen))} distinct.\n")
        total_new = 0
        for ticker, rec in sorted(per_ticker.items()):
            unseen = [r for r in rec["structured"]
                      if r["accession"] not in seen
                      and r["accession"] not in dropped[ticker]]
            total_new += len(unseen)
            if unseen:
                print(f"  {ticker}: {len(unseen)} structured filing(s) the "
                      f"component has never seen")
                for r in unseen[:8]:
                    print(f"      {r['filed']} {r['form']} {r['accession']} "
                          f"({r['page']})")
                if len(unseen) > 8:
                    print(f"      ...and {len(unseen) - 8} more")
        print(f"\n  TOTAL unseen after dropping mismatches: {total_new}")
        print("  THIS IS THE NUMBER THAT DECIDES THE PAGINATION FIX. Every one")
        print("  of these posts on the first live run unless suppressed, and")
        print("  neither the company axis nor the form axis covers them,")
        print("  because neither the company nor the form is new. 86 messages")
        print("  went out on 2026-08-14 through exactly this shape.")

    print(f"\ndocuments fetched: {docs_read}")


def main():
    print(f"phase: {PHASE}   roster: "
          f"{', '.join(sorted(roster())) if ONLY else f'all {len(roster())}'}\n")
    {"inventory": phase_inventory,
     "structured": phase_structured,
     "legacy": phase_legacy,
     "timeline": phase_timeline,
     "census": phase_census,
     "questions": phase_questions,
     "groups": phase_groups,
     "eventdate": phase_eventdate,
     "subjects": phase_subjects}[PHASE]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
