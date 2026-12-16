# Follow renamed guide IDs — design

## Why

The EPG supplier now and then renames its channels: the ID changes, and often the display name changes a
little too (`BBCOne.uk` "BBC One" → `BBC.One.HD.uk` "BBC One HD"). Each channel the operator had pointed at
the old ID then loses its guide data and turns red. Today the only fix is to go through every one of those
channels and pick the new ID by hand. The operator wants GuideForge to follow these renames by itself.

## Goals

- During a sync, a channel whose guide ID has disappeared is moved to that channel's new ID, when the new
  ID can be identified with confidence. The edition published by that same sync already includes the fix.
- The operator can see what was moved, so that any wrong match can be spotted.

## Non-goals

- Matching channels that were already red before the sync. Their old guide entry is gone, so there is
  nothing left to compare. The operator re-picks those once, by hand.
- Guide-only mode (no playlist). There the guide's IDs are the channels themselves, and the field is read-only.
- Full rebrands where nothing in common survives (`Dave` → `U&Dave`).

## Anti-goals

- Quietly attaching the wrong guide. When a match is unclear, the channel stays red, as it does today.

## Approaches

1. **Match on cleaned-up IDs and display names** (chosen). Old and new guide entries are compared after
   ignoring capitals and punctuation, and then also quality tags such as HD, FHD, UHD, SD, 4K and HEVC.
   This catches the usual supplier changes, is small, adds no time to a sync, and only acts on a single
   clear match. Its limit: a full rebrand stays red.
2. **Match by schedule.** Compare the programmes each old and new guide channel carries. This catches any
   rename, but it means a second full read of the old guide on every sync, which is slow on a Pi with a
   large guide. It is more code, and regional variants such as BBC One London and BBC One Scotland carry
   near-identical schedules, so it would still need the names to decide. It is the upgrade path if
   rebrands turn out to be common.
3. **Similarity scoring** (how alike two names look). Dropped. ITV1 and ITV2, or Sky Sports F1 and F2,
   score as near-identical, so it would confidently pick the wrong channel.

## Design

**Where.** In `db.set_epg_channels`, which already replaces the old guide list with the new one in a
single transaction. That is the only point where both lists are at hand.

**Which channels.** A channel takes part when two things hold:
- its effective ID (`COALESCE(tvg, up_tvg)`) matched an old guide entry, ignoring case
- that ID is absent from the new guide, ignoring case

Every other channel is left alone.

**Matching.** Build these keys for each guide entry, strictest first:

1. the ID with case and punctuation removed (`BBCOne.uk` and `bbc.one.uk` both become `bbconeuk`)
2. the display name, cleaned the same way
3. the ID with quality tags also removed (`BBC.One.HD.uk` becomes `bbconeuk`)
4. the display name with quality tags also removed

For each vanished old entry, take the first key whose value matches exactly one **successor**. A successor
is a new entry whose ID was not in the old list, because a rename means one ID goes and another appears. A
channel missing for a day is therefore never moved to a sibling that was there all along: for example,
BBC One London is never moved to BBC One Scotland when both are just called "BBC One". If no key gives a
single match, nothing changes.

Digits are kept, so `+1` and other timeshift channels never collapse into the main channel:
"BBC One +1" becomes `bbcone1`.

**Applying it.** Matching channels get `tvg = <new id>`. That is the same override the operator would set
by hand, so the editor shows it as edited, with the upstream value in its tooltip.

**Showing it.** `db.set_epg_channels` returns the old → new pairs. The sync saves the count, and the first
20 pairs, in its status. The editor polls that status every second, so a renamed ID scheme with thousands of
moves must not travel with it. The sync dialog's finished line reports them, for example "Followed 3
renamed guide IDs: a → b, … and 1 more." Each pair is also logged.

**Scale.** The channels are read once per sync and updated by primary key, so a supplier renaming its whole
ID scheme (tens of thousands of IDs) stays fast. One UPDATE per rename would scan every channel once per
rename, which took 45 s for 20,000 channels on a fast machine.

**Check.** One test runs two syncs: first an old guide, then a new guide with a renamed ID and name. It
asserts that the channel follows the rename. It also asserts that a case with two equally good candidates
leaves the channel unchanged.

## Left to the builder

- The exact list of quality tags.
- The wording and layout of the line in the sync dialog.
- Whether the pure matching function lives in `db.py` or `transform.py`.
