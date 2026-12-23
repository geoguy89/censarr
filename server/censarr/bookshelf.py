"""The Audiobooks page's list, saved so it shows at once.

Building it means asking Chaptarr about every author and looking at every
file, which takes half a minute on a real library. The page gets the last
list straight away while a thread builds the next one. What a job changes is
looked up each time, and queueing a file checks it again, so an old list can
never cause the wrong file to be edited.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time

from . import arr, audiobooks, bookdetails, bookrecovery, config

# A small library is listed within this, and is then simply up to date.
WAIT_WITH_LIST = 0.25
WAIT_WITHOUT = 2.0
FORMAT = 1

_LOCK = threading.Lock()
_EMPTY = {"file": None, "key": "", "at": 0.0, "version": "", "items": None}
_SAVED: dict = dict(_EMPTY)
_RUN: dict = {"thread": None, "again": False, "progress": None, "error": "", "key": ""}


def _file():
    return config.CONFIG_DIR / "audiobook-list.json"


def _key(settings) -> str:
    """A list made with other settings is never shown."""
    value = [FORMAT, settings.audiobook_discovery, sorted(settings.audiobook_roots),
             settings.chaptarr.url, settings.chaptarr.api_key]
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def _saved(key: str) -> dict | None:
    global _SAVED
    path = str(_file())
    if _SAVED["file"] != path:
        found = bookdetails.read_json(_file())
        _SAVED = {**_EMPTY, "file": path}
        if isinstance(found.get("items"), list):
            _SAVED = {**_SAVED, **{k: found[k] for k in ("key", "at", "version", "items") if k in found}}
    return _SAVED if _SAVED["key"] == key and _SAVED["items"] is not None else None


def forget() -> None:
    """For tests: wait for a running update, then drop everything held."""
    global _SAVED
    thread = _RUN["thread"]
    if thread:
        thread.join(30)
    with _LOCK:
        _SAVED = dict(_EMPTY)
        _RUN.update(thread=None, again=False, progress=None, error="", key="")
    bookdetails.forget()


def _publish(key: str, items: list[dict]) -> None:
    global _SAVED
    shown = [items, [bookdetails.known(b) for b in sorted({i["book_id"] or 0 for i in items})]]
    version = hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:16]
    new = {"file": str(_file()), "key": key, "at": time.time(), "version": version, "items": items}
    bookdetails.write_json(_file(), {k: new[k] for k in ("key", "at", "version", "items")})
    with _LOCK:
        _SAVED = new


def _build(settings, key: str, fresh: bool) -> None:
    def say(step, done, total):
        _RUN["progress"] = {"step": step, "done": done, "total": total}

    items = audiobooks.catalog(settings, refresh=fresh, progress=say)
    _publish(key, items)
    if bookrecovery.check(items, settings, say):
        items = audiobooks.up_to_date(items, settings)
        _publish(key, items)
    if settings.audiobook_discovery != "chaptarr":
        return
    client = audiobooks.Chaptarr(settings.chaptarr.url, settings.chaptarr.api_key)
    if bookdetails.update(client, key, {i["book_id"] for i in items if i["book_id"]}, fresh, say):
        _publish(key, audiobooks.retitled(items))


def _work(settings, key: str, fresh: bool) -> None:
    while True:
        error = ""
        try:
            _build(settings, key, fresh)
        except (arr.ArrError, ValueError, OSError) as exc:
            error = str(exc) or type(exc).__name__
        except Exception as exc:  # noqa: BLE001 - or the page would wait for ever
            error = f"The library could not be read ({type(exc).__name__})"
            print(f"[censarr] audiobook list failed: {exc!r}", flush=True)
        with _LOCK:
            if not _RUN["again"]:
                _RUN.update(thread=None, progress=None, error=error)
                return
            _RUN["again"] = False
        settings = config.load()
        key, fresh = _key(settings), True
        _RUN["key"] = key


def _start(settings, key: str, fresh: bool) -> threading.Thread:
    with _LOCK:
        if _RUN["thread"]:
            # Refresh, or other settings, need a run that starts from now.
            _RUN["again"] = _RUN["again"] or fresh or _RUN["key"] != key
            return _RUN["thread"]
        thread = threading.Thread(target=_work, args=(settings, key, fresh),
                                  name="censarr-audiobooks", daemon=True)
        _RUN.update(thread=thread, progress={"step": "start", "done": 0, "total": 0}, error="", key=key)
        thread.start()
        return thread


def progress(settings) -> dict:
    with _LOCK:
        saved = _saved(_key(settings))
        return {"refreshing": _RUN["thread"] is not None, "progress": _RUN["progress"], "error": _RUN["error"],
                "version": saved["version"] if saved else "", "updated_at": saved["at"] if saved else None}


def view(settings, refresh=False, saved_only=False) -> dict:
    """The list as last saved, with an update under way unless `saved_only`."""
    key = _key(settings)
    with _LOCK:
        have = _saved(key)
    if not saved_only or have is None:
        thread = _start(settings, key, refresh)
        thread.join(WAIT_WITH_LIST if have else WAIT_WITHOUT)
    with _LOCK:
        have = _saved(key)
    now = progress(settings)
    if have is None and now["error"]:
        raise ValueError(now["error"])
    items = audiobooks.up_to_date(have["items"], settings) if have else []
    books = {str(b): {k: v for k, v in bookdetails.known(b).items() if k != "overview"}
             for b in {i["book_id"] for i in items if i["book_id"]}}
    return {"items": items, "books": books, "listed": have is not None, **now}
