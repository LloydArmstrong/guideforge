# Follow Renamed Guide IDs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** During a sync, a stream channel whose guide ID vanished is re-pointed to that guide channel's renamed ID when exactly one new entry clearly matches.

**Architecture:** A pure `db.renamed(old, new)` finds the moves. `db.set_epg_channels` already swaps the old guide list for the new one, so it applies the moves in that same transaction and returns the ones that touched a channel. `sync._refresh` records them in the status, and the sync dialog lists them.

**Tech Stack:** Python 3.14 stdlib (`re`, `collections`), SQLite, vanilla JS.

**Spec:** `docs/superpowers/specs/2026-12-16-follow-renamed-guide-ids-design.md`

## Global Constraints

- Leave the channel red when no single match exists. Never guess.
- Only stream channels (`url IS NOT NULL`) are moved. Guide-only mode is untouched.
- Digits survive normalising, so "+1" channels never collapse into the main channel.
- Quality tags: `hd fhd uhd sd 4k hevc`.

## Review Focus

- An empty display name must not become a key that matches every other unnamed channel. Covered by asserting `renamed([("a.uk", "")], [("b.uk", ""), ("c.uk", "")]) == {}`.
- An ID that only changed case is not a rename: the layout already matches it. Covered by the `C.US` case in the sync test.
- Two candidates equally good at every key leave the channel as it was. Covered by the `zz.uk` case in the sync test.
- A timeshift sibling must not be taken for the main channel. Covered by `France 2 +1` in the sync test.

---

### Task 1: Follow renames on sync, and show them

**Files:**
- Modify: `app/db.py` (`set_epg_channels`, new `renamed`, `_keys`)
- Modify: `app/sync.py` (`_refresh`)
- Modify: `app/static/index.html` (`renderSync`, done phase)
- Test: `tests/test_guideforge.py` (new `test_guide_renames`, `upstream()` accepts `(id, name)` tuples)

**Interfaces:**
- Produces: `db.renamed(old: list[tuple[str, str]], new: list[tuple[str, str]]) -> dict[str, str]` and `db.set_epg_channels(chans) -> dict[str, str]`, the old → new moves that touched a channel. Status key: `renamed_guide_ids`, a list of `[old, new]` pairs.

- [ ] **Step 1: Write the failing test** `test_guide_renames`, run after `test_viewer_login` so that it reuses the Xtream setup.
  - Pure asserts on `db.renamed`: an ID-only change (`BBCOne.uk` → `BBC.One.uk`) and the empty-name case from Review Focus.
  - Sync 1 guide: `d.fr` "France 2", `zz.uk` "Mystery", `c.us` "CNN".
  - Sync 2 guide: `France2.HD.fr` "France 2 HD", `d1.fr` "France 2 +1", `zz1.uk` "Mystery HD", `zz2.uk` "Mystery FHD", `C.US` "CNN".
  - Assert: channel 101's `tvg == "France2.HD.fr"`, 102's `tvg == "zz.uk"`, 103's `tvg is None`, and `status["renamed_guide_ids"] == [["d.fr", "France2.HD.fr"]]`.
- [ ] **Step 2: Run** `.venv/bin/python tests/test_guideforge.py`. Expected: fails with `AttributeError: renamed`.
- [ ] **Step 3: Implement** `_keys(id, name)`, which returns 4 keys in this order: ID, name, ID without quality tags, name without quality tags. Each key is the lowercase alphanumeric runs joined together. `renamed` then takes the first non-empty key that has exactly one new candidate. It only considers old IDs that are absent from the new list, compared case-insensitively. `set_epg_channels` runs `UPDATE channels SET tvg = new WHERE url IS NOT NULL AND lower(COALESCE(tvg, up_tvg)) = lower(old)` and keeps the moves whose rowcount is above zero. `_refresh` saves `renamed_guide_ids` and logs each move. The dialog's done line adds "Followed N renamed guide IDs: old → new, …".
- [ ] **Step 4: Run** `.venv/bin/python tests/test_guideforge.py`. Expected: `ok`.
- [ ] **Step 5: Commit** the spec, the plan and the code on `follow-guide-renames`.
