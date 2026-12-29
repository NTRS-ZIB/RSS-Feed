#!/usr/bin/env python3
"""Delete messages older than 30 days from one Discord channel, keeping
everything a webhook posted and everything a human marked with a pushpin.

THIS IS THE ONLY COMPONENT IN THIS REPO THAT DESTROYS ANYTHING, and Discord
deletion cannot be undone. The audit entry Discord writes for a message delete
carries a channel id and a count: no ids, no content, retained 45 days. So
there is no artefact anywhere, ever, that says what went. Every guard below
exists because of a documented failure rather than a hypothesis; the design
notes and the evidence are in docs/superpowers/specs/2026-09-04-pushpin-design.md.

The asymmetry that shapes the whole file: FAILING TO DELETE SOMETHING IS
INVISIBLE AND COSTS NOTHING. Deleting a webhook post or a marked message is
permanent. Every ambiguity therefore keeps, every error keeps, and every
unrecognised shape keeps.

Run it through the workflow, never locally:

    gh workflow run "Pushpin" -f dry_run=true
"""

import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

API = "https://discord.com/api/v10"

TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
CHANNEL_ID = os.environ.get("PUSHPIN_CHANNEL_ID", "")
HASH_KEY = os.environ.get("PUSHPIN_HASH_KEY", "")
OPS_WEBHOOK = os.environ.get("WEBHOOK_URL_OPS", "")
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")

STATE_FILE = Path("pushpin_state.json")

class Halt(Exception):
    """Something the run must not continue past. Never raised for a condition
    that merely keeps a message.

    DEFINED HERE, above the configuration, because env_int raises it and the
    configuration constants CALL env_int at import time. With the class further
    down the file a bad PUSHPIN_* value raised NameError instead, which is a
    different and much less informative failure than the one it was written to
    give.
    """


