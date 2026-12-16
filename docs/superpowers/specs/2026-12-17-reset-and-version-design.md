# Reset guide matches, show the version, fix non-Latin matching — design

Approved in conversation, 2026-12-17. Small change.

## Why

After following renamed guide IDs went live, most of the operator's guide stopped matching and some
channels showed the wrong programmes. The operator can't tell which commit the Pi is running. Clearing
Guide IDs means editing one field at a time. They want:

- to see the running version
- one action that resets the guide matching and pulls everything fresh, keeping their arrangement
- the matching bug that put wrong programmes on channels fixed

## Goals

- The Source tab shows the commit the running image was built from. The app logs it at startup.
- A "Reset guide matches" button on the Source tab:
  - it first asks for confirmation, saying how many channels it affects
  - it then clears every channel's Guide ID override, so each channel falls back to its provider's tvg-id
  - it then starts a sync, which pulls the latest channels and guide and publishes them
  - names, numbers, logos, groups, order and on/off are untouched
- The rename-following matcher compares names in any script. A key with no letters in it (only digits or
  quality tags) never counts as a match.

## Non-goals

- Telling automatic matches apart from manual ones. The reset clears both: the operator asked to reset
  the custom guide.
- Undo for the reset. The confirmation says exactly what goes.

## Approaches (version)

1. **The build resolves the commit from `.git`** (chosen). `.dockerignore` lets in `.git/HEAD`,
   `.git/refs/heads` and `.git/packed-refs`. A BuildKit bind mount of the build context runs
   `python -m app.version` at build time and writes `app/VERSION`. If there is no `.git`, it shows
   "unknown" instead of failing the build. The update command stays as it is.
2. **A build argument set by the update command.** Every update would need
   `GUIDEFORGE_VERSION=$(git rev-parse --short HEAD)`. Forget it once and the version is wrong.
3. **A version number bumped by hand in the code.** Correct only while every change remembers to bump it.

## Design

- **`app/version.py`.** `commit(git_dir) -> str | None` reads `HEAD`, then the loose ref, then
  `packed-refs`, and returns the first 7 hex characters. It handles a detached HEAD. `VERSION` is the text
  of `app/VERSION` if that exists (an image). Otherwise it is the commit of the repo's own `.git` (a dev
  checkout), and otherwise "unknown". `python -m app.version <git dir>` prints the commit for the build.
- **`GET /api/state`** gains `"version"`. The Source tab's Sync record gains a "Version" row.
- **Reset** reuses `PATCH /api/channels` with `tvg: ""`, which already clears overrides, sent with the ids
  of every channel that has one. It then starts the usual Sync now flow. No new endpoint.
- **Matcher.** Tokens are Unicode letter and digit runs. A key with no letters is ignored.
