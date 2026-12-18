# Playlist guide fallback, labelled guide IDs, full reset — design

Agreed in conversation, 2026-12-18.

## Why

The operator pays for a premium EPG, but it doesn't cover every channel. Those channels show no guide,
even though the provider behind the playlist ships an extensive guide of its own that GuideForge never
reads. The operator wants:

- the provider's guide used for every channel, except where the premium guide has data for it
- to see, when picking a Guide ID, which of the two guides an ID comes from
- a way to start over: pull everything fresh, as if no edits had ever been made in GuideForge

TiviMate is set to show 1 day of guide, so gaps in time don't matter.

## Names

- **Premium guide**: the XMLTV address under Source (`upstream_url`). Its handling today stays as it is.
- **Playlist guide**: the provider's own XMLTV guide.
- In the editor, the two are labelled **Premium** and **Playlist**.

## Goals

1. **The playlist guide is fetched on every sync, with no new setting.**
   - With an Xtream login, the address is `{server}/xmltv.php?username=…&password=…`.
   - With an M3U link, it is the `url-tvg` (or `x-tvg-url`) on the playlist's `#EXTM3U` line. When that
     holds several comma-separated addresses, the first http(s) one is used.
   - With neither, there is no playlist guide.
   - The download is kept as `DATA/playlist-guide.cache`, next to `upstream.cache`.
2. **Each guide ID resolves to one guide.**
   - An ID resolves to the premium guide if the premium guide has at least one programme for it. Otherwise
     it resolves to the playlist guide, if that guide has at least one programme for it. Otherwise it
     resolves to nothing.
   - Matching ignores letter case, and an exact spelling wins, as today. The resolved ID is published
     spelled the guide's way.
   - Resolution depends on the ID alone, never on which channel asks. So a published ID never mixes
     programmes from both guides.
3. **Each channel takes the first of these that resolves.**
   - First, its Guide ID (your override, or the provider's ID if you haven't set one).
   - Then, the ID its provider gives it.
   - If neither resolves, the channel is published as today, with no guide data, and shows red in the editor.
   - The playlist's `tvg-id` and the guide's `<channel id>` are both the resolved ID, so players match them.
4. **The Guide ID dropdown labels each ID with its guide.**
   - Each ID appears once, labelled with the guide it resolves to: `BBC One · Premium`, `BBC One HD · Playlist`.
   - An ID that resolves to nothing says so: `BBC One HD · Premium, no programmes`.
5. **The editor shows what a channel actually gets.**
   - Red means neither of the channel's IDs resolves.
   - The Guide ID field's tooltip names the guide and the ID in use, e.g. "Guide data: Playlist, under BBCOne.uk".
     This matters most when an override falls back to the provider's ID.
6. **The Sync record and the sync dialog split the counts by guide.**
   - Guide size becomes "X gzipped, from Y premium + Z playlist".
   - Contents becomes "N channels, M with guide data (a premium, b playlist), P programmes".
   - The sync dialog lists the new steps: downloading the playlist guide, reading the playlist guide.
7. **There is a Full reset button.**
   - It sits on the Source tab, under Reset guide matches, in a section headed "Start over".
   - It asks first. The confirmation names what goes and what stays, says players get the provider's whole
     live list at their next refresh, and says there is no undo.
   - It runs a sync that drops the whole line-up before importing the channels: names, numbers, logos,
     Guide IDs, on/off, groups, group order and channel order.
   - The line-up is then rebuilt exactly as on a first sync. That means the provider's channels, groups and
     order, with every channel switched on. The sync publishes the result, as every sync does.
   - Source settings and viewers, including viewers' own logins, are kept.
   - It reports no followed renames: any it followed were on channels it then dropped.

## Non-goals

- Filling gaps in time between the two guides.
- Following renamed IDs in the playlist guide. Its IDs arrive with the channel list, so they stay current
  by themselves.
- Judging freshness. A premium channel whose only programmes are in the past still counts as having data.
- A setting to turn the playlist guide off. Add one if the download turns out slow on the Pi.
- Undo for Full reset. Resetting Source settings or viewers.

