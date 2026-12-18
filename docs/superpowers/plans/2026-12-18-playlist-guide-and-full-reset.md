# Playlist Guide Fallback, Labelled Guide IDs, Full Reset Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fetch the provider's own guide and use it wherever the premium guide has no programmes, label every Guide ID with its guide, and add a Full reset that rebuilds the line-up from scratch.

**Architecture:**
- **Storage.** The playlist guide is downloaded beside the premium one and stored in a `playlist_guide` table shaped like `epg_channels`. Both tables gain a per-channel programme count.
- **Resolution.** One SQL ranking turns any guide ID into one guide: premium with programmes, then playlist with programmes. `layout()` and the editor's ID list both use it.
- **Publishing.** `transform.build` streams each cache's programmes for the IDs that resolved to it.
- **Full reset.** A sync with `reset=True` drops channels and groups just before importing the fresh channel list.

**Tech Stack:** Python 3.14 stdlib, SQLite 3.54, lxml, FastAPI, vanilla JS. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-18-playlist-guide-and-full-reset-design.md`

**Before Task 1:** `git fetch && git switch -c playlist-guide origin/main`. PR #4 is merged, so `origin/main` has Reset guide matches and the version line. Commit the spec and this plan as the branch's first commit.

**Tests:** `.venv/bin/python tests/test_guideforge.py`. It prints `ok` when every test passes. New test functions go at the end of the file and are added to the `__main__` list, after `test_version`. They must not depend on the order of the earlier tests beyond what they set up themselves.

## Global Constraints

- Editor labels are exactly `Premium` and `Playlist`. A dropdown label is `"{name} · {Premium|Playlist}"`, with `", no programmes"` appended when the ID resolves to nothing. An empty name drops the `"{name} · "` part.
- Sync record copy:
  - `"{X} gzipped, from {Y} premium + {Z} playlist"`. Leave out either source the status has no size for.
  - `"{N} channels, {M} with guide data ({a} premium, {b} playlist), {P} programmes"`.
- Sync step names:
  - Existing names stay as they are: `"downloading the guide"`, `"reading the guide"` and the rest.
  - New: `"downloading the playlist guide"`, `"reading the playlist guide"`.
- Status keys:
  - `upstream_bytes` (premium, as today), `playlist_guide_bytes`, `guide_channels` (total, as today), `premium_channels`, `playlist_channels`.
  - `playlist_guide_error` (str or None).
- Playlist guide cache: `db.PLAYLIST_GUIDE = DATA / "playlist-guide.cache"`.
- Full reset keeps every `settings` row and every `tokens` row, including viewers' own logins.
- A playlist guide failure never sets `status["error"]` and never stops the sync.

## Review Focus

- **An existing install upgrading.** `epg_channels` has no `programmes` column, and the stored status lacks the new keys. After `db.init()` the old rows count as having programmes, and the editor shows no `undefined` or `NaN`. Test in Task 1. Hand check in Task 3.
- **The provider's `xmltv.php` answers with an error page or a refused login.** The sync still succeeds and keeps the last good playlist guide. Test in Task 1.
- **The same ID in both guides, spelled in a different case** (`d.fr` premium, `D.FR` playlist). One guide wins, and its programmes are never doubled. Test in Task 2.
- **A big line-up after a Full reset**, with every channel on. Tens of thousands of channels must still resolve quickly. Timing test in Task 2.
- **Full reset pressed while a sync is running** (Sync now, or the schedule). It is refused and never queued. Test in Task 4.

---

### Task 1: Fetch and store the playlist guide

**Files:**
- Modify `app/xmltv.py` (`read_channels`), `app/xtream.py`, `app/m3u.py`, `app/db.py`, `app/sync.py` (`_refresh`).
- Test: `tests/test_guideforge.py`. Change the `Provider` handler and the `upstream()` and `provider()` helpers, and add `test_playlist_guide`.

**Interfaces:**
- Produces:
  - `xmltv.read_channels(path) -> list[dict]`, with keys `id, name, icon, lcn, xml, programmes: int`. It now returns a list, because the counts are only known at the end of the file.
  - `xtream.guide_url(server: str, username: str, password: str) -> str`
  - `m3u.guide_url(path: Path) -> str | None`
  - `db.PLAYLIST_GUIDE`
  - `db.set_playlist_guide(chans: list[dict]) -> None`
  - The tables `epg_channels(id, name, xml, programmes)` and `playlist_guide(id PRIMARY KEY, name, xml NOT NULL, programmes INTEGER NOT NULL DEFAULT 1)`. Index `playlist_guide_lower` on `lower(id)`.

- [ ] **Step 1: Extend the test helpers.**
  - `upstream(*chans, file="guide.xml.gz", empty=())`: IDs in `empty` get a `<channel>` but no programmes. It returns `url(file)`. Existing calls are unchanged.
  - `provider(password="pass", guide=None)`: when `guide` is set, the first line is `#EXTM3U url-tvg="{guide}"`.
  - `Provider.do_GET`: `/xmltv.php` with the right login serves `WWW / "provider-guide.xml.gz"`. With a wrong login it answers 403.

