"""SQLite persistence: channel layout, groups, guide channels, settings and access tokens."""
import json
import os
import re
import secrets
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "data"))
DB = DATA / "guideforge.db"
UPSTREAM = DATA / "upstream.cache"  # last good guide download, exactly as received
OUTPUT = DATA / "epg.xml.gz"  # the published guide
PLAYLIST = DATA / "playlist.m3u"  # the published playlist, minus its #EXTM3U line (serve.py writes that per viewer)
PLAYLIST_GUIDE = DATA / "playlist-guide.cache"  # last good download of the provider's own guide

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id       TEXT PRIMARY KEY,            -- playlist stream key, or the XMLTV channel id when there is no playlist
    position INTEGER NOT NULL,            -- order inside its group
    enabled  INTEGER NOT NULL DEFAULT 1,
    present  INTEGER NOT NULL DEFAULT 1,  -- seen in the latest upstream sync
    grp      TEXT NOT NULL DEFAULT '',
    url      TEXT,                        -- stream address; NULL for a guide-only channel
    extra    TEXT,                        -- playlist attributes passed through untouched (catch-up and the like)
    up_name  TEXT, up_icon TEXT, up_lcn TEXT, up_tvg TEXT,  -- as last seen upstream
    name     TEXT, icon TEXT, lcn TEXT, tvg TEXT            -- overrides; NULL means "use upstream"
);
CREATE INDEX IF NOT EXISTS channels_grp ON channels (grp, enabled);
-- Players list groups in this order, and channels by position inside each.
CREATE TABLE IF NOT EXISTS groups (name TEXT PRIMARY KEY, position INTEGER NOT NULL);
-- The premium guide's channels, replaced on every sync, with how many programmes each has.
CREATE TABLE IF NOT EXISTS epg_channels (id TEXT PRIMARY KEY, name TEXT, xml TEXT NOT NULL,
                                         programmes INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS epg_channels_lower ON epg_channels (lower(id));
-- The provider's own guide, the same way. It answers for every id the premium guide has no programmes for.
CREATE TABLE IF NOT EXISTS playlist_guide (id TEXT PRIMARY KEY, name TEXT, xml TEXT NOT NULL,
                                           programmes INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS playlist_guide_lower ON playlist_guide (lower(id));
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- A viewer's own provider login, swapped into their playlist; NULL means the operator's.
CREATE TABLE IF NOT EXISTS tokens (token TEXT PRIMARY KEY, label TEXT NOT NULL, created TEXT NOT NULL,
                                   xtream_user TEXT, xtream_pass TEXT);
"""

# A database from before playlists existed: its channels are guide-only, keyed by their XMLTV id.
MIGRATE_V1 = """
ALTER TABLE channels ADD COLUMN url TEXT;
ALTER TABLE channels ADD COLUMN extra TEXT;
ALTER TABLE channels ADD COLUMN up_tvg TEXT;
ALTER TABLE channels ADD COLUMN tvg TEXT;
UPDATE channels SET up_tvg = id;
ALTER TABLE channels DROP COLUMN xml;
"""

# Env vars only seed first-run defaults; values saved from the UI win.
DEFAULTS = {
    "xtream_url": os.environ.get("XTREAM_URL", ""),  # the provider's Xtream Codes server, e.g. http://host:8080
    "xtream_user": os.environ.get("XTREAM_USER", ""),
    "xtream_pass": os.environ.get("XTREAM_PASS", ""),
    "playlist_url": os.environ.get("PLAYLIST_URL", ""),  # for providers with no Xtream login
    "upstream_url": os.environ.get("UPSTREAM_URL", ""),
    "schedule": os.environ.get("SYNC_SCHEDULE", "0 4 * * *"),
    "public_url": os.environ.get("PUBLIC_URL", "").rstrip("/"),
    "public_access": False,
    "status": {},
    "dirty": False,  # layout edits made since the last publish
}
EDITABLE = {"enabled", "grp", "name", "icon", "lcn", "tvg"}

_UPSERT = """
INSERT INTO channels (id, position, enabled, grp, url, extra, up_name, up_icon, up_lcn, up_tvg)
VALUES (:id, :position, COALESCE((SELECT MAX(enabled) FROM channels WHERE grp = :grp), 1),
        :grp, :url, :extra, :up_name, :up_icon, :up_lcn, :up_tvg)
ON CONFLICT (id) DO UPDATE SET present = 1, url = excluded.url, extra = excluded.extra,
    up_name = excluded.up_name, up_icon = excluded.up_icon, up_lcn = excluded.up_lcn, up_tvg = excluded.up_tvg
"""
_GROUPS = "LEFT JOIN groups g ON g.name = c.grp"
_PLAYER_ORDER = "ORDER BY g.position IS NULL, g.position, c.position, c.id"


@contextmanager
def connect():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:  # commit, or roll back on error
            yield con
    finally:
        con.close()


def init():
    DATA.mkdir(parents=True, exist_ok=True)
    fresh = not DB.exists()
    with connect() as con:
        if any(column[1] == "xml" for column in con.execute("PRAGMA table_info(channels)")):
            con.executescript(MIGRATE_V1)
        con.executescript(SCHEMA)
        if not any(column[1] == "xtream_user" for column in con.execute("PRAGMA table_info(tokens)")):
            con.executescript("ALTER TABLE tokens ADD COLUMN xtream_user TEXT; ALTER TABLE tokens ADD COLUMN xtream_pass TEXT;")
        if not any(column[1] == "programmes" for column in con.execute("PRAGMA table_info(epg_channels)")):
            # rows from before programme counts count as having programmes until the next sync replaces them
            con.execute("ALTER TABLE epg_channels ADD COLUMN programmes INTEGER NOT NULL DEFAULT 1")
        _ensure_groups(con, [r[0] for r in con.execute("SELECT grp FROM channels ORDER BY position")])
    if fresh:  # feeds are key-protected out of the box, so ship one working key
        add_token("default")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- settings -------------------------------------------------------------

def get(key):
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else DEFAULTS[key]


def put(key, value):
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))


# --- channels -------------------------------------------------------------

def import_channels(rows, playlist, reset=False):
    """Refresh upstream data for known channels; add unseen ones to the end of their group, new groups last.

    A new channel starts disabled only if its whole group is currently disabled,
    so switching a group off keeps hiding channels that show up in it later.
    reset forgets every channel and group first, with every edit made to them, as if GuideForge had
    never synced. It happens in the same transaction, so a failed import leaves the line-up as it was.
    """
    with connect() as con:
        if reset:
            con.execute("DELETE FROM channels")
            con.execute("DELETE FROM groups")
        # Rows belong to one mode: streams from a playlist, or guide-only channels. Drop the other kind.
        con.execute("DELETE FROM channels WHERE (url IS NULL) = ?", (playlist,))
        con.execute("UPDATE channels SET present = 0")
        last = con.execute("SELECT COALESCE(MAX(position), -1) FROM channels").fetchone()[0]
        con.executemany(_UPSERT, [{**row, "position": last + n} for n, row in enumerate(rows, 1)])
        _ensure_groups(con, [row["grp"] for row in rows])


def channels():
    """Every known channel in player order, for the editor."""
    with connect() as con:
        rows = con.execute(
            "SELECT c.id, c.enabled, c.present, c.grp, c.url IS NOT NULL AS stream,"
            " c.up_name, c.up_icon, c.up_lcn, c.up_tvg, c.name, c.icon, c.lcn, c.tvg"
            f" FROM channels c {_GROUPS} {_PLAYER_ORDER}"
        )
        return [dict(r) for r in rows]


def _guides(where=""):
    """Both guides as one list. Each half applies `where` itself, so each can use its own index."""
    return " UNION ALL ".join(f"SELECT '{src}' AS src, id, name, xml, programmes FROM {table} {where}"
                              for src, table in (("premium", "epg_channels"), ("playlist", "playlist_guide")))


# Which guide answers for an id: one with programmes first, the premium guide before the provider's own.
_RANK = "programmes = 0, src = 'playlist'"


def _resolve(con, wanted):
    """The guide channel that answers for `wanted`, or None when no guide has programmes for it.

    Providers and guides disagree about letter case ("Sport1.de" against "sport1.de"), so an id
    matches whatever its case, an exact match winning.
    """
    if not wanted:
        return None
    hit = con.execute(f"SELECT * FROM ({_guides('WHERE lower(id) = lower(:wanted)')}) ORDER BY {_RANK}, id != :wanted"
                      " LIMIT 1", {"wanted": wanted}).fetchone()
    return hit if hit and hit["programmes"] else None


def layout():
    """The channels to publish, in player order, each with the guide channel that answers for it, if any.

    A channel is looked up by its guide id, then by the id its provider gives it. `tvg` comes back
    spelled the guide's way, so the published playlist and guide agree for any player, and `src`
    says which guide it comes from.
    """
    with connect() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT c.grp, c.url, c.extra, c.name, c.icon, c.lcn, c.tvg, c.up_tvg,"
            " COALESCE(c.name, c.up_name, '') AS shown_name,"
            " COALESCE(c.icon, c.up_icon, '') AS shown_icon, COALESCE(c.lcn, c.up_lcn, '') AS shown_lcn"
            f" FROM channels c {_GROUPS} WHERE c.enabled AND c.present {_PLAYER_ORDER}"
        )]
        for row in rows:
            tvg, up = row.pop("tvg"), row.pop("up_tvg")
            hit = _resolve(con, tvg or up) or (_resolve(con, up) if tvg and tvg != up else None)
            row["xml"], row["src"] = (hit["xml"], hit["src"]) if hit else (None, None)
            row["tvg"] = hit["id"] if hit else tvg or up or ""
        return rows


def update_channels(ids, fields):
    """Set the same column values on many channels at once."""
    if not fields or not fields.keys() <= EDITABLE:  # column names are interpolated below
        raise ValueError(f"editable fields are {sorted(EDITABLE)}")
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as con:
        con.executemany(f"UPDATE channels SET {sets} WHERE id = ?", [(*fields.values(), i) for i in ids])
        if "grp" in fields:
            _ensure_groups(con, [fields["grp"]])


def set_order(ids):
    with connect() as con:
        con.executemany("UPDATE channels SET position = ? WHERE id = ?", list(enumerate(ids)))


# --- groups ---------------------------------------------------------------

def _ensure_groups(con, names):
    """Add any group not known yet to the end of the group order."""
    known = {r[0] for r in con.execute("SELECT name FROM groups")}
    last = con.execute("SELECT COALESCE(MAX(position), -1) FROM groups").fetchone()[0]
    new = [name for name in dict.fromkeys(names) if name not in known]
    con.executemany("INSERT INTO groups VALUES (?, ?)", [(name, last + n) for n, name in enumerate(new, 1)])


def groups():
    with connect() as con:
        return [r[0] for r in con.execute("SELECT name FROM groups ORDER BY position, name")]


def set_groups(names):
    """Replace the group order. Naming a new group creates it; one left out is removed, unless it still has channels."""
    with connect() as con:
        current = [r[0] for r in con.execute("SELECT name FROM groups ORDER BY position, name")]
        in_use = {r[0] for r in con.execute("SELECT DISTINCT grp FROM channels")}
        order = dict.fromkeys([*names, *(name for name in current if name in in_use)])
        con.execute("DELETE FROM groups")
        con.executemany("INSERT INTO groups VALUES (?, ?)", [(name, n) for n, name in enumerate(order)])


def rename_group(old, new):
    """Rename a group, or fold it into `new` if that group already exists."""
    with connect() as con:
        con.execute("UPDATE channels SET grp = ? WHERE grp = ?", (new, old))
        if con.execute("SELECT 1 FROM groups WHERE name = ?", (new,)).fetchone():
            con.execute("DELETE FROM groups WHERE name = ?", (old,))
        else:
            con.execute("UPDATE groups SET name = ? WHERE name = ?", (new, old))


# --- upstream guide channels ----------------------------------------------

_QUALITY = {"hd", "fhd", "uhd", "sd", "4k", "hevc"}


def _keys(channel_id, name):
    """Ways to recognise a guide channel, strictest first: id, name, then both without quality tags.

    Case and punctuation never count. Letters in any script do, and so do digits, so "BBC One +1"
    never passes for "BBC One". A key without a letter ("1", "HD 1") is too thin to go on and comes back empty.
    """
    words = [re.findall(r"[^\W_]+", text.lower()) for text in (channel_id, name or "")]
    keys = ["".join(w) for w in words] + ["".join(t for t in w if t not in _QUALITY) for w in words]
    return [key if any(ch.isalpha() for ch in key) else "" for key in keys]


def renamed(old, new):
    """{old id: new id} for each guide channel in `old` gone from `new` with exactly one clear successor.

    old and new are (id, display name) pairs. A successor is a channel new to `new`: one missing for
    a day is not renamed into a sibling that was there all along. The first key that points at a
    single successor decides; a channel that no key settles is left alone rather than guessed at.
    """
    # ponytail: names and ids only; a full rebrand ("Dave" -> "U&Dave") stays unmatched.
    # Comparing programme schedules would catch those, at the cost of rereading the old guide.
    present, known = ({i.lower() for i, _ in chans} for chans in (new, old))
    index = [defaultdict(set) for _ in range(4)]
    for i, name in new:
        for n, key in enumerate(_keys(i, name) if i.lower() not in known else ()):
            index[n][key].add(i)
    moves = {}
    for i, name in old:
        if i.lower() in present:
            continue
        for n, key in enumerate(_keys(i, name)):
            found = index[n].get(key, ()) if key else ()
            if len(found) == 1:
                moves[i] = next(iter(found))
                break
    return moves


def set_epg_channels(chans):
    """Replace the guide's channels, moving each stream that pointed at a renamed one to its new id.

    Returns {old id: new id} for the renames that moved at least one channel.
    """
    with connect() as con:
        old = con.execute("SELECT id, name FROM epg_channels").fetchall()
        moves = renamed(old, [(c["id"], c["name"]) for c in chans])
        con.execute("DELETE FROM epg_channels")
        con.executemany("INSERT OR REPLACE INTO epg_channels VALUES (:id, :name, :xml, :programmes)", chans)
        by_lower = {was.lower(): was for was in moves}  # channels may spell an id in any case
        hits = [(cid, by_lower[tvg.lower()]) for cid, tvg in con.execute(
            "SELECT id, COALESCE(tvg, up_tvg) FROM channels WHERE url IS NOT NULL AND COALESCE(tvg, up_tvg) IS NOT NULL")
            if tvg.lower() in by_lower]  # one pass over the channels, however many ids were renamed
        con.executemany("UPDATE channels SET tvg = ? WHERE id = ?", [(moves[was], cid) for cid, was in hits])
        return {was: moves[was] for _, was in hits}


def set_playlist_guide(chans):
    """Replace the provider's own guide channels. Renames are not followed: its ids arrive with the channel list."""
    with connect() as con:
        con.execute("DELETE FROM playlist_guide")
        con.executemany("INSERT OR REPLACE INTO playlist_guide VALUES (:id, :name, :xml, :programmes)", chans)


def guide_ids():
    """[id, name, guide, has programmes] for every id either guide lists, once per id whatever its case.

    Each id is labelled with the guide that answers for it, as layout() resolves it.
    """
    with connect() as con:
        rows = con.execute(
            "SELECT id, name, src, programmes > 0 FROM (SELECT *, row_number() OVER"
            f" (PARTITION BY lower(id) ORDER BY {_RANK}, id) AS n FROM ({_guides()})) WHERE n = 1 ORDER BY id"
        )
        return [[i, name, src, bool(has)] for i, name, src, has in rows]


# --- access tokens --------------------------------------------------------

def tokens():
    with connect() as con:
        return [dict(r) for r in con.execute("SELECT token, label, created, xtream_user, xtream_pass FROM tokens ORDER BY created, label")]


def add_token(label):
    with connect() as con:
        con.execute("INSERT INTO tokens (token, label, created) VALUES (?, ?, ?)", (secrets.token_urlsafe(16), label, now()))


def set_token_login(token, username, password):
    with connect() as con:
        con.execute("UPDATE tokens SET xtream_user = ?, xtream_pass = ? WHERE token = ?", (username, password, token))


def token_login(token):
    """(username, password) when this viewer has a provider login of their own, else None."""
    with connect() as con:
        row = con.execute("SELECT xtream_user, xtream_pass FROM tokens WHERE token = ?", (token,)).fetchone()
    return tuple(row) if row and all(row) else None


def delete_token(token):
    with connect() as con:
        con.execute("DELETE FROM tokens WHERE token = ?", (token,))


def token_exists(token):
    with connect() as con:
        return con.execute("SELECT 1 FROM tokens WHERE token = ?", (token,)).fetchone() is not None