## Anti-goals

- **Programmes from both guides under one published ID**: players would show doubled programmes.
- **A Full reset that fails halfway**: it must never leave an empty or partial line-up. If any download it
  needs fails, the current line-up stays untouched and published.
- **A playlist guide that blocks the sync**: a failure there must not hold back the channel list or the
  premium guide.

## Constraints

- Guides of any size are streamed (`xmltv.iter_elements`), never loaded whole. Each guide is read once per
  sync, plus once more when publishing.
- The app runs as a single worker, and syncs are serialised by `sync._lock`.
- A channel with guide data carries the same ID in the published playlist and the published guide.

## Approaches

Every part had one sensible way to build it. The alternatives were rejected for these reasons:

- **Where the playlist guide comes from.** Chosen: work the address out from the login, or read it from the
  M3U header.
  - A new address field under Source was rejected. It is one more thing to fill in, and the provider already
    says where its guide lives.
- **Combining the guides.** Chosen: keep both downloads, resolve each ID to one guide, and stream each guide's
  programmes for its own IDs when publishing.
  - Merging the two files into one at sync time was rejected. It throws away which guide an ID came from,
    and the dropdown needs that. It would also cost a third full write.
  - Filling in programme by programme was rejected. It's only needed for gaps in time, which are out of scope.
- **When Full reset drops the line-up.** Chosen: inside the sync, after the channel list has downloaded and
  just before it is imported.
  - Wiping first and then syncing was rejected. If the provider were down, players would get an empty
    line-up, which is an anti-goal.

## Design

- **Reading a guide** (`xmltv.read_channels`): each channel also gets `programmes`, the number of
  `<programme>` elements naming it, counted in the same pass.
- **Storage** (`db`):
  - `epg_channels` gains `programmes`. Rows written before the upgrade count as having programmes until the
    next sync replaces them.
  - The playlist guide's channels go into a table of the same shape, replaced on each successful read.
    There is no rename following on it.
  - One function resolves IDs as Goals 2–3 describe. `layout()` uses it, and each published row carries its
    guide (`src`). It also produces the list the editor gets, one entry per ID with its resolved guide and
    whether it has programmes.
- **Sync** (`sync._refresh`):
  - The order is: premium guide (as today) → channel list → if it is a Full reset, drop channels and groups
    → import channels → playlist guide.
  - A failed playlist guide download, or one with no `<channel>` elements, keeps the last good cache and
    table. It is logged and recorded in the status as `playlist_guide_error`. The sync carries on.
  - The Sync record shows that error in its Last error row, worded as a warning, when the sync itself
    succeeded.
- **Publishing** (`transform.build`): takes the two cache files and streams each one's programmes for the
  published IDs that resolved to it. Channels come first, as now. A guide is published whenever either cache
  is present.
- **API**:
  - `GET /api/channels` → `guide` becomes `[id, name, src, has_programmes]` per ID.
  - `POST /api/reset` (202) starts a Full reset sync. It refuses with 400 when nothing is configured, like
    `/api/sync`, and with 409 while a sync is under way.
- **Editor** (`index.html`):
  - The datalist labels come from the `guide` list.
  - The red check and the tooltip use the same list, trying the Guide ID and then the provider's ID.
  - The Full reset button follows the sync in the existing dialog, and the line-up reloads when it finishes.
    While a sync runs, the button is disabled with a tooltip saying why.
- **README**: describe the playlist guide fallback, the labels and Full reset.
- **Tests** (`tests/test_guideforge.py`): the fake provider also serves `xmltv.php`. One test covers
  resolution, the fallback from an override to the provider's ID, the dropdown entries, the M3U `url-tvg`
  header, and a playlist guide failure not stopping the sync. One test covers Full reset: edits gone, groups
  in the provider's order, every channel on, viewers and settings kept, and a reset with the provider down
  leaving the line-up as it was.

## Left to the builder

- Whether resolution lives in SQL or in Python over two indexes.
- The exact wording of the confirmation, tooltips and status lines, within what's above.
- The migration mechanics for the new column and table.
