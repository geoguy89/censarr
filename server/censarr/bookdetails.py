"""What Chaptarr knows about each audiobook: title, author, series, narrator.

Its file list has only paths, so this is asked for separately, and only for
books that have files. It changes rarely and is kept on disk.
"""
from __future__ import annotations

import html
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from . import config

BATCH = 100
MAX_AGE = 24 * 3600
_LOCK = threading.Lock()
_KNOWN: dict = {"file": None, "at": 0.0, "key": "", "books": {}}


def write_json(path: Path, value) -> None:
    """Replace a file in one step, so a crash never leaves half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as handle:
            json.dump(value, handle, separators=(",", ":"))
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _file() -> Path:
    return config.CONFIG_DIR / "audiobook-details.json"


def _load() -> dict:
    global _KNOWN
    path = str(_file())
    if _KNOWN["file"] != path:
        saved = read_json(_file())
        books = saved.get("books")
        _KNOWN = {"file": path, "at": float(saved.get("at") or 0), "key": str(saved.get("key") or ""),
                  # Tidied here too: details saved by an earlier version hold every edition's series.
                  "books": {k: {**b, "series": series_name(b.get("series"))} for k, b in books.items()
                            if isinstance(b, dict)} if isinstance(books, dict) else {}}
    return _KNOWN


def forget() -> None:
    global _KNOWN
    with _LOCK:
        _KNOWN = {"file": None, "at": 0.0, "key": "", "books": {}}


def known(book_id) -> dict:
    with _LOCK:
        return _load()["books"].get(str(book_id), {}) if book_id else {}


def _text(value) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _prose(value) -> str:
    """A description as plain paragraphs; some arrive as HTML."""
    if not isinstance(value, str):
        return ""
    value = re.sub(r"(?i)<br\s*/?>|</p>", "\n", value)
    value = html.unescape(re.sub(r"<[^>]{0,200}>", "", value))
    return "\n".join(line for line in (_text(part) for part in value.splitlines()) if line)


def _names(value) -> list[str]:
    names = [_text(n) for n in value] if isinstance(value, list) else []
    return list(dict.fromkeys(n for n in names if n))


# Translations and box sets of a series, and wider worlds it belongs to.
_FOREIGN = re.compile(r"(?i)^(la|le|les|el|los|las|il|das|der|die|het|os)\b")
_EDITION = re.compile(r"(?i)\b(split|editions?|volumes|paperback|comics|publication order|chronological)\b")
_WIDER = re.compile(r"(?i)\b(world|\w*verse)\b")


def series_name(value) -> str:
    """One series and number, as "The Wheel of Time #7".

    Chaptarr joins the series of every edition of a book, lowest number first:
    "Kolo času #7.1, 7.2; The Wheel of Time #7, 7 pt. 1/2; La Roue du Temps #13".
    The lowest number is the closest series, so the first plain one is taken.
    """
    found = []
    for part in _text(value).split(";"):
        name, _, places = part.strip().partition(" #")
        if not name or name.startswith("#"):
            continue
        place = places.split(",")[0].strip()
        doubts = (any(c.isalpha() and not c.isascii() for c in name) or bool(_FOREIGN.search(name)),
                  bool(_EDITION.search(name)), not place, bool(_WIDER.search(name)))
        found.append((doubts, f"{name} #{place}" if place else name))
    return min(found, key=lambda f: f[0])[1] if found else ""


def clean(raw: dict, authors: dict) -> dict:
    """The parts of a Chaptarr book the page shows, checked."""
    released = _text(raw.get("releaseDate"))[:10]
    images = raw.get("images")
    return {"title": _text(raw.get("title")), "author": authors.get(raw.get("authorId"), ""),
            "series": series_name(raw.get("seriesTitle")), "narrators": _names(raw.get("narratorNames")),
            "released": released if re.fullmatch(r"\d{4}-\d\d-\d\d", released) else "",
            "genres": _names(raw.get("genres"))[:5], "overview": _prose(raw.get("overview")),
            "cover": bool(isinstance(images, list) and images)}


def update(client, key: str, wanted, everything=False, progress=None) -> bool:
    """Ask about books not known yet, or all of them when old. True if any were."""
    wanted = sorted({int(b) for b in wanted if str(b).isascii() and str(b).isdigit()})
    with _LOCK:
        have = _load()
        same = have["key"] == key
        old = everything or not same or time.time() - have["at"] > MAX_AGE
        books = dict(have["books"]) if same else {}
    ask = [b for b in wanted if old or str(b) not in books]
    if not ask:
        return False
    authors = {a.get("id"): _text(a.get("authorName"))
               for a in client._rows(client._get("author"), "author")}
    for at in range(0, len(ask), BATCH):
        if progress:
            progress("details", at, len(ask))
        batch = ask[at:at + BATCH]
        found = {row.get("id"): row for row in client._rows(client._get("book", bookIds=batch), "book")}
        # One it does not know is remembered as blank, not asked about each time.
        books = {**books, **{str(b): clean(found.get(b, {}), authors) for b in batch}}
    with _LOCK:
        global _KNOWN
        _KNOWN = {"file": str(_file()), "at": time.time() if old else have["at"], "key": key, "books": books}
        write_json(_file(), {"at": _KNOWN["at"], "key": key, "books": books})
    return True


def cover(settings, book_id: str) -> tuple[str, dict] | None:
    """Where Chaptarr keeps a book's cover, or None for an id that is not one."""
    if not settings.chaptarr.url or not (book_id.isascii() and book_id.isdigit()):
        return None
    return (f"{settings.chaptarr.url.rstrip('/')}/api/v1/mediacover/Books/{book_id}/cover.jpg",
            {"X-Api-Key": settings.chaptarr.api_key})