- [ ] **Step 2: Write `test_playlist_guide` (storage part).**

```python
def test_playlist_guide():
    assert xtream.guide_url("http://h:8080", "u", "pa ss") == "http://h:8080/xmltv.php?username=u&password=pa%20ss"
    header = WWW / "header.m3u"
    for first, found in [('#EXTM3U url-tvg="http://a/e.xml.gz,http://b/x.xml"', "http://a/e.xml.gz"),
                         ('#EXTM3U x-tvg-url="https://c/g.xml"', "https://c/g.xml"),
                         ('#EXTM3U url-tvg="ftp://no"', None), ("#EXTM3U", None)]:
        header.write_text(first + "\n#EXTINF:-1,A\nhttp://h/1.ts\n")
        assert m3u.guide_url(header) == found

    db.put("xtream_url", url(""))
    db.put("xtream_user", "user")
    db.put("xtream_pass", "pa ss")
    db.put("upstream_url", upstream(("d.fr", "France 2"), ("c.us", "CNN"), empty=["c.us"]))
    upstream(("D.FR", "France 2 (provider)"), ("c.us", "CNN (provider)"), ("m.uk", "Mystery (provider)"),
             ("e.uk", "Empty (provider)"), file="provider-guide.xml.gz", empty=["e.uk"])
    sync.sync()
    status = db.get("status")
    assert status["error"] is None and status["playlist_guide_error"] is None, status
    assert status["playlist_guide_bytes"] > 0 and db.PLAYLIST_GUIDE.exists()
    with db.connect() as con:
        assert dict(con.execute("SELECT id, programmes FROM epg_channels").fetchall()) == {"d.fr": 2, "c.us": 0}
        assert dict(con.execute("SELECT id, programmes FROM playlist_guide").fetchall()) == {
            "D.FR": 2, "c.us": 2, "m.uk": 2, "e.uk": 0}

    # an error page from the provider's guide: the sync still succeeds and keeps the last good copy
    (WWW / "provider-guide.xml.gz").write_bytes(b"<html>502</html>")
    sync.sync()
    status = db.get("status")
    assert status["error"] is None and "playlist guide" in status["playlist_guide_error"], status
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM playlist_guide").fetchone()[0] == 4

    # an M3U provider names its guide on its first line
    db.put("xtream_pass", "")
    upstream(("m.uk", "Mystery (provider)"), file="provider-guide.xml.gz")
    db.put("playlist_url", provider(guide=url("provider-guide.xml.gz")))
    sync.sync()
    with db.connect() as con:
        assert [r[0] for r in con.execute("SELECT id FROM playlist_guide")] == ["m.uk"]
    db.put("xtream_pass", "pa ss")

    # an install from before programme counts: its guide rows count as having programmes until the next sync
    with db.connect() as con:
        con.execute("ALTER TABLE epg_channels DROP COLUMN programmes")
    db.init()
    with db.connect() as con:
        assert {r[0] for r in con.execute("SELECT programmes FROM epg_channels")} == {1}
```

- [ ] **Step 3: Run it.** Run `.venv/bin/python tests/test_guideforge.py`. Expected: `AttributeError` for `xtream.guide_url`.

