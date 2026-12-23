[← Watchlist monitor](../README.md)

# Pushpin

Deletes messages older than 30 days from one Discord channel, keeping
everything a webhook posted and everything a human marked with 📌.

It is the only component here that destroys anything. The design record and the
evidence behind every guard are in
[the design doc](superpowers/specs/2026-09-04-pushpin-design.md); this page is
what an operator needs.

## Schedule

`40 3 * * *`, 03:40 UTC daily. The 00:00 to 05:00 window is otherwise empty,
which keeps it clear of the two poll-loop workflows that hold a runner for
about 45 minutes each between 07:00 and 23:59.

Punctuality does not matter here, which is unusual for this repo. Its runs
landed 1 to 23 hours late over the eight weeks to 2026-12-22, a median of 8.
Against a 30-day threshold a full day is 3% of the window, and a dropped run
means a message dies tomorrow instead of today.

## How to keep a message

**React to it with 📌.** Once any live run sees the mark, the message is recorded
in `pushpin_state.json` permanently, so removing the reaction later does not
expose it again. Pinning works too.

Two honest limitations, both worth knowing before you rely on the mark:

**It does not work inside threads.** Discord blocks adding reactions to an
archived thread, the maximum auto-archive is 7 days, and the threshold here is
30, so every thread message that ever reaches this sweep is in an archived
thread. Pushpin never sweeps inside threads for that reason, but if that ever
changes, the mark cannot be applied there.

**Anyone who can see the channel can pile onto an existing 📌.** Discord's
`ADD_REACTIONS` permission does not apply to reacting with an emoji already on
a message. Reactor identity is deliberately not checked: an over-broad
protector list costs a message surviving that could have been swept, while an
identity check costs a marked message being deleted, and those are not
comparable.

## What is kept

In the order the code checks them. Every ambiguity keeps.

| Rule | Why |
|---|---|
| Latched | Seen carrying 📌 on any past run |
| `webhook_id` present | The monitor's own record |
| 📌 in the message's reactions | The live mark |
| Pinned, or in the pin list | Checked twice, independently |
| 20 or more distinct reactions | At Discord's cap, so a human physically cannot add 📌 |
| Anchors a thread | Deleting the anchor orphans the thread |
| Type not in `{0, 19, 20, 23}` | System messages, joins, boosts, thread notices |
| Newer than 31 days | Age plus a grace day |

Each message is read again immediately before its delete, so a pushpin, a pin or
a thread added while a long run is working still saves it.

**Type 19 is a reply and type 20 is a slash-command message.** Both are ordinary
user messages, and this channel measured 10% replies, so the intuitive
`type == 0` rule would silently skip a tenth of real conversation while
reporting a complete sweep.

## What you cannot do

**You will never be able to review what was deleted.** Discord's audit entry for
a message delete carries a channel id and a count: no ids, no content, kept 45
days. This component adds nothing to that, deliberately: the Actions log on this
repo is world-readable, so it logs verdict counts and a bucketed age histogram
and never per-message ids or ages, either of which reconstructs a timeline of
activity in a private channel.

A dry run shows you that the **rule** is right. Nothing will ever show you what
went. If a message matters, copy it somewhere else rather than trusting the
mark.

## Running it

```bash
gh workflow run "Pushpin" -f dry_run=true
```

Never run `pushpin.py` locally. It reads secrets that exist only in Actions and
a live run deletes real messages.

To check the bot's permissions are still scoped to the one channel, which
Discord provides no first-party view of:

```bash
gh workflow run "Pushpin scope probe"
```

## Rollout, in three stages

**Stage 2 since 2026-10-01. The cron is still dry. A dispatch with the box
unticked is LIVE and permanently deletes messages.**

Stage 1 was the hardcoded literal `"true"`, which could not delete under any
circumstances. It earned its keep: 27 dry runs, and the first eligible day
exposed a cap deadlock that a live run would have hit instead.

1. ~~Hardcoded `"true"`.~~ Done, 2026-09-05 to 2026-10-01.
2. **`${{ github.event_name == 'schedule' && 'true' || inputs.dry_run }}`.**
   Where it is now. Cron dry, dispatch can go live and be watched.
3. **`${{ inputs.dry_run }}`.** The house pattern. Cron is live. Only after a
   supervised live dispatch has been read and the backlog has drained.

Do not write `${{ inputs.dry_run || 'true' }}`: an unticked box is boolean
false, which is falsy there, so a live dispatch would silently stay dry and
stage 2 would be unreachable.

### Going live

Nothing can be deleted by the first live run. It only condemns, and a condemned
message waits at least 20 hours. The first run condemns the whole backlog, so
it needs the emergency stop raised, on the dispatch and not in the file:

```bash
gh workflow run "Pushpin" -f dry_run=false -f max_new=12000
```

The second, 20 hours or more later, deletes. Bound it, and read its log:

