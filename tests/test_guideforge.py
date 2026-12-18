"""End-to-end check of ingest -> transform -> serve against a throwaway upstream.

Run: pip install httpx && python tests/test_guideforge.py
"""
import gzip
import json
import os
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_PASSWORD"] = "pw"
sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from lxml import etree  # noqa: E402

from app import db, ingest, m3u, sync, transform, xtream  # noqa: E402
from app.main import app  # noqa: E402

WWW = Path(tempfile.mkdtemp())


CATEGORIES = [{"category_id": "7", "category_name": "USA"}, {"category_id": "3", "category_name": "France"},
              {"category_id": "5", "category_name": "UK"}]
STREAMS = [
    {"num": 1, "name": "FR: France 2", "stream_id": 101, "stream_icon": "http://logo/f2.png", "epg_channel_id": "d.fr", "category_id": "3"},
    {"num": 2, "name": "UK: Mystery", "stream_id": 102, "stream_icon": "", "epg_channel_id": "", "category_id": "5"},
    {"num": 3, "name": "US: CNN", "stream_id": 103, "stream_icon": None, "epg_channel_id": "c.us", "category_id": "7"},
    {"num": 4, "name": "Loose", "stream_id": 104, "category_id": "99"},
]


class Provider(SimpleHTTPRequestHandler):
    """Static files, plus just enough of the Xtream Codes player API."""

    def do_GET(self):
        asked = urlsplit(self.path)
        query = dict(parse_qsl(asked.query))
        ok = (query.get("username"), query.get("password")) == ("user", "pa ss")
        if asked.path == "/xmltv.php":  # the provider's own guide
            if not ok:
                return self.send_error(403)
            self.path = "/provider-guide.xml.gz"
        if asked.path != "/player_api.php":
            return super().do_GET()
        answers = {None: {"user_info": {"auth": 1}}, "get_live_categories": CATEGORIES, "get_live_streams": STREAMS}
        body = json.dumps(answers[query.get("action")] if ok else {"user_info": {"auth": 0}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def url(name):
    return f"http://127.0.0.1:{server.server_port}/{name}"


def upstream(*chans, file="guide.xml.gz", empty=()):
    """Publish a gzipped guide with two programmes per channel, none for those in `empty`; returns its URL.

    A channel is an id, named after itself in capitals, or an (id, display name) pair.
    """
    named = [c if isinstance(c, tuple) else (c, c.upper()) for c in chans]
    ids = [i for i, _ in named]
    chans = "".join(
        f'<channel id="{i}"><display-name>{name}</display-name><icon src="http://logo/{i}.png"/></channel>\n'
        for i, name in named
    )
    progs = "".join(
        f'<programme start="2026010{n}0000 +0000" channel="{i}"><title>Show {n} &amp; more</title></programme>\n'
        for i in ids
        if i not in empty
        for n in (1, 2)
    )
    (WWW / file).write_bytes(gzip.compress(f'<?xml version="1.0"?><tv>{chans}{progs}</tv>'.encode()))
    return url(file)


def provider(password="pass", guide=None):
    """Publish an Xtream-style playlist: three live channels and one film; returns its URL."""
    (WWW / "get.php").write_text(
        (f'#EXTM3U url-tvg="{guide}"\n' if guide else "#EXTM3U\n") +
        '#EXTINF:-1 tvg-id="d.fr" tvg-name="FR: France 2" tvg-logo="http://logo/f2.png" group-title="France" timeshift="3",FR: France 2\n'
        f"http://prov:8080/live/user/{password}/101.ts\n"
        '#EXTINF:-1 tvg-id="" group-title="UK",UK: Mystery "One"\n'
        f"http://prov:8080/live/user/{password}/102.ts\n"
        '#EXTINF:-1 tvg-id="x.film" group-title="Films",Some Film\n'
        f"http://prov:8080/movie/user/{password}/900.mkv\n"
        '#EXTINF:-1 tvg-id="C.US" group-title="USA",US: CNN\n'
        f"http://prov:8080/user/{password}/103\n"
    )
    return url("get.php")


def guide():
    tv = etree.fromstring(gzip.decompress(db.OUTPUT.read_bytes()))
    return tv, [c.get("id") for c in tv.iter("channel")], [p.get("channel") for p in tv.iter("programme")]


def playlist():
    """The published playlist as (info line, stream url) pairs."""
    lines = db.PLAYLIST.read_text().splitlines()
    return list(zip(lines[::2], lines[1::2]))


def test_guide_only():
    db.init()
    db.put("upstream_url", upstream("a.uk", "b.uk", "c.us"))
    steps = []  # a sync says what it is doing, for the edition line
    step, sync._step = sync._step, lambda doing: (steps.append(doing), step(doing))
    sync.sync()
    sync._step = step
    assert db.get("status")["error"] is None, db.get("status")
    assert steps == ["starting the sync", "downloading the guide", "reading the guide", "publishing the new edition", None]
    seen = []  # ...and a download counts its bytes against the size the server announced
    size = ingest.fetch(db.get("upstream_url"), WWW / "copy", lambda *at: seen.append(at))
    assert seen[-1] == (size, size)
    with sync._lock:  # pressing Sync now is answered at once, before the worker gets its turn
        sync.sync_now()
        assert sync.state["running"] == "starting the sync"
    while sync.state["running"]:
        time.sleep(0.01)
    assert sync.state == {"running": None, "progress": None} and db.get("status")["error"] is None
    _, chans, progs = guide()
    assert chans == ["a.uk", "b.uk", "c.us"] and len(progs) == 6
    assert db.groups() == ["UK", "US"] and not db.PLAYLIST.exists()

    # layout: reorder groups and channels, hide one channel, override another
    db.set_groups(["US", "UK"])
    db.set_order(["b.uk", "a.uk"])
    db.update_channels(["b.uk"], {"enabled": False})
    db.update_channels(["a.uk"], {"name": "BBC <One>", "lcn": "101", "icon": "http://x/y.png"})
    assert guide()[1] == ["a.uk", "b.uk", "c.us"]  # editing publishes nothing
    sync.sync()
    tv, chans, progs = guide()
    assert chans == ["c.us", "a.uk"]
    assert progs == ["a.uk", "a.uk", "c.us", "c.us"]  # hidden channel's programmes are dropped
    a = tv.find("channel[@id='a.uk']")
    assert (a.findtext("display-name"), a.findtext("lcn"), a.find("icon").get("src")) == (
        "BBC <One>", "101", "http://x/y.png")
    assert tv.find("channel[@id='c.us']").findtext("display-name") == "C.US"  # untouched
    assert tv.findtext("programme/title") == "Show 1 & more"

    # new channels join the end of their group, new groups come last,
    # and a channel arriving in a group that is switched off entirely stays off
    db.update_channels(["a.uk"], {"enabled": False})
    db.put("upstream_url", upstream("d.fr", "a.uk", "b.uk", "c.us", "e.uk"))
    sync.sync()
    assert [c["id"] for c in db.channels()] == ["c.us", "b.uk", "a.uk", "e.uk", "d.fr"]
    assert guide()[1] == ["c.us", "d.fr"]

    # a channel that vanishes upstream is unpublished but keeps its place for when it returns
    db.put("upstream_url", upstream("d.fr"))
    sync.sync()
    assert guide()[1] == ["d.fr"] and len(db.channels()) == 5

    # a broken upstream never replaces the published guide...
    (WWW / "guide.xml.gz").write_bytes(b"<html>502 Bad Gateway</html>")
    sync.sync()
    assert "sync failed" in db.get("status")["error"]
    assert guide()[1] == ["d.fr"]
    # ...but edits that were waiting still go out, from the last good download
    db.update_channels(["d.fr"], {"name": "France 2"})
    sync.mark_dirty()
    sync.sync()
    assert "sync failed" in db.get("status")["error"] and not db.get("dirty")
    assert db.get("status")["failed_at"] == "reading the guide"  # the guide, not the rescue build that followed
    assert guide()[0].find("channel[@id='d.fr']").findtext("display-name") == "France 2"

    assert transform.guess_group("x", "UK: BBC One") == "UK" and transform.guess_group("espn.us", "ESPN") == "US"
    assert transform.guess_group("plain", "Plain") == ""


def test_playlist():
    assert m3u.stream_key("http://h/live/u/p/7.ts") == m3u.stream_key("http://other/u/new/7") == "7"
    assert m3u.stream_key("http://h/tv/index.m3u8") == "http://h/tv/index.m3u8"

    db.put("upstream_url", upstream("d.fr", "c.us", "zz.uk"))
    db.put("playlist_url", provider())
    sync.sync()
    assert db.get("status")["error"] is None, db.get("status")
    assert set(db.groups()) >= {"France", "UK", "USA"}  # the provider's own groups, films left out
    db.set_groups(["France", "UK", "USA"])  # also sweeps away groups emptied when the playlist replaced guide-only rows
    assert db.groups() == ["France", "UK", "USA"]
    sync.sync()
    assert [(c["id"], c["grp"], c["up_tvg"]) for c in db.channels()] == [
        ("101", "France", "d.fr"), ("102", "UK", None), ("103", "USA", "C.US")]
    info, stream = playlist()[0]
    assert stream == "http://prov:8080/live/user/pass/101.ts"
    assert info == ('#EXTINF:-1 tvg-id="d.fr" tvg-name="FR: France 2" tvg-logo="http://logo/f2.png"'
                    ' group-title="France" timeshift="3",FR: France 2')  # unknown attributes pass through
    assert playlist()[1][0] == """#EXTINF:-1 tvg-name="UK: Mystery 'One'" group-title="UK",UK: Mystery 'One'"""
    assert guide()[1] == ["d.fr", "c.us"]  # only guide channels a published stream points at
    assert 'tvg-id="c.us"' in playlist()[2][0]  # the provider wrote C.US: matched whatever its case, published the guide's way

    # the whole point: groups and order are the operator's
    db.set_groups(["Favourites", "France", "UK", "USA"])  # a new, empty group, put first
    db.update_channels(["103"], {"grp": "Favourites", "name": "CNN"})
    db.update_channels(["102"], {"tvg": "zz.uk"})  # point a stream at the guide channel that describes it
    db.rename_group("France", "FR")
    db.update_channels(["101"], {"enabled": False})
    sync.sync()
    assert [(i.rpartition(",")[2], i.split('group-title="')[1].split('"')[0]) for i, _ in playlist()] == [
        ("CNN", "Favourites"), ("UK: Mystery 'One'", "UK")]
    assert 'tvg-id="zz.uk"' in playlist()[1][0]
    assert guide()[1] == ["c.us", "zz.uk"]
    db.set_groups(["Favourites", "UK"])  # USA is empty and goes; FR still has a channel, so it stays
    assert db.groups() == ["Favourites", "UK", "FR"]

    # a new provider password changes every stream address, but the line-up survives
    db.put("playlist_url", provider("hunter2"))
    sync.sync()
    assert [(c["id"], c["grp"], c["name"]) for c in db.channels()] == [
        ("103", "Favourites", "CNN"), ("102", "UK", None), ("101", "FR", None)]
    assert playlist()[0][1] == "http://prov:8080/user/hunter2/103"
    assert not list(db.DATA.glob("*.download"))  # the raw playlist, with its login, is not kept


def test_xtream():
    assert xtream.server_root(" line.example.com:8080/get.php?username=u ") == "http://line.example.com:8080"
    assert xtream.server_root("file:///etc/passwd") == "" and xtream.server_root("") == ""

    # the provider's Xtream login takes over from the M3U link that is still configured
    db.put("xtream_url", url("player_api.php?pasted=whole-link"))
    db.put("xtream_user", "user")
    db.put("xtream_pass", "wrong")
    sync.sync()
    assert "did not accept that username and password" in db.get("status")["error"]
    assert db.get("status")["failed_at"] == "reading your channels from the provider"
    db.put("xtream_pass", "pa ss")
    sync.sync()
    assert db.get("status")["error"] is None and db.get("status")["failed_at"] is None, db.get("status")
    rows = {c["id"]: c for c in db.channels()}
    # same stream ids, so the line-up built from the M3U link carries over; the new stream joins the end
    assert (rows["103"]["grp"], rows["103"]["name"], rows["102"]["tvg"]) == ("Favourites", "CNN", "zz.uk")
    assert [c["id"] for c in db.channels()][-1] == "104" and rows["104"]["grp"] == ""
    assert playlist()[0][1] == url("live/user/pa%20ss/103.ts")

    # on a fresh install the provider's own category order is the starting order
    assert [e["id"] for e in xtream.read_channels(url("")[:-1], "user", "pa ss")] == ["103", "101", "102", "104"]


def test_serving():
    with TestClient(app) as http:
        token = db.tokens()[0]["token"]
        assert http.get("/epg.xml.gz").status_code == 403
        assert http.get("/epg.xml.gz?key=nope").status_code == 403
        assert http.get("/playlist.m3u").status_code == 403

        r = http.get(f"/u/{token}/epg.xml.gz")
        assert r.status_code == 200 and r.headers["content-type"] == "application/x-gzip"
        assert "content-encoding" not in r.headers and r.content[:2] == b"\x1f\x8b"
        assert r.headers["access-control-allow-origin"] == "*" and r.headers["last-modified"]
        etag = r.headers["etag"]

        assert http.get(f"/epg.xml.gz?key={token}", headers={"If-None-Match": etag}).status_code == 304
        assert http.get(f"/epg.xml.gz?key={token}", headers={"If-None-Match": '"stale"'}).status_code == 200
        r = http.get(f"/epg.xml.gz?key={token}", headers={"If-Modified-Since": r.headers["last-modified"]})
        assert r.status_code == 304

        r = http.get(f"/epg.xml?key={token}", headers={"Accept-Encoding": "gzip"})
        assert r.headers["content-encoding"] == "gzip" and r.headers["content-type"] == "application/xml"
        assert r.text.startswith("<?xml")  # client transparently gunzips
        r = http.get(f"/epg.xml?key={token}", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in r.headers and b'<channel id="c.us">' in r.content
        assert http.head(f"/u/{token}/epg.xml").status_code == 200

        # the playlist carries this viewer's guide address, so one URL sets up a player
        r = http.get(f"/u/{token}/playlist.m3u")
        assert r.status_code == 200 and r.headers["content-type"].startswith("audio/x-mpegurl")
        assert r.text.splitlines()[0] == f'#EXTM3U url-tvg="http://testserver/u/{token}/epg.xml.gz"'
        assert r.text.splitlines()[2] == url("live/user/pa%20ss/103.ts")
        assert http.get(f"/playlist.m3u?key={token}", headers={"If-None-Match": r.headers["etag"]}).status_code == 304

        # management API: locked without the password
        assert http.get("/api/state").status_code == 401 and http.get("/").status_code == 401
        auth = ("admin", "pw")
        assert http.get("/api/state", auth=("admin", "wrong")).status_code == 401
        assert http.get("/").status_code == 401 and http.get("/", auth=auth).status_code == 200
        blocked = http.post("/api/sync", auth=auth, headers={"Sec-Fetch-Site": "cross-site"})
        assert blocked.status_code == 403

        # edits are saved and flagged as waiting; nothing is fetched or published until a sync
        published = http.get("/api/state", auth=auth).json()["status"]["built_at"]
        r = http.patch("/api/channels", auth=auth, json={"ids": ["102"], "name": "  Mystery ", "grp": "Favourites"})
        assert r.status_code == 200, r.text
        assert http.put("/api/groups", auth=auth, json=["Kids", "Favourites", "UK", "FR"]).json()[0] == "Kids"
        assert http.post("/api/groups/rename", auth=auth, json={"old": "FR", "new": "France"}).status_code == 200
        settings = {"xtream_url": db.get("xtream_url"), "xtream_user": "user", "xtream_pass": "pa ss", "playlist_url": "",
                    "upstream_url": db.get("upstream_url"), "schedule": "24", "public_url": "", "public_access": False}
        saved = http.put("/api/settings", auth=auth, json=settings)
        assert saved.status_code == 200 and saved.json()["xtream_url"] == url("")[:-1]  # trimmed to the server root
        assert http.put("/api/settings", auth=auth, json={**settings, "xtream_pass": ""}).status_code == 400
        state = http.get("/api/state", auth=auth).json()
        assert state["dirty"] and state["running"] is None and state["status"]["built_at"] == published
        assert "Mystery" not in db.PLAYLIST.read_text().replace("UK: Mystery", "")
        listing = http.get("/api/channels", auth=auth).json()
        assert listing["groups"] == ["Kids", "Favourites", "UK", "France", ""]  # "": the ungrouped stream's group, kept because in use
        assert [(c["id"], c["grp"], c["name"]) for c in listing["channels"]][:2] == [
            ("102", "Favourites", "Mystery"), ("103", "Favourites", "CNN")]  # the editor then saves where it was dropped
        assert ["zz.uk", "ZZ.UK", "premium", True] in listing["guide"]  # each id labelled with its guide
        sync.sync()
        assert not http.get("/api/state", auth=auth).json()["dirty"] and ",Mystery\n" in db.PLAYLIST.read_text()

        assert http.patch("/api/channels", auth=auth, json={"ids": ["102"], "position": 0}).status_code == 400
        assert http.put("/api/settings", auth=auth, json={**settings, "playlist_url": "file:///etc/passwd"}).status_code == 400
        assert http.put("/api/settings", auth=auth, json={**settings, "xtream_url": "file:///etc/passwd"}).status_code == 400

        # revoking a key cuts that user off; public access opens the plain URLs
        http.delete(f"/api/tokens/{token}", auth=auth)
        assert http.get(f"/u/{token}/epg.xml.gz").status_code == 403
        assert http.get(f"/u/{token}/playlist.m3u").status_code == 403
        db.put("public_access", True)
        assert http.get("/epg.xml.gz").status_code == 200
        r = http.get('/u/"%0Ainjected/playlist.m3u')
        assert r.text.splitlines()[0] == '#EXTM3U url-tvg="http://testserver/epg.xml.gz"'  # unchecked keys are not echoed


def test_viewer_login():
    old = ('#EXTM3U url-tvg="http://gf/u/k/epg.xml.gz"\n'
           '#EXTINF:-1 tvg-logo="http://logo/a/b/1.png" catchup-source="http://prov:8080/timeshift/user/old/{duration}/{start}/103.ts",A\n'
           "http://prov:8080/user/old/103\nhttp://prov:8080/live/user/old/101.ts\nhttp://other/stream.m3u8\n")
    # everywhere the operator's login appears, catch-up addresses included
    assert m3u.with_login(old, "new", "p@ss/1 %") == old.replace("user/old/", "new/p%40ss%2F1%20%25/")
    assert m3u.with_login("http://prov:8080/live/user/old/104.ts?token=abc\n", "new", "x") == "http://prov:8080/live/new/x/104.ts?token=abc\n"

    # an existing database gains the columns, and its viewers keep working without a login
    # (test_serving revoked the default key, so "Old viewer" is the only one)
    db.add_token("Old viewer")
    with db.connect() as con:
        con.execute("ALTER TABLE tokens DROP COLUMN xtream_user")
        con.execute("ALTER TABLE tokens DROP COLUMN xtream_pass")
    db.init()
    assert [(t["label"], t["xtream_user"], t["xtream_pass"]) for t in db.tokens()] == [("Old viewer", None, None)]

    http = TestClient(app)  # no `with`: test_serving already ran startup, and the scheduler is shut down
    auth = ("admin", "pw")
    for who in ("Mum", "Dad"):
        http.post("/api/tokens", auth=auth, json={"label": who})
    mum, dad = (next(t["token"] for t in db.tokens() if t["label"] == who) for who in ("Mum", "Dad"))
    streams = lambda key: [l for l in http.get(f"/u/{key}/playlist.m3u").text.splitlines() if not l.startswith("#")]

    before = http.get(f"/u/{mum}/playlist.m3u")
    r = http.put(f"/api/tokens/{mum}/login", auth=auth, json={"xtream_user": " mum ", "xtream_pass": " pa/ss 2 "})
    assert r.status_code == 200
    assert [(t["xtream_user"], t["xtream_pass"]) for t in r.json() if t["token"] == mum] == [("mum", "pa/ss 2")]

    # a player holding the old copy gets the new login, not a 304
    r = http.get(f"/u/{mum}/playlist.m3u", headers={"If-None-Match": before.headers["etag"]})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-cache"  # keyless access is on (test_serving), but this copy carries Mum's login
    mine = streams(mum)
    assert mine and all(s.startswith(url("live/mum/pa%2Fss%202/")) for s in mine)
    assert all(s.startswith(url("live/user/pa%20ss/")) for s in streams(dad))  # no login: the operator's

    assert http.put(f"/api/tokens/{mum}/login", auth=auth, json={"xtream_user": "mum", "xtream_pass": ""}).status_code == 400
    assert http.put(f"/api/tokens/{mum}/login", auth=auth, json={"xtream_user": "", "xtream_pass": ""}).status_code == 200
    assert streams(mum) == streams(dad)  # cleared: back to the operator's login

    # a sync that removes the playlist just after the save looks for it must not leave an empty one behind
    published, aside = db.PLAYLIST, db.PLAYLIST.with_suffix(".aside")
    published.rename(aside)

    class Racy(type(published)):
        def exists(self, *args, **kwargs):
            return True

    db.PLAYLIST = Racy(published)
    try:
        http.put(f"/api/tokens/{mum}/login", auth=auth, json={"xtream_user": "mum", "xtream_pass": "x"})
        assert not published.exists()
    finally:
        db.PLAYLIST = published
        aside.rename(published)


def test_guide_renames():
    assert db.renamed([("BBCOne.uk", "BBC One")], [("BBC.One.uk", "BBC One"), ("BBC.Two.uk", "BBC Two")]) == {
        "BBCOne.uk": "BBC.One.uk"}
    assert db.renamed([("a.uk", "")], [("b.uk", ""), ("c.uk", "")]) == {}  # no name is no evidence
    # a channel missing for a day is not renamed into a sibling that was there all along
    assert db.renamed([("lon.uk", "BBC One"), ("sco.uk", "BBC One")], [("sco.uk", "BBC One")]) == {}
    # names in any script are compared whole, never boiled down to their digits
    assert db.renamed([("rossiya1.ru", "Россия 1")], [("match.ru", "Матч ТВ 1"), ("ntv.ru", "НТВ")]) == {}
    assert db.renamed([("r1.ru", "Россия 1")], [("Rossiya.1.HD.ru", "Россия 1 HD")]) == {"r1.ru": "Rossiya.1.HD.ru"}
    assert db.renamed([("a.uk", "1")], [("b.uk", "1 HD")]) == {}  # digits alone say nothing

    db.put("upstream_url", upstream(("d.fr", "France 2"), ("zz.uk", "Mystery"), ("c.us", "CNN")))
    sync.sync()
    # the supplier renames its channels: ids and display names both change
    db.put("upstream_url", upstream(("France2.HD.fr", "France 2 HD"), ("d1.fr", "France 2 +1"),
                                    ("zz1.uk", "Mystery HD"), ("zz2.uk", "Mystery FHD"), ("C.US", "CNN")))
    sync.sync()
    assert db.get("status")["error"] is None, db.get("status")
    rows = {c["id"]: c for c in db.channels()}
    assert rows["101"]["tvg"] == "France2.HD.fr"  # followed, and not to its +1
    assert rows["102"]["tvg"] == "zz.uk"  # two equally good successors: left for the operator
    assert rows["103"]["tvg"] is None  # only the case changed, which already matches
    assert db.get("status")["renamed_guide_ids"] == [["d.fr", "France2.HD.fr"]]
    assert db.get("status")["renamed_guide_count"] == 1

    # a supplier that renames its whole id scheme: every channel follows, quickly, and the status the
    # editor polls every second names only a few of the moves
    n = 20000
    guide = [(f"Chan{i}.uk", f"Channel {i}") for i in range(n)]
    db.put("upstream_url", upstream(*guide))
    sync.sync()
    db.import_channels([{"id": f"s{i}", "grp": "Big", "url": f"http://x/{i}", "extra": None, "up_name": name,
                         "up_icon": None, "up_lcn": None, "up_tvg": i} for i, name in guide], playlist=True)
    db.put("upstream_url", upstream(*[(f"Chan.{i}.HD.uk", f"Channel {i} HD") for i in range(n)]))
    started = time.monotonic()
    sync.sync()
    assert time.monotonic() - started < 10, "following renames must not scan every channel once per rename"
    status = db.get("status")
    assert status["error"] is None and status["renamed_guide_count"] == n
    assert len(status["renamed_guide_ids"]) == 20 and ["Chan0.uk", "Chan.0.HD.uk"] in status["renamed_guide_ids"]
    assert {c["tvg"] for c in db.channels() if c["grp"] == "Big"} == {f"Chan.{i}.HD.uk" for i in range(n)}


def test_version():
    from app import version

    sha = "0123456789abcdef0123456789abcdef01234567"
    root = Path(tempfile.mkdtemp())
    loose, packed, detached = (root / name for name in ("loose", "packed", "detached"))
    for git in (loose, packed):
        git.mkdir()
        (git / "HEAD").write_text("ref: refs/heads/main\n")
    (loose / "refs/heads").mkdir(parents=True)
    (loose / "refs/heads/main").write_text(sha + "\n")
    (packed / "packed-refs").write_text(f"# pack-refs with: peeled fully-peeled sorted\n{sha} refs/heads/main\n")
    detached.mkdir()
    (detached / "HEAD").write_text("fedcba9876543210fedcba9876543210fedcba98\n")  # git checkout <sha>
    assert version.commit(loose) == version.commit(packed) == "0123456"
    assert version.commit(detached) == "fedcba9"
    assert version.commit(root / "missing") is None
    with TestClient(app) as http:
        assert http.get("/api/state", auth=("admin", "pw")).json()["version"] == version.VERSION


def test_playlist_guide():
    assert xtream.guide_url("http://h:8080", "u", "pa ss") == "http://h:8080/xmltv.php?username=u&password=pa%20ss"
    header = WWW / "header.m3u"
    for first, found in [('#EXTM3U url-tvg="http://a/e.xml.gz,http://b/x.xml"', "http://a/e.xml.gz"),
                         ('#EXTM3U x-tvg-url="https://c/g.xml"', "https://c/g.xml"),
                         ('#EXTM3U tvg-url="http://d/t.xml"', "http://d/t.xml"),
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

    # each guide id resolves to one guide: premium where it has programmes, then the provider's own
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
    with TestClient(app) as http:  # the editor's Guide ID list: one entry per id, labelled with its guide
        listed = {e[0]: e for e in http.get("/api/channels", auth=("admin", "pw")).json()["guide"]}
    assert listed["d.fr"] == ["d.fr", "France 2", "premium", True] and "D.FR" not in listed
    assert listed["c.us"] == ["c.us", "CNN (provider)", "playlist", True]
    assert listed["e.uk"] == ["e.uk", "Empty (provider)", "playlist", False]

    # dropping the premium guide address hands every id to the provider's own guide
    premium = db.get("upstream_url")
    db.put("upstream_url", "")
    sync.sync()
    assert db.get("status")["upstream_bytes"] is None and not db.UPSTREAM.exists()
    assert "D.FR" in guide()[1] and "d.fr" not in guide()[1]
    db.put("upstream_url", premium)
    sync.sync()

    # a big line-up resolves quickly
    many = [{"id": f"x{i}", "grp": "Many", "url": f"http://x/{i}", "extra": None, "up_name": "",
             "up_icon": None, "up_lcn": None, "up_tvg": f"m{i}.uk"} for i in range(20000)]
    db.import_channels(many, playlist=True)
    started = time.monotonic()
    db.layout()
    assert time.monotonic() - started < 5, "resolving guide IDs must not scan the guides once per channel"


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
    # an import that fails after the download: the line-up is cleared and refilled together, or not at all
    read, xtream.read_channels = xtream.read_channels, lambda *login: [{"id": "999"}]  # a row the import cannot store
    sync.sync(reset=True)
    xtream.read_channels = read
    assert db.get("status")["error"] and db.channels() == before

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


if __name__ == "__main__":
    server = HTTPServer(("127.0.0.1", 0), partial(Provider, directory=WWW))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test_guide_only()
    test_playlist()
    test_xtream()
    test_serving()
    test_viewer_login()
    test_guide_renames()
    test_version()
    test_playlist_guide()
    test_full_reset()
    print("ok")