- [ ] **Step 4: Implement.**
  - **`xmltv.read_channels`.** In the same `iter_elements` pass, count `programme` elements by their `channel` attribute. Return the channel dicts with `programmes` set from the counts.
  - **`xtream.guide_url`.** Quote the username and password the same way `call` does.
  - **`m3u.guide_url`.** Read only the first line through `xmltv.open_xml`. Take `url-tvg`, else `x-tvg-url`. Split it on `,` and return the first stripped entry whose scheme is `http` or `https`.
  - **`db` schema.**
    - Add `programmes INTEGER NOT NULL DEFAULT 1` to `epg_channels` in `SCHEMA`.
    - In `init()`, add an `ALTER TABLE epg_channels ADD COLUMN programmes INTEGER NOT NULL DEFAULT 1` when the column is missing. Follow the `tokens` pattern, and run it after `SCHEMA`.
    - Add the `playlist_guide` table and its index to `SCHEMA`.
  - **`db` writes.**
    - The `set_epg_channels` insert writes `programmes` too.
    - `set_playlist_guide` deletes every row, then inserts `chans`.
  - **`sync._refresh`.** The two channel branches currently each call `import_channels`; make them set `entries` and `playlist` and call `import_channels` once. Task 4 relies on that single call. Then:
    - Work out the guide address. With a login, use `xtream.guide_url(*login)`. With an M3U link, use `m3u.guide_url(tmp)`, read before `tmp` is unlinked. Otherwise there is none.
    - With no address, `set_playlist_guide([])` and unlink `PLAYLIST_GUIDE`.
    - With an address, run steps `"downloading the playlist guide"` and `"reading the playlist guide"`. Download to `PLAYLIST_GUIDE.with_suffix(".part")`, read the channels, and raise `ValueError("the playlist guide returned no <channel> elements")` when there are none.
    - On success, replace the cache, call `set_playlist_guide`, and set `_status(playlist_guide_bytes=size, playlist_guide_error=None)`.
    - Wrap the whole step in `try/except Exception`. The handler logs a warning, sets `_status(playlist_guide_error=f"playlist guide: {e}")`, and deletes the `.part`.

- [ ] **Step 5: Run the suite.** Expected: `ok`.

- [ ] **Step 6: Commit.** Message: `Fetch the provider's own guide on every sync`.

### Task 2: Resolve each guide ID to one guide and publish from both

**Files:**
- Modify `app/db.py` (`layout`, plus the new resolver), `app/transform.py` (`build`), `app/sync.py` (`_build`).
- Test: add the publishing part to `test_playlist_guide`, after the storage part.

**Interfaces:**
- Consumes: the tables from Task 1, and `db.PLAYLIST_GUIDE`.
- Produces:
  - `db.layout()` rows gain `src: "premium" | "playlist" | None`. `tvg` is now the resolved ID. Otherwise it is `COALESCE(tvg, up_tvg, '')`, as today.
  - `db._RANK: str`, the ORDER BY terms that Task 3 reuses.
  - `transform.build(sources: dict[str, Path], dst: Path, layout: list[dict]) -> dict`, where `sources` maps `"premium"`/`"playlist"` to cache paths.

- [ ] **Step 1: Write the test (publishing part).** It continues from the end of the storage part, with the Xtream login back in place.

