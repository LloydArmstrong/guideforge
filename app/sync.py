"""Orchestration: a sync fetches upstream, brings the channel list up to date, and publishes.

A sync runs when the operator presses Sync now and on the schedule. Nothing else fetches or
publishes: editing the line-up only marks it as having changes waiting.
"""
import logging
import threading
from contextlib import contextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import db, ingest, m3u, publish, transform, xmltv, xtream

log = logging.getLogger(__name__)
scheduler = BackgroundScheduler()
# What a sync is doing right now, in words the edition line prints after "Stop press:", and the bytes
# of the download in hand as (done, total). In-process, which is why the app runs a single worker.
state = {"running": None, "progress": None}
_lock = threading.Lock()  # one sync at a time


def _status(**changes):
    db.put("status", {**db.get("status"), **changes})


def _step(doing):
    state.update(running=doing, progress=None)


def _progress(done, total):
    state["progress"] = (done, total)


@contextmanager
def _job(name):
    with _lock:
        _step(f"starting the {name}")
        try:
            yield
            _status(error=None, failed_at=None)
        except Exception as e:  # a failed run keeps what was published before
            log.exception("%s failed", name)
            _status(error=f"{name} failed: {e}", failed_at=state["running"])  # the step it stopped on, for the sync dialog
        finally:
            _step(None)


def mark_dirty():
    """Record that the line-up has edits the published files do not carry yet."""
    db.put("dirty", True)


def _guide_row(channel):
    """With no playlist, the guide's own channels are the line-up."""
    return {
        "id": channel["id"],
        "grp": transform.guess_group(channel["id"], channel["name"]),
        "url": None,
        "extra": None,
        "up_name": channel["name"],
        "up_icon": channel["icon"],
        "up_lcn": channel["lcn"],
        "up_tvg": channel["id"],
    }


def sources():
    """What is configured: (provider login or None, playlist address, guide address)."""
    login = (xtream.server_root(db.get("xtream_url")), db.get("xtream_user"), db.get("xtream_pass"))
    return (login if all(login) else None), db.get("playlist_url"), db.get("upstream_url")


def _refresh(login, playlist_url, guide_url, reset=False):
    """Download the configured sources and bring the channel list up to date.

    reset starts the line-up over from the provider, only once the channel list is in hand:
    a download that fails leaves the operator's line-up as it was.
    """
    guide = []
    if guide_url:
        _step("downloading the guide")
        tmp = db.UPSTREAM.with_suffix(".part")
        size = ingest.fetch(guide_url, tmp, _progress)
        _step("reading the guide")
        guide = xmltv.read_channels(tmp)
        if not guide:  # an error page or empty file must not replace a good cache
            raise ValueError("the guide address returned no <channel> elements, is it XMLTV?")
        tmp.replace(db.UPSTREAM)
        followed = sorted(db.set_epg_channels(guide).items())
        for was, now in followed:
            log.info("guide channel %s is now %s; its channels follow it", was, now)
        # the editor polls the status every second: name a few moves, count them all
        _status(upstream_bytes=size, renamed_guide_ids=followed[:20], renamed_guide_count=len(followed))
    else:  # no premium guide any more: its last download must not keep outranking the provider's own
        db.set_epg_channels([])
        db.UPSTREAM.unlink(missing_ok=True)
        _status(upstream_bytes=None)
    playlist_guide = None
    if login:
        _step("reading your channels from the provider")
        entries = list(xtream.read_channels(*login))
        if not entries:
            raise ValueError("the provider lists no live channels for this login")
        playlist_guide = xtream.guide_url(*login)
    elif playlist_url:
        _step("downloading the playlist from your provider")
        tmp = db.PLAYLIST.with_suffix(".download")
        try:
            ingest.fetch(playlist_url, tmp, _progress)
            entries = list(m3u.read_entries(tmp))
            playlist_guide = m3u.guide_url(tmp)
        finally:
            tmp.unlink(missing_ok=True)  # it holds the provider login; the database keeps what is needed
        if not entries:
            raise ValueError("the playlist address returned no channels, is it an M3U playlist?")
    else:
        entries = [_guide_row(c) for c in guide]
    db.import_channels(entries, playlist=bool(login or playlist_url), reset=reset)
    if reset:
        _status(renamed_guide_ids=[], renamed_guide_count=0)  # any it followed were on channels now dropped
    _refresh_playlist_guide(playlist_guide)
    _status(last_sync=db.now())