```bash
gh workflow run "Pushpin" -f dry_run=false -f max_deletes=200
```

Then stage 3. No run deletes more than 200, by the owner's decision on
2026-12-23, and about 125 messages a day newly pass the threshold. So the
backlog of 10,917 shrinks by only about 75 a night and takes roughly five
months to clear, oldest first. **While it does, messages well past 31 days are
still in the channel, and that is the limit working rather than a fault.**

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DISCORD_BOT_TOKEN` | | Bot token. Never `MANAGE_THREADS`. |
| `PUSHPIN_CHANNEL_ID` | | The one channel, named explicitly. |
| `PUSHPIN_HASH_KEY` | | Keys the hashes in the state file. Never rotate it. |
| `PUSHPIN_AGE_DAYS` | 30 | |
| `PUSHPIN_GRACE_DAYS` | 1 | Buys a human time to mark near the boundary. |
| `PUSHPIN_CONDEMN_HOURS` | 20 | Buys the operator time to notice. Floored at 1. |
| `PUSHPIN_MAX_NEW` | 1000 | The emergency stop. Halts a live run that would newly condemn more than this. |
| `PUSHPIN_MAX_DELETES` | 200 | Most one run deletes, oldest first. The rest waits. 200 is also the ceiling: a larger value is cut to it. |
| `PUSHPIN_TIME_BUDGET_MIN` | 300 | Stops deleting after this long and saves. Must stay under the step timeout. |
| `PUSHPIN_DRY_SAMPLE` | 25 | How many a dry run puts through the reaction check. |

Every one of these is read through `env_int`, which treats an EMPTY value as
the default. That matters because `${{ inputs.x }}` renders empty on a schedule
event, and `int("")` raises: wiring any of them to a dispatch input without it
would crash every cron run at import, before a single guard ran.

## When it halts

A halt is a refusal to act, not a crash. It exits non-zero so the run goes red
and `failure-notice.yml` posts a line, because a sweeper that silently declines
to delete looks exactly like one with nothing to do.

| Halt | What to check |
|---|---|
| `webhook_id ... condemned` | The webhook exemption broke. Nothing was deleted. |
| `no readable protected list` | `pushpin_state.json` is damaged. Do not delete it: restore it. |
| `pin list is truncated` | More than 50 pins. The keep-set would be short. |
| `missing in the target channel` | Channel overwrites changed. |
| `holds ADMINISTRATOR` | Every overwrite is bypassed and the scoping is inert. |
| `over the ... emergency stop` | Far more messages became eligible in one run than a normal night. Expected on the first run or after about a week of missed ones; otherwise suspect the classifier. It repeats every night, with nothing deleted, until one dispatch clears it: `-f dry_run=false -f max_new=` a little above the number in the halt line. **A LIVE run halts; a dry run reports and continues.** |
| `in a row went unanswered` | Discord refused ten candidates running. The next run carries on. |
| `HTTP 403 code ...` | In order: the channel overwrite, `MANAGE_MESSAGES`, then whether the guild requires 2FA while the app owner has none. |

## The emergency stop, and the two deadlocks before it

It bounds a logic bug: if the classifier suddenly condemns the channel, a live
run stops rather than acting on it.

It used to count everything waiting, against 200. That deadlocked twice. On
2026-09-29 the halt sat before the `DRY_RUN` exit, so practice runs went red
every night. With that fixed, a live run would still have refused to start,
because a backlog over the limit can only shrink by the deletes the limit was
blocking: 545 were waiting on 2026-10-01 and 10,901 on 2026-12-22.

It now counts only messages **newly** condemned in one run. The sixteen nightly
runs to 2026-12-22 added about 125 a day and never more than 313 at once, so
1000 leaves room for several missed nights.

## What the state file says

This repo is public and a Discord message id contains the time it was sent, so
a list of ids is a timeline of a private channel. `pushpin_state.json`
therefore holds hashes keyed with `PUSHPIN_HASH_KEY`, a random secret used for
nothing else. The channel id would not do, because every member has it.
**Never change that key: it orphans every latch in the file.** GitHub cannot
show a secret again, so a copy is kept in the local backup folders as
`pushpin-hash-key.txt`.

## Tests

```bash
python -u test_pushpin.py
python -u test_pushpin.py --sweep   # each mutation must redden a check
```

The sweep is the part that matters. It applies each named one-line change to
`pushpin.py` in its own temporary directory and asserts every one turns a check
red, because a test that has never failed proves nothing. Both run in CI.

It has already earned that: on its first run it reported 0 of 14 mutations
reddening anything, which looked like fourteen unfailable checks and was
actually a harness bug (`PYTHONPATH` loses to the script's own directory at
`sys.path[0]`, so no mutant was ever imported). After that was fixed, one
genuine unfailable check remained: the `ADMINISTRATOR` fixture granted only the
admin bit, so removing the guard still halted on the missing-permissions check
and the assertion was "halts" rather than "halts for this reason".
