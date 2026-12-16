# Reset Guide Matches, Version, Non-Latin Matching Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the matcher for non-Latin names, show the running commit, and add a one-click reset of all Guide IDs followed by a sync.

**Architecture:**
- The matcher change is local to `db._keys`.
- `app/version.py` resolves a commit from a `.git` directory. The Docker build runs it once, through a BuildKit bind mount, and writes `app/VERSION`.
- The reset is UI-only. It reuses `PATCH /api/channels` and `startSync()`.

**Tech Stack:** Python 3.14 stdlib, FastAPI, Docker BuildKit, vanilla JS.

**Spec:** `docs/superpowers/specs/2026-12-17-reset-and-version-design.md`

## Global Constraints

- The reset confirmation says how many channels it affects and that names, numbers, logos, groups, order and on/off stay.
- A build without `.git` must still succeed, showing "unknown".
- The operator's update command (`git pull` then `docker compose … up -d --build`) does not change.

## Review Focus

- **Detached HEAD** (the Pi after `git checkout <sha>`) shows that sha. Covered by `test_version`.
- **Refs only in `packed-refs`** (after `git gc`) still resolve. Covered by `test_version`.
- **The reset with zero overrides** still syncs, and asks nothing. Checked by hand in Task 3.
- **The reset while a sync is already running** shows the running sync. `startSync` already handles this. Checked by reading.

---

### Task 1: Matcher compares names in any script

**Files:** Modify `app/db.py` (`_keys`). Test: `tests/test_guideforge.py` (`test_guide_renames`).

- [ ] **Step 1:** Add these asserts to `test_guide_renames`:
  - `db.renamed([("rossiya1.ru", "Россия 1")], [("match.ru", "Матч ТВ 1"), ("ntv.ru", "НТВ")]) == {}`
  - `db.renamed([("r1.ru", "Россия 1")], [("Rossiya.1.HD.ru", "Россия 1 HD")]) == {"r1.ru": "Rossiya.1.HD.ru"}`
  - `db.renamed([("a.uk", "1")], [("b.uk", "1 HD")]) == {}`
- [ ] **Step 2:** Run `.venv/bin/python tests/test_guideforge.py`. Expected: AssertionError on the Россия line.
- [ ] **Step 3:** In `_keys`, tokens become `re.findall(r"[^\W_]+", text.lower())`. A key with no alphabetic character becomes `""`, which is already skipped.
- [ ] **Step 4:** Run the suite. Expected: `ok`.
- [ ] **Step 5:** Commit.

### Task 2: Version

**Files:**
- Create `app/version.py`.
- Modify `app/api.py` (`state`), `app/main.py` (startup log), `app/static/index.html` (Sync record row), `Dockerfile`, `.dockerignore`, `.gitignore` (`app/VERSION`).
- Test: `tests/test_guideforge.py` (`test_version`).

**Interfaces:** Produces `version.commit(git: Path) -> str | None`, `version.VERSION: str`, and the state field `"version"`.

- [ ] **Step 1:** Add `test_version`, which builds fake `.git` dirs in a temp dir:
  - `HEAD` of `ref: refs/heads/main` with a loose `refs/heads/main` of `"0123456789abcdef…\n"` → `"0123456"`
  - the same ref only in `packed-refs` (with a `# pack-refs` header line) → `"0123456"`
  - a detached `HEAD` of a raw sha → its first 7 characters
  - a missing dir → `None`
  - `TestClient(app).get("/api/state", auth=("admin", "pw")).json()["version"] == version.VERSION`
- [ ] **Step 2:** Run it. Expected: ImportError for `app.version`.
- [ ] **Step 3:** Implement `app/version.py` as the spec describes, plus a `__main__` that prints `commit(Path(sys.argv[1])) or "unknown"`. Add `"version"` to `state()`, add a log line in `lifespan`, and add `<div><dt>Version</dt><dd id="version"></dd></div>` to the Sync record.
  - Dockerfile, after `COPY app app`: `RUN --mount=type=bind,target=/ctx python -m app.version /ctx/.git > app/VERSION`.
  - `.dockerignore` adds `!.git/HEAD`, `!.git/refs/heads`, `!.git/packed-refs`.
- [ ] **Step 4:** Run the suite. Expected: `ok`. Then run `docker build` twice and read `app/VERSION` from the image: once as is, and once with `.git` excluded. Expected: the short sha, then `unknown`.
- [ ] **Step 5:** Commit.

### Task 3: Reset guide matches

**Files:** Modify `app/static/index.html` (Source tab block, and a handler next to `startSync`).

- [ ] **Step 1:** Add a block under the Sync record:
  - the heading "Guide matches"
  - a note: "Clears the guide ID on every channel, so each one uses the ID your provider gives it, then syncs. Names, numbers, logos, groups, order and on/off stay as you set them."
  - a `#resetGuide` button labelled "Reset guide matches"
- [ ] **Step 2:** Write the handler.
  - It collects the ids of channels with `c.tvg != null` from `members`.
  - When there is at least one, it asks `confirm()`: "Clear the guide ID set on N channel(s)? Names, numbers, logos, groups, order and on/off stay."
  - Then it sends `PATCH /api/channels {ids, tvg: ""}`, then `refresh()` and `startSync()`.
  - If the PATCH fails, it calls `fail()` and does not sync.
- [ ] **Step 3:** Verify.
  - Run `node --check` on the page script. Expected: no output.
  - Start the app on a temp `DATA_DIR`, set two overrides, and send the same PATCH the handler sends. Expected: both `tvg` fields come back null, and the other fields are unchanged.
- [ ] **Step 4:** Commit.
