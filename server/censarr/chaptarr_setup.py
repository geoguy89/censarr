"""Finding Chaptarr, and picking folders, so neither has to be typed.

Chaptarr gives its own page the API key from /initialize.json, behind the same
login rule as the page. When its owner has turned login off for local
addresses, that answers here too. When it asks for a login instead, only the
address is found and the key still has to be pasted.

Addresses are guesses until one answers as Chaptarr, so the saved key is never
sent to them.
"""

from __future__ import annotations

import os
import socket
import struct
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import arr, audiobooks, config

PORT = 8789
TIMEOUT = 4.0
ROUTES = Path("/proc/net/route")
# Holds media in some installs and nothing in most, so shown only when used.
MAYBE_MEDIA = ("/media", "/mnt", "/srv", "/home")


def gateway() -> str:
    """The Docker host as this container sees it, or ""."""
    try:
        rows = [line.split() for line in ROUTES.read_text().splitlines()[1:]]
        return next((socket.inet_ntoa(struct.pack("<L", int(row[2], 16)))
                     for row in rows if row[1] == "00000000" and row[2] != "00000000"), "")
    except (OSError, ValueError, IndexError, struct.error):
        return ""


def candidates(settings, typed: str = "") -> list[str]:
    """Where to look, best guess first."""
    hosts = [gateway(), "chaptarr", "host.docker.internal"]
    for address in (settings.sonarr.url, settings.radarr.url, settings.plex_url,
                    settings.jellyfin_url):
        hosts.append(urlsplit(address or "").hostname or "")
    guesses = [f"http://{h}:{PORT}" for h in hosts if h and ":" not in h]
    return list(dict.fromkeys(a for a in (typed, settings.chaptarr.url, *guesses) if a))


def probe(address: str) -> dict | None:
    """What answers there: None, or {"url", "key"} with key "" if it wants a login."""
    base = address.rstrip("/")
    try:
        answer = httpx.get(f"{base}/initialize.json", timeout=TIMEOUT)
        if answer.status_code != 200:
            page = httpx.get(f"{base}/login", timeout=TIMEOUT)
            asks = page.status_code == 200 and "chaptarr" in page.text[:4000].lower()
            return {"url": base, "key": ""} if asks else None
        body = answer.json()
        key = body.get("apiKey") if isinstance(body, dict) else None
        if not isinstance(key, str) or not key:
            return None
        # Readarr and its relatives answer the same way; only the name differs.
        name = audiobooks.Chaptarr(base, key).test()["app"]
        return {"url": base, "key": key} if "chaptarr" in name.lower() else None
    except (httpx.HTTPError, httpx.InvalidURL, arr.ArrError, ValueError, AttributeError):
        return None


def find(settings, typed: str = "") -> dict | None:
    """The best answer among the places Chaptarr usually is."""
    places = candidates(settings, typed)
    with ThreadPoolExecutor(max_workers=max(1, len(places))) as pool:
        found = [f for f in pool.map(probe, places) if f]
    return next((f for f in found if f["key"]), found[0] if found else None)


def library_folders(client) -> tuple[list[str], list[str]]:
    """Chaptarr's audiobook folders: those that exist here, and those not mounted."""
    rows = [r for r in (client._get("rootfolder") or []) if r.get("path")]
    chosen = [r for r in rows if r.get("isEffectiveDefaultAudiobook")] or rows
    paths = list(dict.fromkeys(str(Path(r["path"])) for r in chosen))
    return [p for p in paths if usable(Path(p))], [p for p in paths if not Path(p).is_dir()]


def usable(path: Path) -> bool:
    """Could this be an audiobook folder? The same rule saving applies."""
    try:
        audiobooks.approved_roots(config.Settings(audiobook_roots=[str(path)]))
        return path.is_dir()
    except (ValueError, OSError):
        return False


def _starts(settings, visible: list[str]) -> list[Path]:
    extra = [p for p in MAYBE_MEDIA if Path(p).is_dir() and any(Path(p).iterdir())]
    paths = [Path(p) for p in (*visible, *extra, *settings.audiobook_roots)]
    app = Path(__file__).resolve().parents[1]
    return [p for p in dict.fromkeys(paths) if usable(p) and not app.is_relative_to(p)]


def browse(settings, visible: list[str], path: str = "") -> dict:
    """The folders inside `path`, or where to start when it is empty."""
    starts = _starts(settings, visible)
    if not path:
        return {"path": "", "parent": None, "folders": [_row(p, str(p)) for p in starts]}
    here = Path(path)
    if not here.is_absolute() or here.resolve() != here:
        raise ValueError("That is not a folder Cens-arr can open")
    if not any(here.is_relative_to(s) for s in starts):
        raise ValueError("That folder is outside the ones mounted into this container")
    with os.scandir(here) as entries:
        names = sorted((e.name for e in entries if not e.name.startswith(".")
                        and e.is_dir(follow_symlinks=False)), key=str.lower)
    return {"path": str(here), "parent": "" if here in starts else str(here.parent),
            "folders": [_row(here / n, n) for n in names if usable(here / n)]}


def _row(path: Path, name: str) -> dict:
    return {"path": str(path), "name": name}