def _refresh_playlist_guide(url):
    """Fetch the provider's own guide. A failure keeps the last good copy and never stops the sync."""
    if not url:
        db.set_playlist_guide([])
        db.PLAYLIST_GUIDE.unlink(missing_ok=True)
        _status(playlist_guide_bytes=None, playlist_guide_error=None)
        return
    tmp = db.PLAYLIST_GUIDE.with_suffix(".part")
    try:
        _step("downloading the playlist guide")
        size = ingest.fetch(url, tmp, _progress)
        _step("reading the playlist guide")
        chans = xmltv.read_channels(tmp)
        if not chans:
            raise ValueError("the playlist guide returned no <channel> elements")
        tmp.replace(db.PLAYLIST_GUIDE)
        db.set_playlist_guide(chans)
        _status(playlist_guide_bytes=size, playlist_guide_error=None)
    except Exception as e:  # its address holds the login, so it is never logged
        log.warning("playlist guide not refreshed, keeping the last copy: %s", e)
        _status(playlist_guide_error=f"playlist guide: {e}")
    finally:
        tmp.unlink(missing_ok=True)


def _build():
    _step("publishing the new edition")
    db.put("dirty", False)  # edits landing from here on wait for the next sync
    rows = db.layout()
    guide = {}  # guide channels in player order; the first channel using an id sets its overrides
    for row in rows:
        if row["xml"] and row["tvg"] not in guide:
            guide[row["tvg"]] = {**row, "id": row["tvg"]}
    programmes = 0
    sources = {"premium": db.UPSTREAM, "playlist": db.PLAYLIST_GUIDE}
    if any(path.exists() for path in sources.values()):
        programmes = transform.build(sources, db.OUTPUT, list(guide.values()))["programmes"]
    premium = sum(row["src"] == "premium" for row in guide.values())
    streams = [row for row in rows if row["url"]]
    if streams:
        transform.build_playlist(db.PLAYLIST, streams)
    else:
        db.PLAYLIST.unlink(missing_ok=True)
    _status(
        built_at=db.now(),
        output_bytes=db.OUTPUT.stat().st_size if db.OUTPUT.exists() else None,
        channels=len(rows),
        guide_channels=len(guide),
        premium_channels=premium,
        playlist_channels=len(guide) - premium,
        programmes=programmes,
    )
    log.info("published %d channels, %d with guide data (%d premium, %d playlist), %d programmes",
             len(rows), len(guide), premium, len(guide) - premium, programmes)
    if publish.enabled() and db.OUTPUT.exists():
        _step("uploading the guide to R2")
        try:
            publish.upload(db.OUTPUT)
        except Exception as e:  # the guide itself is published; say which half went wrong
            raise RuntimeError(f"R2 upload failed: {e}") from e


def sync(reset=False):
    """Fetch upstream, pick up new channels, and publish the playlist and guide. reset: see _refresh."""
    with _job("sync"):
        configured = sources()
        if not any(configured):
            return
        try:
            _refresh(*configured, reset=reset)
        except Exception:
            if db.get("dirty"):  # a failed download must not hold the operator's edits back
                doing = state["running"]
                _build()
                _step(doing)  # the failure is the download's, not this build's
            raise
        _build()


def sync_now(reset=False):
    # Said before the thread starts, so the editor's very next look already finds a sync under way.
    state["running"] = state["running"] or "starting the sync"
    threading.Thread(target=sync, args=(reset,), daemon=True).start()


def reset_now():
    """Start the line-up over from the provider, in the background."""
    sync_now(reset=True)


def trigger(spec):
    """'24' means every 24 hours; anything else is a 5-field crontab expression."""
    spec = spec.strip()
    if spec.replace(".", "", 1).isdigit():
        hours = float(spec)
        if hours < 0.25:
            raise ValueError("the shortest interval is 0.25 hours")
        return IntervalTrigger(hours=hours)
    return CronTrigger.from_crontab(spec)


def apply_schedule():
    scheduler.add_job(
        sync, trigger(db.get("schedule")), id="sync", replace_existing=True, misfire_grace_time=None, coalesce=True
    )


def next_sync():
    job = scheduler.get_job("sync")
    when = getattr(job, "next_run_time", None)
    return when.isoformat(timespec="seconds") if when else None


def start():
    apply_schedule()
    scheduler.start()