def env_int(name, default):
    """An integer from the environment, treating absent and EMPTY alike.

    `int(os.environ.get(name, default))` is the obvious form and it raises on an
    empty string, because `os.environ.get` returns "" rather than the default
    when a variable is set to nothing. A GitHub Actions workflow sets exactly
    that: `${{ inputs.foo }}` renders empty on a `schedule` event, so wiring any
    of these to a dispatch input would have crashed every scheduled run at
    import with a ValueError, before a single guard in this file ran.

    Found while adding the max_deletes input rather than after it shipped, which
    is the only reason it is a comment instead of another row in the trap table.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise Halt(f"{name} is not an integer: {raw!r}")


AGE_DAYS = env_int("PUSHPIN_AGE_DAYS", 30)

# A message is not eligible until AGE_DAYS + GRACE_DAYS. This buys the HUMAN
# time: somebody adding the marker on the day a message turns 30 is racing the
# sweep, and Discord's own docs warn that client actions "may be executed in
# any order (if executed at all)".
GRACE_DAYS = env_int("PUSHPIN_GRACE_DAYS", 1)

# An eligible message is CONDEMNED on one run and deleted on a later one. This
# buys the OPERATOR time: a logic error, a permissions change or a Discord API
# shift gets a full interval during which the ops line or the run log can be
# read and the workflow disabled. 20 hours rather than 24 so a daily cron whose
# fire time drifts usually clears it; 2 gaps of 55 in the eight weeks to
# 2026-12-22 did not, which only leaves the message for the run after.
# max(1, ...) is not decoration: 0 collapses BOTH independent margins into a
# single run, so a message could be condemned and deleted before anyone could
# see it condemned.
CONDEMN_HOURS = max(1, env_int("PUSHPIN_CONDEMN_HOURS", 20))

# How many condemned messages a DRY RUN puts through the reaction check. Four
# read-only requests each, so this bounds a dry run's API cost while still
# exercising the code that authorises a delete.
DRY_SAMPLE = env_int("PUSHPIN_DRY_SAMPLE", 25)

# THE EMERGENCY STOP. How many messages may become condemned in ONE run. The
# channel passes about 125 a day, 313 at most in the sixteen days measured to
# 2026-12-22, so this holds several missed nights and still refuses a
# classifier that suddenly condemns the channel. It counts NEW ones, not the
# whole waiting list: counting the list made a backlog halt every run, which
# is a cap that can only ever be satisfied by the deletes it prevents.
MAX_NEW = env_int("PUSHPIN_MAX_NEW", 1000)

# The most one run may delete, oldest first. The rest stays condemned for the
# next run, so reaching this is progress rather than a fault. max(0, ...)
# because it is a slice bound, and a negative one would mean "all but a few".
# 500 is the owner's limit, raised from 200 on 2026-12-29, and a CEILING: a
# dispatch can ask for fewer and never for more.
MAX_DELETES = max(0, min(500, env_int("PUSHPIN_MAX_DELETES", 500)))

# Minutes the delete loop may run. Every candidate costs up to five requests,
# so a backlog takes hours. Must stay under the Sweep step's timeout in
# pushpin.yml: being stopped here saves state, being killed there does not.
TIME_BUDGET_MIN = env_int("PUSHPIN_TIME_BUDGET_MIN", 300)

# This many candidates in a row that Discord would not answer for stops the
# run red, rather than spending hours asking.
MAX_CONSECUTIVE_FAILURES = 10

# Discord returns 40333 to a request it considers poorly identified, which
# reads as a permissions problem rather than a header problem.
UA = "Pushpin (github.com/NTRS-ZIB/RSS-Feed)"

# Discord's epoch, and the shift that recovers a timestamp from a snowflake.
# Verified against Discord's own worked example.
DISCORD_EPOCH_MS = 1420070400000
SNOWFLAKE_SHIFT = 22

MARKER = "\U0001F4CC"  # pushpin. Escaped so it is auditable in a diff.
VS16 = "️"

# Message types this component may delete. NOT `type == 0`: REPLY is 19,
# CHAT_INPUT_COMMAND is 20 and CONTEXT_MENU_COMMAND is 23, all of them ordinary
# user messages. Measured on this channel on 2026-09-05: types were
# {0: 90, 19: 10}, so a `type == 0` rule would have silently skipped a tenth of
# real conversation while reporting a complete sweep. Everything outside this
# set keeps, including deletable system messages (USER_JOIN 7, boost notices
# 8-11, THREAD_CREATED 18) which are server history nobody meant to sweep.
DELETABLE_TYPES = {0, 19, 20, 23}

GUILD_TEXT = 0
HAS_THREAD = 1 << 5  # message flag

# Permission bits, named rather than inlined because a wrong shift computes a
# plausible number for a different permission.
ADMINISTRATOR = 1 << 3
VIEW_CHANNEL = 1 << 10
MANAGE_MESSAGES = 1 << 13
READ_MESSAGE_HISTORY = 1 << 16

# A message carrying this many distinct reactions has hit Discord's per-message
# cap (error 30010), so a human physically CANNOT add the marker to it. Keeping
# it is the only honest choice: the absence of the mark says nothing.
REACTION_CAP = 20

# Pacing, not a limit. Discord publishes no rate limit for any route and says
# not to hard-code one, so this only spaces requests enough to stay clear of
# the per-IP invalid-request ceiling (10,000 per 10 minutes on 401/403/429,
# counted against the runner's IP rather than the token).
PACE = 0.35

# The earliest moment (time.monotonic) the next request may go out.
not_before = 0.0


# --------------------------------------------------------------------- HTTP


def call(method, path, retry=True, **kw):
    """One Discord request. Returns (status, body). Retries only on 429 and
    only as long as Discord asks.

    retry=False still waits out a 429 but hands it back instead of asking
    again. A DELETE uses it: by the end of the wait the checks that authorised
    it are stale, and somebody may have marked the message meanwhile. For the
    same reason it goes out at once, without the pause owed to the request
    before it. The pause is owed BEFORE the next request and never taken after
    an answer, because an answer that has been slept on is an old one.

    NEVER retries 401 or 403: both count toward the per-IP invalid-request
    ceiling, and neither becomes true by being asked again.
    """
    global not_before
    url = API + path
    for attempt in range(3):
        if retry:
            time.sleep(max(0.0, not_before - time.monotonic()))
        try:
            r = requests.request(
                method,
                url,
                headers={"Authorization": f"Bot {TOKEN}", "User-Agent": UA},
                timeout=(10, 30),
                **kw,
            )
        except requests.RequestException as e:
            print(f"    {method} failed: {type(e).__name__}")
            return None, {}

        if r.status_code == 429:
            wait = 5.0
            try:
                wait = float(r.json().get("retry_after", 5))
            except (ValueError, AttributeError, TypeError):
                pass
            wait = min(wait + 0.5, 120.0)
            print(f"    rate limited, waiting {wait:.1f}s")
            time.sleep(wait)
            if not retry:
                return 429, {}
            continue

        # Proactive pacing off Discord's own headers, which is the only pacing
        # it endorses. Falls back to PACE when the headers are absent.
        pause = PACE
        if r.headers.get("X-RateLimit-Remaining") == "0":
            try:
                pause = min(float(r.headers["X-RateLimit-Reset-After"]) + 0.1,
                            60.0)
            except (KeyError, ValueError):
                pass
        not_before = max(not_before, time.monotonic() + pause)

        if r.status_code == 204:
            return 204, {}
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {}
    return None, {}


def too_many_new(count):
    """Whether the emergency stop must end this run.

    A LIVE run over MAX_NEW halts. A DRY run does not: it cannot destroy
    anything, and halting would withhold the numbers that say what the bound
    should be. That deadlocked this component once, on 2026-09-29.
    """
    return count > MAX_NEW and not DRY_RUN


def hide(mid):
    """The form a message id takes in pushpin_state.json.

    THE REPO IS PUBLIC AND A SNOWFLAKE IS A TIMESTAMP, so a committed list of
    raw ids is a permanent record of when people spoke in a private channel:
    what main() refuses to print, published through the state file instead.

    Keyed with a random secret used for nothing else. Not the channel id: every
    member has it, and with it the hashes can be searched back into send times.
    Not the bot token: rotating it would orphan every latch, and so would
    changing this key.
    """
    return hmac.new(HASH_KEY.encode(), str(mid).encode(),
                    hashlib.sha256).hexdigest()[:16]


def no_duplicate_keys(pairs):
    """json.loads keeps the LAST of two equal keys without a word, and a
    conflict resolved by keeping both sides produces exactly that."""
    out = dict(pairs)
    if len(out) != len(pairs):
        raise Halt("pushpin_state.json has a duplicate key, so a hand merge "
                   "may have dropped latches. Restore it.")
    return out


def snowflake_time(mid):
    """UTC datetime a snowflake was created. The id carries its own timestamp,
    which is why this component needs no stored dates and no content."""
    return datetime.fromtimestamp(
        ((int(mid) >> SNOWFLAKE_SHIFT) + DISCORD_EPOCH_MS) / 1000, timezone.utc
    )


# ------------------------------------------------------------------- MARKER


def is_marker(emoji):
    """True if this reaction's emoji is the pushpin.

    Three checks, each load-bearing:

    `id is not None` rejects a CUSTOM emoji. Without it, anyone could upload a
    custom emoji named "pushpin" and mark messages the operator never marked.

    A non-str name is unparseable. `name` is documented `?string (can be null
    only in reaction emoji objects)`, so a deleted custom emoji leaves a
    reaction with a null name, and `None.replace` would crash the run.

    The VS16 strip is the one Unicode trap the pushpin does not dodge. U+1F4CC
    is a single code point with no skin-tone variants, but U+1F4CC and
    U+1F4CC U+FE0F compare unequal and NORMALISATION DOES NOT FIX IT (NFC
    leaves both unchanged, measured). Windows `win + .` and several Android
    keyboards append U+FE0F, so which client the human used decides what got
    stored.
    """
    if emoji.get("id") is not None:
        return False
    name = emoji.get("name")
    if not isinstance(name, str):
        return False
    return name.replace(VS16, "") == MARKER


def marker_in_array(msg):
    """True if the message object itself reports the marker.

    Measured 2026-09-05: `reactions` is OMITTED on an unreacted message, never
    present as []. `.get()` is therefore load-bearing rather than defensive
    style: `msg["reactions"]` raises, and a broad except around that would turn
    "unmarked" into a delete.
    """
    for r in msg.get("reactions") or []:
        if not isinstance(r, dict):
            return True  # unparseable entry: keep
        if is_marker(r.get("emoji") or {}) and (r.get("count", 1) or 0) > 0:
            return True
    return False


# Both encodings of the marker, because BOTH CAN BE STORED. The module cannot
# hold at once that a client may store either form (which is why is_marker
# strips VS16) and that querying one form is enough to authorise a delete.
# Querying only the bare form is exactly the compound failure the two-store
# design exists to prevent: a Windows `win + .` mark stored as U+1F4CC U+FE0F,
# an empty `reactions` array from the denormalised cache, a bare-form query
# that legitimately returns 200 with [], and both stores agree a visibly
# marked message is unmarked.
# The FIRST key is canonical and required; the rest are alternates that may
# turn out not to be valid reaction keys at all.
#
# MEASURED 2026-09-05, and it changed this design. Against the live channel the
# bare key returns 200, and the VS16 key returns HTTP 400 code 10014 "Unknown
# Emoji" on the same message. All 21 marks in 1,686 messages are stored bare
# and none with the selector, so Discord will not accept the selector form as a
# reaction key.
#
# That matters because the first version of this fix treated ANY non-200 as
# "unknown", which means keep. The VS16 key 400s on every message, so every
# message came back unknown and NOTHING WOULD EVER HAVE BEEN DELETED. Safe, and
# completely inert, and a green run either way.
#
# So a 10014 on an ALTERNATE key means that key is not valid and is skipped. A
# 10014 on the CANONICAL key is a real anomaly and still means unknown, because
# the marker is a fixed constant that must always be a valid key.
MARKER_KEYS = (
    urllib.parse.quote(MARKER),
    urllib.parse.quote(MARKER + VS16),
)

UNKNOWN_EMOJI = 10014
UNKNOWN_MESSAGE = 10008


def marker_state(message_id):
    """'present', 'absent' or 'unknown', from the authoritative reactor store.

    The message object's `reactions` array is a denormalised cache. Discord's
    own root-cause comment on discord-api-docs#2750 calls it a hint "which we
    use as a hint to load the users + count", and it has been observed EMPTY at
    HTTP 200 on a message that genuinely carried a reaction. So the array may
    only ever ADD protection: it can never authorise a delete on its own.

    Four queries: two encodings by two reaction types. `GET Reactions` defaults
    to type=0 (normal) and SUPER REACTIONS ARE type=1, so querying only the
    default returns an empty user list for a super-react-only mark while the
    message object correctly reports count >= 1.

    THREE STATES, NOT TWO. The first version returned a bool, which collapsed
    "a reactor was found" and "the API would not answer" into one value, and
    the caller latched permanently on both. That records a keep-fact the run
    never measured, which is `first_run.baseline_by_cik` in CLAUDE.md's trap
    table rotated onto this component. Worse, a reactions route returning 403
    would latch every ripe message and `continue`, so no DELETE is ever issued
    and the 401/403 halt never fires: both operator tripwires bypassed by the
    branch that looks safest.

    'unknown' means keep this run and re-confirm next run, at no cost. A long
    outage reaches MAX_CONSECUTIVE_FAILURES and halts visibly, which is the
    right way for this to fail.
    """
    for index, key in enumerate(MARKER_KEYS):
        # type=1 IS DELIBERATELY UNEXERCISABLE ON THIS SERVER AND STAYS.
        # Nobody here uses super reactions, confirmed by the operator and by
        # 0 burst reactions across 1,686 messages, so this branch has never
        # returned a reactor and probably never will. It costs one request per
        # candidate on a job that runs once a day. The alternative is that the
        # first person with Nitro who presses the super-react button, which
        # sits in the ordinary reaction picker for them, marks a message that
        # is then permanently deleted. Current practice is not a property of
        # the server, and this is not a guard to trade for a request.
        for rtype in (0, 1):
            st, body = call(
                "GET",
                f"/channels/{CHANNEL_ID}/messages/{message_id}"
                f"/reactions/{key}?type={rtype}&limit=1",
            )
            if st != 200:
                code = body.get("code") if isinstance(body, dict) else None
                if index and code == UNKNOWN_EMOJI:
                    # An ALTERNATE encoding Discord does not accept as a key.
                    # A fact about the key, identical on every message, so
                    # letting it mean "unknown" makes the component inert.
                    break
                # The canonical key, or any other refusal. The run did not
                # measure a mark, it failed to ask.
                print(f"    reaction check HTTP {st} code {code}; "
                      f"unknown, keeping")
                return "unknown"
            if not isinstance(body, list):
                return "unknown"
            if body:
                return "present"
    return "absent"


# -------------------------------------------------------------------- STATE


def load_state():
    """The latch, or a halt. Never a silent empty keep-set.

    THE FILE BEING ABSENT AND THE FILE BEING DAMAGED ARE DIFFERENT FACTS. Only
    absence is evidence of a first run; anything else that yields an empty
    `protected` is evidence of damage, and continuing would treat every marked
    message as unmarked and delete it.

    `fetch_pins` already refuses to run on a truncated or unreadable pin list
    for exactly this reason. The latch is the other keep-set and was not
    getting the same protection: `state.get("protected") or []` reads a missing
    key, a null and a real empty list identically, and a hand edit or a
    hand-resolved merge conflict produces the first two.

    `condemned` is deliberately NOT gated. Losing it only re-condemns, which
    costs one extra CONDEMN_HOURS of waiting and destroys nothing.

    Both hold hide()n ids. On disk `condemned` is {stamp: [ids]}, because one
    run condemns many at the same moment; in memory it is {id: stamp}.
    """
    if not STATE_FILE.exists():
        return {"protected": [], "condemned": {}}
    try:
        data = json.loads(STATE_FILE.read_text(),
                          object_pairs_hook=no_duplicate_keys)
    except json.JSONDecodeError:
        raise Halt("pushpin_state.json is not valid JSON")
    if not isinstance(data, dict) or not isinstance(data.get("protected"), list):
        raise Halt("pushpin_state.json has no readable `protected` list. "
                   "Refusing to run with an empty keep-set.")
    if not all(isinstance(k, str) and re.fullmatch("[0-9a-f]{16}", k)
               for k in data["protected"]):
        raise Halt("pushpin_state.json has a `protected` entry that is not one "
                   "of our hashes, so it protects nothing. To keep a message, "
                   "react to it with the pushpin.")
    if data.get("key") != hide("key-check"):
        raise Halt("PUSHPIN_HASH_KEY is not the key pushpin_state.json was "
                   "written with, so no latch would match. Restore the key.")
    groups = data.get("condemned")
    condemned = {}
    for stamp, ids in (groups.items() if isinstance(groups, dict) else ()):
        try:
            aware = datetime.fromisoformat(stamp).tzinfo is not None
        except ValueError:
            aware = False
        if aware and isinstance(ids, list):
            condemned.update((i, stamp) for i in ids if isinstance(i, str))
    return {"protected": data["protected"], "condemned": condemned}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True))


def persist(protected, condemned):
    """Write state now rather than at the end of the run.

    A LATCH IS A PURE KEEP-FACT. Writing it early can only ever preserve more,
    and writing it only after the deletes lets the destructive act proceed with
    the keep-fact unwritten. The first version had a single save_state call
    after the whole delete loop, with three `raise Halt` sites between the
    latch and it: a run that saw a marked message and then halted on a
    transient 403 discarded the latch entirely, and if the reaction was wiped
    before the next run (the exact event the latch exists for) that message was
    deleted with nothing anywhere recording that a human had marked it.
    """
    if DRY_RUN:
        return
    groups = {}
    for key in sorted(condemned):
        groups.setdefault(condemned[key], []).append(key)
    save_state({"key": hide("key-check"), "protected": sorted(protected),
                "condemned": groups})


# ---------------------------------------------------------------- PREFLIGHT


def preflight():
    """Establish everything the run depends on, or refuse to run. Every failure
    here halts; none degrades to a permissive default. A pin fetch that fell
    back to an empty set would silently unprotect every pinned message."""
    if not TOKEN:
        raise Halt("DISCORD_BOT_TOKEN is not set")
    if len(HASH_KEY) < 32:
        raise Halt("PUSHPIN_HASH_KEY is missing or short. Without it the state "
                   "file would publish when each message was sent.")
    if not CHANNEL_ID.isdigit():
        # Snowflakes serialise as JSON strings. "123" == 123 is silently False
        # in Python, and an int channel id would match nothing.
        raise Halt(f"PUSHPIN_CHANNEL_ID is not a snowflake: {CHANNEL_ID!r}")

    st, channel = call("GET", f"/channels/{CHANNEL_ID}")
    if st != 200:
        raise Halt(f"cannot read the target channel: HTTP {st} {channel.get('code', '')}")
    if channel.get("type") != GUILD_TEXT:
        # Deleting a forum or media post's first message is undocumented and
        # destructive: the first message IS the post and shares its id.
        raise Halt(f"channel type is {channel.get('type')}, not GUILD_TEXT(0)")

    assert_manage_messages(channel)
    pins = fetch_pins()
    # Not the channel name: this log is public.
    print(f"  target channel ok, {len(pins)} pinned")
    return pins


def assert_manage_messages(channel):
    """Refuse to run without MANAGE_MESSAGES in the target channel.

    Without this the permission is discovered by a 403 in the middle of the
    delete loop, which is the safe direction but happens after the latch has
    been computed and after some messages may already be gone. Failing in
    preflight moves it to before anything is at risk.

    The computation mirrors Discord's documented order and the audit in
    probe_pushpin_scope.py: base role permissions, then the @everyone channel
    overwrite, then the union of role overwrites, then the member overwrite
    last. Getting the order wrong yields a confident number for a
    configuration that does not exist.

    It cannot catch everything, and the gap is named rather than hidden:
    MANAGE_MESSAGES is 2FA-elevated, so in a guild requiring 2FA whose app
    owner has none, every field below reads correct and every delete still
    fails 403. That case is caught in the delete loop.
    """
    st, me = call("GET", "/users/@me")
    if st != 200:
        raise Halt(f"GET /users/@me returned {st}: the token is wrong or revoked")
    my_id, guild_id = me["id"], channel.get("guild_id")

    st, member = call("GET", f"/guilds/{guild_id}/members/{my_id}")
    if st != 200:
        raise Halt(f"cannot read the bot's guild member object: HTTP {st}")
    st, roles = call("GET", f"/guilds/{guild_id}/roles")
    if st != 200:
        raise Halt(f"cannot read guild roles: HTTP {st}")

    rolemap = {r["id"]: int(r["permissions"]) for r in roles}
    my_roles = set(member.get("roles") or []) | {guild_id}
    perms = 0
    for rid in my_roles:
        perms |= rolemap.get(rid, 0)

    if perms & ADMINISTRATOR:
        # Administrator bypasses every channel overwrite, so the scoping this
        # component relies on is inert and the blast radius is the whole guild.
        raise Halt("the bot holds ADMINISTRATOR. Every channel overwrite is "
                   "bypassed and the scoping is inert. Refusing to run.")

    ow = {o["id"]: o for o in channel.get("permission_overwrites") or []}
    if guild_id in ow:
        perms &= ~int(ow[guild_id]["deny"])
        perms |= int(ow[guild_id]["allow"])
    allow = deny = 0
    for rid in my_roles - {guild_id}:
        if rid in ow:
            allow |= int(ow[rid]["allow"])
            deny |= int(ow[rid]["deny"])
    perms &= ~deny
    perms |= allow
    if my_id in ow:
        perms &= ~int(ow[my_id]["deny"])
        perms |= int(ow[my_id]["allow"])

    missing = [
        name for name, bit in (
            ("VIEW_CHANNEL", VIEW_CHANNEL),
            ("READ_MESSAGE_HISTORY", READ_MESSAGE_HISTORY),
            ("MANAGE_MESSAGES", MANAGE_MESSAGES),
        )
        if not perms & bit
    ]
    if missing:
        raise Halt(f"missing in the target channel: {', '.join(missing)}")


def fetch_pins():
    """Every pinned message id, or halt.

    The DEPRECATED `GET /channels/{id}/pins` is still live and is what older
    libraries call. It returns "the first 50 pinned messages" with no cursor
    and no has_more, so past 50 pins the protection set is silently short and
    THE TRUNCATION LANDS ON THE KEEP LIST. This uses the current route and
    refuses to proceed on a truncated page.
    """
    st, body = call("GET", f"/channels/{CHANNEL_ID}/messages/pins?limit=50")
    if st != 200:
        raise Halt(f"cannot read the pin list: HTTP {st}. Refusing to run with an "
                   f"empty keep-set.")

    # Tolerate both shapes rather than betting on one: the current route
    # returns {items: [...], has_more: bool}, the deprecated one a bare list.
    if isinstance(body, dict):
        items = body.get("items") or []
        if body.get("has_more"):
            raise Halt("the pin list is truncated (has_more), so the keep-set "
                       "would be short. Paginate before running.")
    elif isinstance(body, list):
        items = body
        if len(items) >= 50:
            raise Halt("the pin route returned a full page with no has_more, so "
                       "the keep-set may be truncated.")
    else:
        raise Halt(f"unrecognised pin payload: {type(body).__name__}")

    out = set()
    for entry in items:
        msg = entry.get("message") if isinstance(entry, dict) and "message" in entry else entry
        if isinstance(msg, dict) and msg.get("id"):
            out.add(msg["id"])
    return out


# ----------------------------------------------------------------- SNAPSHOT


def snapshot():
    """Every message in the channel, newest first, content stripped at ingest.

    Read-only. Nothing is deleted while paging, because paging a collection you
    are mutating either skips messages or never terminates, and the
    non-terminating case ends at Discord's invalid-request ceiling.
    """
    out, cursor, pages = [], None, 0
    while True:
        # limit=100 EXPLICIT. The default is 50, which would double the request
        # count and make any pacing estimate wrong by 2x.
        path = f"/channels/{CHANNEL_ID}/messages?limit=100"
        if cursor:
            path += f"&before={cursor}"
        st, page = call("GET", path)
        if st != 200 or not isinstance(page, list):
            raise Halt(f"history fetch returned HTTP {st} on page {pages + 1}")
        pages += 1

        if not page:
            if pages == 1:
                # A bot missing READ_MESSAGE_HISTORY gets 200 with an empty
                # array, not an error, and it is indistinguishable from an
                # empty channel.
                raise Halt("the first page of history is empty. Either the "
                           "channel is empty or READ_MESSAGE_HISTORY is missing, "
                           "and those are indistinguishable from here.")
            break

        for m in page:
            # Never assume the API scoped the result to the channel asked for.
            if m.get("channel_id") != CHANNEL_ID:
                continue
            # THE PRIVACY BOUNDARY. Dropped before anything is logged, counted
            # or stored, so a MESSAGE_CONTENT toggle flipped in the Developer
            # Portal changes nothing observable about this program.
            for field in ("content", "embeds", "attachments", "components"):
                m.pop(field, None)
            out.append(m)

        if len(page) < 100:
            break
        # Newest-to-oldest regardless of anchor, so `before` takes the LAST id
        # of the page. The intuitive first-id would re-read one window forever.
        cursor = page[-1]["id"]
    return out


# ----------------------------------------------------------------- CLASSIFY


def classify(msg, pins, protected, cutoff):
    """(verdict, reason). Ordered so the cheapest and most certain keeps come
    first, and so nothing reaches the paid reaction check that a free signal
    already saved."""
    mid = msg["id"]

    if hide(mid) in protected:
        return "keep", "latched"          # marked once, protected forever
    if "webhook_id" in msg:
        return "keep", "webhook"          # the monitor's record
    if marker_in_array(msg):
        return "keep", "marked"
    if msg.get("pinned"):
        return "keep", "pinned"
    if mid in pins:
        return "keep", "pin-list"         # independent of the per-message flag
    if len(msg.get("reactions") or []) >= REACTION_CAP:
        return "keep", "reaction-cap"     # a human cannot add the marker here
    if msg.get("flags", 0) & HAS_THREAD:
        return "keep", "has-thread"
    if "thread" in msg:
        return "keep", "has-thread"       # both signals, checked independently
    if msg.get("type") not in DELETABLE_TYPES:
        return "keep", "not-user-content"
    # THE AGE CHECK IS LAST, AND MOVING IT IS THE ONE TIDY-UP THAT BREAKS THIS
    # FILE SILENTLY. Checking age first reads more naturally and would return
    # "too-new" for a marked message still inside the window, so it would never
    # reach `newly_marked` and would never be latched. The mark would then have
    # to survive on Discord's side for the full 31 days to protect anything,
    # which is exactly the durability the latch exists to remove.
    if snowflake_time(mid) >= cutoff:
        return "keep", "too-new"
    return "delete", "aged"


def recheck(mid, pins, protected, cutoff):
    """(verdict, reason) from the message as it is NOW. The verdict is
    'delete', 'keep', 'gone' or 'unknown'.

    The snapshot can be hours old by the time a long run reaches a message.
    marker_state() catches a pushpin added since; nothing else caught a PIN or
    a thread added since, and either one is somebody keeping the message.
    """
    st, body = call("GET", f"/channels/{CHANNEL_ID}/messages/{mid}")
    code = body.get("code") if isinstance(body, dict) else None
    if st == 404 and code == UNKNOWN_MESSAGE:
        return "gone", ""
    if st != 200 or not isinstance(body, dict) or body.get("id") != mid \
            or body.get("channel_id") != CHANNEL_ID:
        print(f"    message re-read HTTP {st} code {code}; unknown, keeping")
        return "unknown", ""
    return classify(body, pins, protected, cutoff)


# ------------------------------------------------------------------- REPORT


def ops(text):
    """Post one line to the ops channel. Never silently.

    press_monitor and failure-notice.yml both decided this question in the
    opposite direction for this exact webhook: an unset value prints a line,
    and a non-2xx is reported rather than swallowed. `requests` does not raise
    on 4xx, so a rotated webhook's 404 is invisible without the check.
    """
    if DRY_RUN:
        return
    if not OPS_WEBHOOK:
        print("  WEBHOOK_URL_OPS is not set, not posted")
        return
    try:
        r = requests.post(OPS_WEBHOOK, json={"content": text}, timeout=15)
    except requests.RequestException as e:
        print(f"  ops post failed: {type(e).__name__}")
        return
    if r.status_code >= 300:
        print(f"  ops webhook returned {r.status_code}: {r.text[:120]}")


# --------------------------------------------------------------------- MAIN


def main():
    if DRY_RUN:
        print("DRY RUN. Nothing is deleted, no state is saved.\n")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=AGE_DAYS + GRACE_DAYS)
    print(f"Pushpin: deleting non-webhook messages older than "
          f"{AGE_DAYS}+{GRACE_DAYS} days (before {cutoff:%Y-%m-%d %H:%M}Z)")

    pins = preflight()
    state = load_state()
    protected = set(state.get("protected") or [])
    condemned = dict(state.get("condemned") or {})
    print(f"  {len(protected)} latched, {len(condemned)} already condemned")

    messages = snapshot()
    print(f"  {len(messages)} messages in channel\n")

    # WHAT IS DELIBERATELY NOT LOGGED: per-message ids and per-message ages.
    # This repo is public, so its Actions logs are world-readable, and either
    # one reconstructs a timeline of activity in a private channel. Hashing the
    # id would be theatre while the age is printed beside it, because at a known
    # run time an age IS a timestamp. Aggregates validate the rule, which is
    # what a dry run is for; they cannot tell you what was destroyed, and
    # nothing ever will.
    reasons, to_delete, newly_marked = {}, [], []
    webhook_seen = webhook_condemned = 0
    for m in messages:
        is_hook = "webhook_id" in m
        webhook_seen += is_hook
        verdict, reason = classify(m, pins, protected, cutoff)
        reasons[reason] = reasons.get(reason, 0) + 1
        if reason == "marked":
            newly_marked.append(m["id"])
        if verdict == "delete":
            to_delete.append(m["id"])
            webhook_condemned += is_hook

    print("  verdicts:")
    for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        print(f"    {n:4d}  {reason}")

    # A BUCKETED HISTOGRAM, not per-message ages. It confirms the cutoff
    # arithmetic (nothing under AGE_DAYS+GRACE_DAYS may appear) while revealing
    # far less than a single message's exact age would. Without it the reason
    # counts alone cannot tell a correct cutoff from one a month out, and the
    # rollout plan rests on a person reading exactly that from a dry run.
    if to_delete:
        buckets = {}
        for mid in to_delete:
            days = (now - snowflake_time(mid)).days
            label = ("31-60d" if days < 61 else
                     "61-90d" if days < 91 else
                     "91-180d" if days < 181 else "180d+")
            buckets[label] = buckets.get(label, 0) + 1
        order = ["31-60d", "61-90d", "91-180d", "180d+"]
        print("  age of the delete set: "
              + ", ".join(f"{buckets[b]} {b}" for b in order if b in buckets))
        youngest = min((now - snowflake_time(m)).days for m in to_delete)
        if youngest < AGE_DAYS + GRACE_DAYS:
            raise Halt(f"a message {youngest} days old is in the delete set, "
                       f"under the {AGE_DAYS}+{GRACE_DAYS} day floor. The cutoff "
                       f"arithmetic is wrong.")

    # THE LATCH. A message seen carrying the marker is protected permanently,
    # so the documented ways a mark disappears without the human touching it (a
    # reaction-role or starboard bot calling Delete All Reactions, a moderator
    # clearing them, the 2021 custom-emoji mass wipe where one user un-reacting
    # removed everyone's mark) cannot expose it on a later run.
    protected |= {hide(mid) for mid in newly_marked}
    if newly_marked:
        print(f"\n  {'would latch' if DRY_RUN else 'latched'} "
              f"{len(newly_marked)} marked message(s)")
    # PERSISTED HERE, before the webhook halt, before the cap halt, and before
    # any delete. See persist(). Everything after this line can fail without
    # losing a keep-fact this run measured.
    persist(protected, condemned)

    if reasons.get("marked", 0) + reasons.get("latched", 0) == 0:
        # A warning, not a halt. The first draft halted, reasoning from a
        # CUSTOM-emoji design where the marker can be deleted from the server.
        # A Unicode emoji cannot be deleted, and the measured marker density is
        # about 1 in 100, so an ordinary window legitimately contains none.
        print("\n  WARNING: no message carries the marker in this window")

    # HALT ON A BROKEN CLASSIFIER, not on a quiet channel.
    #
    # Two earlier versions of this guard were both wrong. "Zero webhook
    # messages were kept" halts forever on a channel measured at 1 webhook
    # message in 100, because an ordinary window contains none. "Webhook seen
    # but no `webhook` reason recorded" then false-fires on a webhook message
    # that is ALSO latched or marked, since classify() reaches those rules
    # first and returns their reason instead.
    #
    # This tests the only thing that actually matters and cannot be reached any
    # other way: a message carrying webhook_id was condemned. Nothing but a
    # broken exemption produces that.
    print(f"  webhook messages: {webhook_seen} seen, {webhook_condemned} condemned")
    if webhook_condemned:
        raise Halt(f"{webhook_condemned} message(s) carrying webhook_id were "
                   f"condemned. The webhook exemption is broken. Nothing deleted.")

    # ------------------------------------------------------------- CONDEMN

    stamp = now.isoformat(timespec="seconds")
    ids = {hide(mid): mid for mid in to_delete}
    fresh = [key for key in ids if key not in condemned]
    # A condemned message that no longer qualifies (somebody marked or pinned
    # it after it was condemned) is released rather than left pending.
    released = [key for key in condemned if key not in ids]
    if too_many_new(len(fresh)):
        raise Halt(f"{len(fresh)} messages would be newly condemned, over the "
                   f"{MAX_NEW} emergency stop. Nothing condemned or deleted. If "
                   f"that number is expected (a first run, or many missed "
                   f"nights), pass a higher max_new on one dispatch.")
    for key in fresh:
        condemned[key] = stamp
    for key in released:
        condemned.pop(key)
    print(f"\n  condemned {len(fresh)} new, released {len(released)}, "
          f"{len(condemned)} pending")
    if len(fresh) > MAX_NEW:
        print(f"  OVER THE EMERGENCY STOP: {len(fresh)} new against {MAX_NEW}. "
              f"A LIVE run would halt")
        print(f"    here. This dry run continues, because it cannot destroy "
              f"anything.")
    # Saved before any delete, so a halt below cannot lose the stamps and
    # restart everyone's wait.
    persist(protected, condemned)

    # --------------------------------------------------------------- DELETE

    ripe = [
        ids[key] for key, when in condemned.items()
        if now - datetime.fromisoformat(when) >= timedelta(hours=CONDEMN_HOURS)
    ]
    # Oldest first within a stamp, and an unanswered message gets a new stamp
    # below, so ten that never answer go to the back instead of stopping every
    # run at the same place.
    # int, not a bare sort. Snowflakes are STRINGS, and a lexicographic
    # sort orders "999..." (18 digits) after "1545..." (19 digits), which is
    # backwards. Harmless today because ids in one channel share a length, and
    # silently wrong the day they do not.
    ripe.sort(key=lambda mid: (condemned[hide(mid)], int(mid)))
    print(f"  {len(ripe)} have served the {CONDEMN_HOURS}h condemned period")
    if len(ripe) > MAX_DELETES:
        print(f"  this run takes the oldest {MAX_DELETES}; the rest wait")
        ripe = ripe[:MAX_DELETES]

    if DRY_RUN:
        print("\nDRY RUN")
        # `ripe` COUNTS ONLY WHAT A LIVE RUN HAS SAVED. A dry run saves no
        # state, so until a live run has, every id is stamped with the same
        # `now` used in the ripeness comparison and this is 0 however many
        # messages are eligible. After one it is real: what a live run would
        # try to delete now. Say which number means what.
        print(f"  ripe now: {len(ripe)}. This counts messages an earlier LIVE "
              f"run condemned")
        print(f"    at least {CONDEMN_HOURS}h ago, so it stays 0 until there "
              f"has been one.")
        print(f"  condemned in all: {len(condemned)}. The rest are deletable "
              f"no sooner than")
        print(f"    {CONDEMN_HOURS}h after the LIVE run that first condemns "
              f"them.")

        # EXERCISE THE DELETE DECISION. Without this a green dry run proves the
        # classifier and NOTHING about the path that actually authorises a
        # delete: marker_state is where the two-store rule and both marker
        # encodings live, and it is the only code a dry run could reach that
        # decides whether something dies. The calls are read-only.
        # FALLS BACK TO THE OLDEST MESSAGES WHEN NOTHING IS CONDEMNED, and the
        # fallback is the point rather than a nicety. Sampling only the
        # condemned set means this block does nothing at all until the channel
        # has messages past the cutoff, so for the whole three-week rollout
        # window a dry run would exercise the classifier and NOTHING that
        # decides a delete. That is not hypothetical: the bug where an invalid
        # alternate reaction key made every message read `unknown`, leaving the
        # component unable to ever delete anything, was invisible to a dry run
        # and was found by the probe instead.
        rehearsal = not condemned
        pool = sorted(ids.values(), key=int) if condemned else \
            sorted((m["id"] for m in messages), key=int)
        sample = pool[:DRY_SAMPLE]
        if sample:
            tally = {}
            for mid in sample:
                s = marker_state(mid)
                tally[s] = tally.get(s, 0) + 1
            what = "oldest messages (REHEARSAL: nothing is condemned yet)" \
                if rehearsal else "condemned"
            print(f"  reaction store, {len(sample)} {what}: "
                  + ", ".join(f"{v} {k}" for k, v in sorted(tally.items())))
            if tally.get("unknown") == len(sample):
                print("    EVERY sample returned 'unknown'. Nothing would ever "
                      "be deleted. Check the marker keys against the reactions "
                      "route before going live.")
            elif tally.get("unknown"):
                print("    'unknown' means the API would not answer. Those keep.")
        print("\nNothing was deleted and no state was saved.")
        return

    deleted = rescued = unknown = failures = 0
    stop_at = time.monotonic() + TIME_BUDGET_MIN * 60
    for mid in ripe:
        if time.monotonic() >= stop_at:
            print(f"  {TIME_BUDGET_MIN} minutes are up; the rest wait for the "
                  f"next run")
            break
        if failures >= MAX_CONSECUTIVE_FAILURES:
            break
        key = hide(mid)
        # BOTH RE-CONFIRMED IMMEDIATELY BEFORE THE CALL, not once per sweep. The
        # reaction store goes first because it is the slow one, about three
        # seconds; the re-read sees a mark, a pin and a thread, so it goes last.
        state_of = marker_state(mid)
        verdict, reason = recheck(mid, pins, protected, cutoff)

        if verdict == "gone":
            condemned.pop(key, None)
            failures = 0
            continue

        if state_of == "present" or reason == "marked":
            # EITHER store seeing the mark earns the permanent record.
            protected.add(key)
            condemned.pop(key, None)
            rescued += 1
            failures = 0
            # Persisted immediately. This is the highest-value latch in the
            # file (a mark the live API confirmed at the moment of deletion)
            # and a Halt later in this loop must not discard it.
            persist(protected, condemned)
            continue

        if verdict == "keep":
            # Pinned or threaded since the snapshot. Released, so it serves the
            # whole wait again if that is ever undone.
            condemned.pop(key, None)
            rescued += 1
            failures = 0
            continue

        if state_of != "absent" or verdict != "delete":
            # NOT latched. The run did not measure a mark, it failed to ask.
            # Left condemned, re-confirmed next run at no cost.
            unknown += 1
            failures += 1
            condemned[key] = stamp
            continue

        # Only ever the message route. A thread shares its starter message's
        # id, so the same snowflake is valid on DELETE /channels/{id}, which
        # removes the thread and everything in it and cannot be restored by
        # anyone, including Discord Support. No code path here builds that URL.
        st, body = call("DELETE", f"/channels/{CHANNEL_ID}/messages/{mid}",
                        retry=False)
        if st in (204, 200):
            deleted += 1
            failures = 0
            condemned.pop(key, None)
        elif st == 404:
            failures = 0
            condemned.pop(key, None)  # already gone; not a fault
        elif st in (401, 403):
            code = body.get("code") if isinstance(body, dict) else None
            # The JSON code separates causes the status alone collapses:
            # 50013 is the permission removed, 50001 is the channel overwrite
            # gone, and a 2FA-required guild whose app owner lacks 2FA fails
            # here too. Blaming one of the three in the message would send the
            # next reader to the wrong screen.
            persist(protected, condemned)
            raise Halt(f"HTTP {st} code {code} on delete after {deleted} "
                       f"deleted. Check, in order: the channel overwrite, the "
                       f"bot's MANAGE_MESSAGES, and whether the guild requires "
                       f"2FA while the app owner has none.")
        else:
            code = body.get("code") if isinstance(body, dict) else None
            print(f"    unexpected HTTP {st} code {code}; leaving condemned")
            failures += 1
            condemned[key] = stamp

    persist(protected, condemned)
    if failures >= MAX_CONSECUTIVE_FAILURES:
        raise Halt(f"{failures} messages in a row went unanswered, after "
                   f"{deleted} deleted. Everything left is still waiting.")

    print(f"\ndeleted {deleted}, rescued {rescued}, unknown {unknown}, "
          f"{len(condemned)} still pending, {len(protected)} latched")
    if deleted or rescued:
        ops(f"pushpin: {deleted} deleted, {rescued} rescued, "
            f"{len(condemned)} waiting, {len(protected)} latched")


if __name__ == "__main__":
    try:
        main()
    except Halt as e:
        # A halt is a refusal to act, not a crash. It exits non-zero so the
        # run goes red and failure-notice.yml posts a line, because a component
        # that silently declines to delete looks exactly like one with nothing
        # to do.
        sys.exit(f"HALT: {e}")