```python
    upstream(("D.FR", "France 2 (provider)"), ("c.us", "CNN (provider)"), ("m.uk", "Mystery (provider)"),
             ("e.uk", "Empty (provider)"), file="provider-guide.xml.gz", empty=["e.uk"])
    ids = ["101", "102", "103", "104"]
    db.update_channels(ids, {"enabled": True, "tvg": None, "name": None})
    db.update_channels(["102"], {"tvg": "m.uk"})     # an override the playlist guide answers
    db.update_channels(["103"], {"tvg": "gone.uk"})  # an override nothing answers: falls back to c.us
    db.update_channels(["104"], {"tvg": "e.uk"})     # listed, but no programmes anywhere
    sync.sync()
    tv, chans, progs = guide()
    assert sorted(chans) == ["c.us", "d.fr", "m.uk"]
    assert {i: progs.count(i) for i in chans} == {"c.us": 2, "d.fr": 2, "m.uk": 2}  # never doubled
    names = {c.get("id"): c.findtext("display-name") for c in tv.iter("channel")}
    assert names["d.fr"] == "France 2" and names["c.us"] == "CNN (provider)"  # premium first, then playlist
    tvg = {s.rsplit("/", 1)[1].split(".")[0]: i.split('tvg-id="')[1].split('"')[0] for i, s in playlist() if 'tvg-id="' in i}
    assert (tvg["101"], tvg["102"], tvg["103"], tvg["104"]) == ("d.fr", "m.uk", "c.us", "e.uk")
    st = db.get("status")
    assert (st["guide_channels"], st["premium_channels"], st["playlist_channels"]) == (3, 1, 2)

    # a big line-up resolves quickly
    many = [{"id": f"x{i}", "grp": "Many", "url": f"http://x/{i}", "extra": None, "up_name": "",
             "up_icon": None, "up_lcn": None, "up_tvg": f"m{i}.uk"} for i in range(20000)]
    db.import_channels(many, playlist=True)
    started = time.monotonic()
    db.layout()
    assert time.monotonic() - started < 5, "resolving guide IDs must not scan the guides once per channel"
```

- [ ] **Step 2: Run it.** Expected: an AssertionError on `names["c.us"]` or on the status keys.

- [ ] **Step 3: Implement.**
  - **The resolver.** In `db`, add `_RANK = "programmes = 0, src = 'playlist'"`. Add `_resolve(con, wanted: str | None) -> sqlite3.Row | None`, which queries both tables with a `UNION ALL` (columns `src, id, name, xml, programmes`):

    ```sql
    WHERE lower(id) = lower(:wanted) ORDER BY {_RANK}, id != :wanted LIMIT 1
    ```

    It returns the row only when that row's `programmes > 0`. An empty or `None` `wanted` returns `None` without a query. Keep each half of the union filtered on `lower(id)`, so both `lower(id)` indexes are used.
  - **`layout()`.** Select the channel columns it selects today, plus `c.tvg` and `c.up_tvg`, without the guide join. Then, per row, set `hit = _resolve(tvg or up_tvg)`, and if there is no hit and the override differs from `up_tvg`, `hit = _resolve(up_tvg)`.
    - From the hit, set `xml`, `src` and `tvg = hit["id"]`.
    - With no hit, set `xml = src = None` and `tvg = COALESCE(c.tvg, c.up_tvg, '')`.
    - Keep the docstring's case rule.
  - **`transform.build`.** Use a `keep` set per source, made from `row["id"]` of the rows with that `src`. Write the channels first, as now. Then stream the programmes from each path in `sources`, premium first, skipping any path that doesn't exist.
  - **`sync._build`.**
    - Pass `{"premium": db.UPSTREAM, "playlist": db.PLAYLIST_GUIDE}` to `build`.
    - Publish a guide when either cache exists.
    - Add `premium_channels` and `playlist_channels`, counted over the `guide` dict values by `src`, to the status and to the log line.

- [ ] **Step 4: Run the suite.** Expected: `ok`. The renames test (`test_guide_renames`) must still pass. It runs with no playlist guide.

- [ ] **Step 5: Commit.** Message: `Use the playlist guide wherever the premium guide has no programmes`.

### Task 3: Label guide IDs in the editor and split the counts

**Files:**
- Modify `app/db.py` (`epg_channels` becomes `guide_ids`), `app/api.py` (`channels`), `app/static/index.html`, `README.md`.
- Test: add an API check to `test_playlist_guide`, after the line-up has resolved and before the 20,000-channel import.

**Interfaces:**
- Consumes: `db._RANK` from Task 2.
- Produces:
  - `db.guide_ids() -> list[list]`, holding `[id, name, src, has_programmes: bool]`. There is one entry per `lower(id)`, the first one by `_RANK, id`, and the list is ordered by `id`.
  - `GET /api/channels` → `"guide": db.guide_ids()`.

- [ ] **Step 1: Write the test.**

```python
    with TestClient(app) as http:
        listed = {e[0]: e for e in http.get("/api/channels", auth=("admin", "pw")).json()["guide"]}
    assert listed["d.fr"] == ["d.fr", "France 2", "premium", True] and "D.FR" not in listed
    assert listed["c.us"] == ["c.us", "CNN (provider)", "playlist", True]
    assert listed["e.uk"] == ["e.uk", "Empty (provider)", "playlist", False]
```

- [ ] **Step 2: Run it.** Expected: an AssertionError, because `guide` entries have only two fields.

- [ ] **Step 3: Implement the server side.** `guide_ids` takes the same `UNION ALL` and uses `row_number() OVER (PARTITION BY lower(id) ORDER BY {_RANK}, id)`. It returns `programmes > 0` as a bool. Remove `epg_channels()` once nothing calls it.

- [ ] **Step 4: Run the suite.** Expected: `ok`.

- [ ] **Step 5: Implement the editor** (`index.html`).
  - **The ID list.** `guideIds` (a Set) becomes `guideIndex`, a Map from the lower-case ID to `{id, src, has}`, built in `loadChannels`.
  - **Dropdown.** Each datalist option gets `value: id` and a label following the Global Constraints rule.
  - **`paint()`.** Set `use` to the first of `[c.tvg ?? c.up_tvg, c.up_tvg]` whose entry `has` programmes.
    - `noguide` becomes `playlist && guideIndex.size > 0 && !use`.
    - Append `"Guide data: {Premium|Playlist}, under {use.id}"` to the Guide ID field's `title`, on its own line after any override text.
  - **Sync record.**
    - `#size` and `#contents` follow the Global Constraints copy.
    - The done line in `renderSync` gets the same `({a} premium, {b} playlist)` split.
    - A missing status key leaves its part out rather than printing `undefined`.
  - **Last error.** When `st.error` is empty and `st.playlist_guide_error` is set, show `"{sentence(playlist_guide_error)}. Using the last copy."` without the `stop` class.
  - **`syncSteps`.**
    - With a login or `playlist_url`, the two playlist guide steps follow the channel step.
    - The R2 step shows whenever any source is set.

- [ ] **Step 6: Check by hand.**
  - Run the app with the `run` skill against a data dir that a sync has filled.
  - Focus a Guide ID field. The labels read `… · Premium`, `… · Playlist` and `… · Playlist, no programmes`.
  - A channel that falls back to the provider's guide isn't red, and its tooltip names the guide and ID.
  - The Sync record shows both sizes and the split counts.
  - Delete `playlist_guide_bytes` and `premium_channels` from the stored status, reload, and confirm nothing reads `undefined` or `NaN`.

- [ ] **Step 7: Update the README.**
  - In the "A guide that fits" bullet and under "Guide Matching", say that the provider's own guide is fetched too. It fills every channel the premium guide has no programmes for.
  - Say that the Guide ID list labels each ID Premium or Playlist, and that red means neither guide has programmes for the channel.
  - In the Quick Start's Source step, add that the guide address is optional when the provider has its own guide.

- [ ] **Step 8: Commit.** Message: `Label guide IDs Premium or Playlist, and split the guide counts`.

### Task 4: Full reset

**Files:**
- Modify `app/db.py`, `app/sync.py`, `app/api.py`, `app/static/index.html`, `README.md`.
- Test: add `test_full_reset`.

**Interfaces:**
- Consumes: the single `import_channels` call in `_refresh` from Task 1.
- Produces:
  - `db.clear_lineup() -> None`, which deletes every row of `channels` and `groups`.
  - `sync.sync(reset: bool = False)`, `sync._refresh(login, playlist_url, guide_url, reset=False)`, `sync.reset_now() -> None`
  - `POST /api/reset`, which answers 202, or 400 when nothing is configured, or 409 while a sync is running.

- [ ] **Step 1: Write the test.**

```python
def test_full_reset():
    db.put("xtream_url", url(""))
    db.put("xtream_user", "user")
    db.put("xtream_pass", "pa ss")
    db.put("upstream_url", upstream(("d.fr", "France 2"), ("c.us", "CNN")))
    sync.sync()
    db.update_channels(["101"], {"name": "Mine", "tvg": "x.fr", "lcn": "7", "icon": "http://i/x.png", "enabled": False})
    db.rename_group("France", "Français")
    db.set_order(["104", "103", "102", "101"])
    db.add_token("Kept viewer")
    db.set_token_login(next(t["token"] for t in db.tokens() if t["label"] == "Kept viewer"), "viewer", "secret")
    before, tokens = db.channels(), db.tokens()
    settings = {k: db.get(k) for k in ("xtream_url", "upstream_url", "schedule", "public_url")}

    # the provider refuses the login: nothing is wiped, and players keep what they had
    db.put("xtream_pass", "wrong")
    sync.sync(reset=True)
    assert "did not accept" in db.get("status")["error"] and db.channels() == before
    db.put("xtream_pass", "pa ss")

    sync.sync(reset=True)
    st = db.get("status")
    assert st["error"] is None and st["renamed_guide_count"] == 0, st
    assert [(c["id"], c["grp"], c["enabled"]) for c in db.channels()] == [
        ("103", "USA", 1), ("101", "France", 1), ("102", "UK", 1), ("104", "", 1)]
    assert all(c[f] is None for c in db.channels() for f in ("name", "icon", "lcn", "tvg"))
    assert db.groups() == ["USA", "France", "UK", ""]
    assert db.tokens() == tokens and {k: db.get(k) for k in settings} == settings
    assert len(playlist()) == 4 and not db.get("dirty")

    with TestClient(app) as http:
        auth = ("admin", "pw")
        sync.state["running"] = "downloading the guide"  # a sync under way
        assert http.post("/api/reset", auth=auth).status_code == 409
        sync.state["running"] = None
        assert http.post("/api/reset", auth=auth).status_code == 202
        while sync.state["running"]:
            time.sleep(0.01)
```

- [ ] **Step 2: Run it.** Expected: `TypeError: sync() got an unexpected keyword argument 'reset'`.

- [ ] **Step 3: Implement the server side.**
  - **`_refresh`.** Right before the single `import_channels` call, when `reset` is set, call `db.clear_lineup()` and set `_status(renamed_guide_ids=[], renamed_guide_count=0)`.
  - **`sync`.** `sync(reset)` passes `reset` through.
  - **`reset_now`.** It works like `sync_now`, but its thread runs `sync(reset=True)`.
  - **`POST /api/reset`.** It answers 400 with the `/api/sync` message when `not any(sync.sources())`. It answers 409 with `"A sync is under way. Try again when it finishes."` when `sync.state["running"]` is set. Otherwise it calls `reset_now()`.

- [ ] **Step 4: Run the suite.** Expected: `ok`.

- [ ] **Step 5: Implement the editor.**
  - **The section.** On the Source tab, after the Guide matches block, add a section headed `Start over`. Its note reads: "Removes every change you have made to the line-up, then syncs. Your Source settings and viewers stay." Below it goes `<button id="fullReset" class="btn danger" type="button">Full reset</button>`.
  - **`startSync`.** It becomes `startSync(path = "/sync")`. Rebind `#syncBtn` and `#syncAgain` as `() => startSync()`, so the click event is never taken for a path.
  - **The `#fullReset` click.** It shows `confirm(...)`, naming the names, numbers, logos, guide IDs, on/off, groups and order that go, and the Source settings and viewers that stay. It says players get the provider's whole live list at their next refresh, and that this cannot be undone. On OK, it calls `startSync("/reset")`.
  - **The button state.** In `refresh()`, `#fullReset` is disabled when nothing is configured or a sync is running. While a sync runs, its `title` reads "Wait for the sync under way to finish".

- [ ] **Step 6: Check by hand.**
  - Make an edit, press Full reset and cancel; nothing changes.
  - Press it again and confirm. The sync dialog follows the run, and the line-up reloads with the provider's order and every channel on.
  - While a sync runs, the button is disabled and shows the tooltip.

- [ ] **Step 7: Update the README.** In the features list, next to Reset guide matches, describe Full reset: what it removes, that it keeps the Source settings and viewers, and that a failed download leaves the line-up untouched.

- [ ] **Step 8: Commit.** Message: `Add Full reset to start the line-up over from the provider`.
