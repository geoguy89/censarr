"""Chaptarr discovery and non-destructive staging for single-stream audiobooks.

The playable path is replaced only after verification. Original revisions live
outside the library; manifests are written before swapping for crash recovery.
No playback server integration is needed.
"""
from __future__ import annotations

import hashlib
import array
import sys
import wave
import json
import os
import shutil
import stat
import math
import tempfile
import threading
import time
import httpx
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import arr, asr, bookdetails, config, db, judge, media, words

FORMATS = {".m4b", ".mp3", ".m4a"}
CHUNK_SECONDS = 300
OVERLAP = 3
COLLAPSED_WORD_PAD = .15  # each side of a word Whisper gave no length
# Chaptarr only lists files author by author, which takes over half a minute
# on a real library. Its answer is remembered this long; what is on disk is
# still read every time.
ROWS_TTL = 300
CONFIRM_BATCH = 100
AUTHORS_AT_ONCE = 4     # requests to Chaptarr
FOLDERS_AT_ONCE = 8     # slow Unraid shares answer these side by side
AUTO_READ_SECONDS = 60  # spent recognising changed files before films get their turn
SPEECH_BEFORE = 30      # seconds of known speech heard again beside a silent piece
# Held while a record is written, and by a job from its journal to its commit,
# so that nothing settles a replacement that is still under way.
JOURNAL = threading.RLock()


class Chaptarr(arr.Client):
    api_version = "v1"

    @staticmethod
    def _rows(data, label):
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise arr.ArrError(f"Chaptarr returned an unsupported {label} catalog")
        return data

    def _get(self, path, **params):
        deadline = getattr(self, "_deadline", None)
        remaining = deadline - time.monotonic() if deadline else 15
        if remaining <= 0:
            raise arr.ArrError("Chaptarr catalog exceeded its time budget", discovery_fallback=False)
        self._timeout = min(15, remaining)
        return super()._get(path, **params)

    def files(self, progress=None):
        return self._within_budget(lambda: self._discover(progress))

    def files_by_id(self, ids):
        """Current records for exactly these files, or an ArrError."""
        return self._within_budget(lambda: self._by_id(ids))

    def _by_id(self, ids):
        found = []
        for at in range(0, len(ids), CONFIRM_BATCH):
            batch = ids[at:at+CONFIRM_BATCH]
            rows = self._rows(self._get("bookfile", bookFileIds=batch), "file")
            if sorted(str(row.get("id")) for row in rows) != sorted(map(str, batch)):
                raise arr.ArrError("Chaptarr did not return the selected files")
            found.extend(rows)
        return found

    def _within_budget(self, fetch):
        # Limit the impact of a large or unhealthy library; reuse connections.
        self._deadline = time.monotonic() + 90
        try:
            with httpx.Client() as client:
                self._http = client
                return fetch()
        finally:
            self.__dict__.pop("_http", None)
            self.__dict__.pop("_deadline", None)

    def _discover(self, progress=None):
        # Readarr-compatible bookfile endpoint. Some versions require bookId.
        try:
            rows = self._get("bookfile")
            if isinstance(rows, list) and rows:
                return self._rows(rows, "file")
        except arr.ArrError as exc:
            if not exc.discovery_fallback:
                raise
        # Chaptarr 0.9.1002.0 returns HTTP 500 for the unfiltered endpoint.
        # Readarr-compatible author-scoped calls avoid fetching the entire
        # (potentially very large) book metadata catalog and an API call
        # for each individual book. Fall back for older implementations.
        try:
            authors = self._get("author")
        except arr.ArrError as exc:
            if not exc.discovery_fallback:
                raise
            return self._files_by_book()
        ids = [author["id"] for author in self._rows(authors, "author") if author.get("id")]
        files = []
        with ThreadPoolExecutor(AUTHORS_AT_ONCE) as pool:
            try:
                for done, rows in enumerate(pool.map(self._files_by_author, ids), 1):
                    files.extend(rows)
                    if progress:
                        progress("chaptarr", done, len(ids))
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
        return files

    def _files_by_author(self, author_id):
        try:
            rows = self._get("bookfile", authorId=author_id)
        except arr.ArrError as exc:
            if not exc.discovery_fallback:
                raise
            rows = self._files_by_book(authorId=author_id)
        return self._rows(rows, "file")

    def _files_by_book(self, **params):
        books = self._get("book", **params)
        files = []
        for book in self._rows(books, "book"):
            if not book.get("id") or book.get("hasFile") is False:
                continue
            rows = self._get("bookfile", bookId=book["id"])
            for row in self._rows(rows, "file"):
                files.append({**row, "_book_title": book.get("title", "")})
        return files



def approved_roots(settings):
    roots = []
    store = config.CONFIG_DIR.resolve()
    for value in settings.audiobook_roots:
        root = Path(value)
        if not root.is_absolute() or root.resolve() != root or root.resolve() == Path("/"):
            raise ValueError("Audiobook roots must be canonical absolute paths, not /")
        if store.is_relative_to(root) or root.is_relative_to(store):
            raise ValueError("Backup storage and audiobook roots must be separate")
        roots.append(root)
    if not roots:
        raise ValueError("Configure at least one audiobook root")
    return roots


def protected_path(path, settings):
    # Old video routes must not add/remove tracks inside audiobook libraries.
    # Protect resolved aliases and M4B files even with the integration disabled.
    if path.suffix.lower() == ".m4b":
        return True
    try:
        resolved = path.resolve()
        return any(resolved.is_relative_to(Path(value).resolve())
                   for value in settings.audiobook_roots if Path(value).is_absolute())
    except (ValueError, OSError, RuntimeError):
        return True


def safe_path(value, settings):
    path = Path(value)
    if not path.is_absolute() or path.suffix.lower() not in FORMATS:
        raise ValueError("Unsupported audiobook path")
    if path.resolve() != path or path.is_symlink():
        raise ValueError("Symlink or noncanonical audiobook path; not editing")
    if not any(path.is_relative_to(root) and path != root
               and not any(part.startswith(".") for part in path.relative_to(root).parts)
               for root in approved_roots(settings)):
        raise ValueError("Audiobook is outside the approved library roots or hidden")
    if path.exists() and not path.is_file():
        raise ValueError("Audiobook is not a regular file")
    return path


def stat_signature(st):
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Audiobook is not a regular file")
    return [st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev, st.st_ctime_ns]


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_unchanged(path, settings, expected, checksum=None):
    safe_path(str(path), settings)
    if signature(path) != expected or (checksum is not None and digest(path) != checksum):
        raise ValueError("Audiobook changed during processing; original left untouched")
    if signature(path) != expected:
        raise ValueError("Audiobook changed during verification")


def override_key(path, revision):
    return f"audiobook:{revision}:{path}"


def digest(path):
    h = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        before = stat_signature(os.fstat(f.fileno()))
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
        if stat_signature(os.fstat(f.fileno())) != before:
            raise ValueError("File changed while hashing")
    return h.hexdigest()


def audio_digest(path):
    # Packet hash, independent of container tags and cover art. Chaptarr may
    # retag a file without replacing the recording.
    result = media._run([media.FFMPEG, "-nostdin", "-v", "error", "-i", str(path),
                         "-map", "0:a:0", "-c:a", "copy", "-f", "hash", "-hash", "sha256", "-"])
    if result.returncode or not result.stdout.startswith("SHA256="):
        raise media.MediaError("Unable to fingerprint audiobook audio")
    return result.stdout.strip().partition("=")[2]


def signature(path):
    return stat_signature(path.stat(follow_symlinks=False))


def store_for(path):
    key = hashlib.sha256(str(path).encode()).hexdigest()
    folder = config.CONFIG_DIR.resolve() / "audiobook-backups" / key
    if folder.resolve() != folder:
        raise ValueError("Symlink in audiobook backup storage")
    return folder


def read_manifest(path):
    p = store_for(path) / "manifest.json"
    if p.is_symlink():
        raise ValueError("Symlink audiobook manifest")
    if not p.exists():
        return {}
    result = json.loads(p.read_text())
    if not isinstance(result, dict) or result.get("path") != str(path):
        raise ValueError("Audiobook manifest does not match path")
    if set(result) == {"path"}:
        return {}  # a rolled back first replacement
    def sha(value):
        return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    if not sha(result.get("original")):
        raise ValueError("Audiobook manifest has no verified original revision")
    if result.get("pending") is True:
        if not sha(result.get("input")) or not sha(result.get("output")):
            raise ValueError("Audiobook replacement journal is incomplete")
    elif result.get("status") not in ("scanned", "censored", "restored"):
        raise ValueError("Unknown audiobook manifest status")
    elif result["status"] != "scanned" and not sha(result.get("output")):
        raise ValueError("Audiobook manifest has no verified output revision")
    return result


def write_manifest(path, record):
    with JOURNAL:
        _write_manifest(path, record)


def _write_manifest(path, record):
    folder = store_for(path)
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as f:
        tmp = Path(f.name)
        json.dump({**record, "path": str(path)}, f)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(tmp, folder / "manifest.json")
        sync_dir(folder)
        sync_dir(folder.parent)
        sync_dir(folder.parent.parent)
    finally:
        tmp.unlink(missing_ok=True)


def backup_path(path, revision):
    if len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
        raise ValueError("Invalid audiobook revision")
    backup = store_for(path) / (revision + path.suffix.lower())
    if backup.is_symlink():
        raise ValueError("Symlink audiobook backup")
    return backup


def status_for(path, record=None, current=None):
    record = read_manifest(path) if record is None else record
    if not record:
        return "unscanned", False
    if record.get("pending"):
        return "recovery required", backup_path(path, record["original"]).is_file()
    if record.get("signature") != (current or signature(path)):
        return "changed", False
    original = record.get("original")
    available = bool(record.get("status") == "censored" and original and backup_path(path, original).is_file())
    return record.get("status", "unscanned"), available


def folder_id(path):
    return hashlib.sha256(str(path).encode()).hexdigest()


def folder_files(settings):
    # Explicitly configured folders only; never traverse symlinks, hidden
    # directories, or staging artifacts. Report an inaccessible root instead
    # of silently treating a missing Docker mount as an empty library.
    if not settings.audiobook_roots:
        raise ValueError("Configure at least one audiobook root")
    for root in approved_roots(settings):
        if not root.is_dir():
            raise ValueError(f"Audiobook root is missing or unsafe: {root}")
        def onerror(exc):
            raise exc
        for directory, subdirs, filenames in os.walk(root, followlinks=False, onerror=onerror):
            subdirs[:] = [name for name in subdirs if not name.startswith(".")
                          and not (Path(directory) / name).is_symlink()]
            for name in filenames:
                path = Path(directory) / name
                # catalog() checks each path; it also skips symlinked files.
                if name.startswith(".") or path.suffix.lower() not in FORMATS:
                    continue
                yield {"id": folder_id(path), "path": str(path)}


def root_health(settings):
    roots = []
    for value in approved_roots(settings):
        exists = value.is_dir()
        readable = exists and os.access(value, os.R_OK | os.X_OK)
        writable = readable and os.access(value, os.W_OK)
        if writable:
            writable = not (os.statvfs(value).f_flag & getattr(os, "ST_RDONLY", 1))
        roots.append({"path": str(value), "readable": readable, "writable": writable})
    return roots


def writable_destination(path):
    return (bool(path.stat(follow_symlinks=False).st_mode & 0o222)
            and os.access(path.parent, os.W_OK | os.X_OK)
            and not (os.statvfs(path.parent).f_flag & getattr(os, "ST_RDONLY", 1)))


def eligible_actions(status, available, restore, job, writable=True):
    if not available or status == "review required":
        return []
    if job and job["status"] in ("queued", "running"):
        return []
    if status == "recovery required":
        return ["restore"] if restore and writable else []
    if status == "censored":
        return (["scan", "recensor", "restore"] if writable else ["scan"]) if restore else []
    return ["scan", "clean"] if writable else ["scan"]


def selection_token(item):
    # Nanosecond timestamps are too large for JavaScript's exact integers.
    # An opaque server-generated token preserves the complete identity.
    value = [item["source"], item["id"], item["path"], item["signature"]]
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


_ROWS_LOCK = threading.Lock()   # also keeps two requests from listing at once
_ROWS = {"key": None, "at": 0.0, "rows": ()}


def forget_rows():
    with _ROWS_LOCK:
        _ROWS.update(key=None, at=0.0, rows=())


def _rows_key(settings):
    return settings.chaptarr.url, settings.chaptarr.api_key


def chaptarr_rows(settings, refresh=False, progress=None):
    key = _rows_key(settings)
    with _ROWS_LOCK:
        if not refresh and _ROWS["key"] == key and time.monotonic() - _ROWS["at"] < ROWS_TTL:
            return _ROWS["rows"]
        rows = tuple(Chaptarr(*key).files(progress))
        # An empty answer may be a library still loading; ask again next time.
        _ROWS.update(key=key if rows else None, at=time.monotonic(), rows=rows)
        return rows


def confirmed_rows(settings, wanted):
    """Fresh Chaptarr records for the picked files only.

    Falls back to listing everything again if Chaptarr cannot answer for
    exactly those files, for instance because one was deleted.
    """
    key = _rows_key(settings)
    with _ROWS_LOCK:
        known = {str(row.get("id")): row for row in _ROWS["rows"]} if _ROWS["key"] == key else {}
    ids = sorted(int(i) for i in wanted if i.isascii() and i.isdigit())
    if not ids:
        return ()
    try:
        rows = Chaptarr(*key).files_by_id(ids)
    except arr.ArrError as exc:
        if not exc.discovery_fallback:
            raise
        return tuple(row for row in chaptarr_rows(settings, refresh=True) if str(row.get("id")) in wanted)
    if any(known.get(str(row["id"]), row).get("path") != row.get("path") for row in rows):
        forget_rows()    # the list on screen is out of date
    return tuple({**known.get(str(row["id"]), {}), **row} for row in rows)


class _Listing:
    """The checks of safe_path and writable_destination for a whole library.

    On a network or Unraid share every file system call is slow, and a file's
    folder and backups cost far more of them than the file. Each folder is
    looked at once per listing. Jobs still make the full checks themselves.
    """
    def __init__(self, settings):
        self.roots = approved_roots(settings)
        self._canonical = {}
        self._writable = {}
        backups = config.CONFIG_DIR.resolve() / "audiobook-backups"
        try:
            # Unusual storage gets the full check for every file instead.
            self._backed_up = None if backups.is_symlink() else set(os.listdir(backups))
        except FileNotFoundError:
            self._backed_up = set()

    def find(self, value):
        """(path, stat or None when missing), or ValueError if not allowed."""
        path = Path(value)
        folder = path.parent
        if not path.is_absolute() or path.suffix.lower() not in FORMATS:
            raise ValueError("Unsupported audiobook path")
        if not any(path.is_relative_to(root) and path != root
                   and not any(part.startswith(".") for part in path.relative_to(root).parts)
                   for root in self.roots):
            raise ValueError("Audiobook is outside the approved library roots or hidden")
        if folder not in self._canonical:
            self._canonical[folder] = folder.resolve() == folder
        if not self._canonical[folder]:
            raise ValueError("Symlink or noncanonical audiobook path")
        try:
            found = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return path, None
        if not stat.S_ISREG(found.st_mode):
            raise ValueError("Audiobook is not a regular file")
        return path, found

    def has_record(self, path):
        return self._backed_up is None or folder_id(path) in self._backed_up

    def record(self, path):
        return read_manifest(path) if self.has_record(path) else {}

    def writable(self, path, found):
        folder = path.parent
        if folder not in self._writable:
            self._writable[folder] = (os.access(folder, os.W_OK | os.X_OK)
                                      and not (os.statvfs(folder).f_flag & getattr(os, "ST_RDONLY", 1)))
        return bool(found.st_mode & 0o222) and self._writable[folder]


def _state(listing, path, found):
    """What is on disk for one audiobook, and what Cens-arr has done to it."""
    available = found is not None
    sig, restore, hits, error, original, writable = None, False, 0, "", "", False
    status = "missing"
    if available:
        try:
            sig = stat_signature(found)
            record = listing.record(path)
            status, restore = status_for(path, record, sig)
            hits = record.get("muted", 0)
            original = record.get("original", "") if status in ("censored", "scanned", "restored") else ""
            writable = listing.writable(path, found)
        except FileNotFoundError:
            available = False
        except (ValueError, OSError, KeyError, TypeError, RuntimeError):
            status = "review required"
            error = "File or backup state could not be verified; left untouched"
    return {"available": available, "signature": sig, "status": status, "can_restore": restore,
            "scan_hits": hits, "error": error, "original_revision": original,
            "size": sig[0] if available and sig else 0, "writable": writable}


def latest_jobs():
    """The newest job for each audiobook, by path."""
    rows = db.connect().execute(
        "SELECT path, id, status, muted, action, audiobook_signature FROM job "
        "WHERE kind='audiobook' ORDER BY id").fetchall()
    return {row["path"]: {k: row[k] for k in row.keys() if k != "path"} for row in rows}


def _finished(item, job):
    """An item with its job, and what can be done to it now."""
    whole = {**item, "job": job, "actions": eligible_actions(
        item["status"], item["available"], item["can_restore"], job, item["writable"])}
    return {**whole, "selection_token": selection_token(whole)}


def up_to_date(items, settings):
    """A saved list with everything Cens-arr itself may have changed since."""
    listing, jobs, fresh = _Listing(settings), latest_jobs(), []
    for item in items:
        path = Path(item["path"])
        if listing.has_record(path) or item["status"] not in ("unscanned", "missing"):
            try:
                item = {**item, **_state(listing, *listing.find(item["path"]))}
            except ValueError:
                continue
        fresh.append(_finished(item, jobs.get(item["path"])))
    return fresh


def _in_order(items):
    return sorted(items, key=lambda i: (i["title"].lower(), i["name"]))


def retitled(items):
    """The same list under the titles Chaptarr has given since."""
    return _in_order({**i, "title": bookdetails.known(i["book_id"]).get("title") or i["title"]} for i in items)


def _seconds(row, size):
    """Roughly how long a file plays, from its size and bit rate."""
    info = row.get("mediaInfo")
    rate = str(info.get("audioBitRate") or "") if isinstance(info, dict) else ""
    number = rate.split(" ")[0]
    kbps = int(number) if number.isascii() and number.isdigit() else 0
    return round(size * 8 / (kbps * 1000)) if kbps >= 8 else 0


def _look(listing, rows, progress):
    """(path, state on disk) for each row that is an audiobook in the library.

    Folders are looked at side by side, each by one thread, so what is
    remembered about a folder is never worked out twice.
    """
    folders = {}
    for at, row in enumerate(rows):
        folders.setdefault(os.path.dirname(row["path"]), []).append(at)

    def folder(places):
        found = {}
        for at in places:
            try:
                path, status = listing.find(rows[at]["path"])
            except ValueError:
                continue
            found[at] = (path, _state(listing, path, status))
        return len(places), found

    seen, done = {}, 0
    with ThreadPoolExecutor(FOLDERS_AT_ONCE) as pool:
        for count, found in pool.map(folder, folders.values()):
            seen.update(found)
            done += count
            if progress:
                progress("files", done, len(rows))
    return seen


def catalog(settings, refresh=False, only=None, progress=None):
    """Every approved audiobook, or with `only` just those ids, confirmed now."""
    listing = _Listing(settings)
    folders = settings.audiobook_discovery == "folders"
    if folders:
        rows = folder_files(settings)
    else:
        rows = chaptarr_rows(settings, refresh, progress) if only is None else confirmed_rows(settings, only)
    rows = [row for row in rows
            if isinstance(row.get("id"), (int, str)) and not isinstance(row.get("id"), bool) and row["id"]
            and (only is None or str(row["id"]) in only) and isinstance(row.get("path"), str)]
    looked = _look(listing, rows, progress)
    jobs = latest_jobs()
    items = []
    seen = set()
    seen_paths = set()
    for at, row in enumerate(rows):
        # Explicit root selection + audio extension; never process ebooks.
        if at not in looked or str(row["id"]) in seen:
            continue
        path, state = looked[at]
        if str(path) in seen_paths:
            continue
        seen.add(str(row["id"]))
        seen_paths.add(str(path))
        title = (bookdetails.known(row.get("bookId")).get("title") or row.get("_book_title")
                 or (row["book"].get("title") if isinstance(row.get("book"), dict) else ""))
        if not isinstance(title, str):
            title = ""
        root_level = path.parent in listing.roots
        group = ("chaptarr:" + str(row["bookId"]) + ":" + str(row.get("editionId") or "")
                 if row.get("bookId") else "folder:" + folder_id(path if root_level else path.parent))
        items.append(_finished(
            {"id": str(row["id"]), "source": "audiobook-folder" if folders else "chaptarr",
             "book_id": row.get("bookId"), "edition_id": row.get("editionId"),
             "group": group, "title": title or (path.stem if root_level else path.parent.name),
             "name": path.name, "path": str(path), "seconds": _seconds(row, state["size"]), **state},
            jobs.get(str(path))))
    return _in_order(items)


def auto_queue(settings, previous):
    """Require a stable inventory across two successful polls before enqueueing.
    A manual restore is never automatically undone.
    """
    from . import bookrecovery
    seen = {}
    queued = 0
    enough = time.monotonic() + AUTO_READ_SECONDS
    for item in catalog(settings, refresh=True):
        if "clean" not in item["actions"]:
            continue
        path = Path(item["path"])
        sig = item["signature"]
        key = (item["id"], str(path))
        seen[key] = sig
        if previous.get(key) != sig:
            continue
        if item["status"] not in ("changed", "unscanned") and not (
                item["status"] == "scanned" and item["scan_hits"]):
            continue
        last_job = item["job"]
        if last_job and last_job["status"] in ("queued", "running"):
            continue
        if last_job and last_job["status"] in ("failed", "cancelled") and (
                not last_job["audiobook_signature"] or json.loads(last_job["audiobook_signature"]) == sig):
            continue
        if item["status"] == "changed":
            if time.monotonic() > enough:
                continue    # its turn comes at the next poll
            try:
                if bookrecovery.recognise(path, settings, read_manifest(path)).get("signature") == sig:
                    continue    # only its date, permissions or place on disk changed
            except (media.MediaError, ValueError, OSError) as exc:
                print(f"[censarr] audiobook could not be read: {path.name}: {exc}", flush=True)
                del seen[key]
                continue
        if db.enqueue("audiobook", item["title"], str(path), item["name"],
                      item["source"], item["id"], action="clean", audiobook_signature=json.dumps(sig)):
            queued += 1
    return queued, seen


def played_seconds(path):
    """How long the recording really is, from reading all of it.

    An MP3 without a length in its header, or made by joining several, says
    it is far shorter than it is, and the rest would never be listened to.
    """
    result = media._run([media.FFMPEG, "-nostdin", "-v", "error", "-nostats", "-i", str(path),
                         "-map", "0:a:0", "-c", "copy", "-progress", "pipe:1", "-f", "null", "-"])
    times = [line.partition("=")[2].strip() for line in result.stdout.splitlines()
             if line.startswith("out_time_us=")]
    if result.returncode or not times or not times[-1].isdigit():
        raise media.MediaError("Could not measure the length of the audiobook")
    return int(times[-1]) / 1_000_000


def probe_details(path):
    result = media._run([media.FFPROBE, "-v", "error", "-show_format",
                         "-show_streams", "-show_chapters", "-of", "json", str(path)])
    if result.returncode:
        raise media.MediaError("Cannot read audiobook")
    data = json.loads(result.stdout)
    audio = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    other = [s for s in data.get("streams", []) if s.get("codec_type") != "audio"
             and not (s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic"))
             and not (s.get("codec_type") == "data" and s.get("codec_tag_string") == "text" and data.get("chapters"))]
    duration = float(data.get("format", {}).get("duration") or 0)
    if audio and data.get("format", {}).get("format_name") == "mp3":
        duration = played_seconds(path)
    if len(audio) != 1 or other or not math.isfinite(duration) or not duration > 0:
        raise media.MediaError("Expected one audiobook audio stream, optional cover and chapters")
    return data, audio[0], duration


def verify(source, candidate):
    before, a, duration = probe_details(source)
    after, b, length = probe_details(candidate)
    if (abs(duration - length) > .1 or a["channels"] != b["channels"] or a["sample_rate"] != b["sample_rate"]
            or a.get("codec_name") != b.get("codec_name")):
        raise media.MediaError("Audiobook duration, channels or sample rate changed")
    chapters = before.get("chapters", [])
    other = after.get("chapters", [])
    if len(chapters) != len(other):
        raise media.MediaError("Audiobook chapters were lost")
    for x, y in zip(chapters, other):
        if (any(abs(float(x[k])-float(y[k])) > .1 for k in ("start_time", "end_time"))
                or x.get("tags", {}) != y.get("tags", {})):
            raise media.MediaError("Audiobook chapter timing or title changed")
    if sum(s.get("disposition", {}).get("attached_pic", 0) for s in before["streams"]) != sum(s.get("disposition", {}).get("attached_pic", 0) for s in after["streams"]):
        raise media.MediaError("Audiobook cover stream was lost")
    if any(s.get("disposition", {}).get("attached_pic") for s in before["streams"]):
        def artwork_hash(p):
            r = media._run([media.FFMPEG, "-v", "error", "-i", str(p),
                            "-map", "0:v", "-c", "copy", "-f", "hash", "-hash", "sha256", "-"])
            if r.returncode:
                raise media.MediaError("Could not verify embedded cover art")
            return r.stdout
        if artwork_hash(source) != artwork_hash(candidate):
            raise media.MediaError("Audiobook artwork changed")
    # ffmpeg's muxers may regenerate technical tags but must preserve book tags.
    tags = {k.lower(): v for k, v in before["format"].get("tags", {}).items()}
    got = {k.lower(): v for k, v in after["format"].get("tags", {}).items()}
    technical = {"major_brand", "minor_version", "compatible_brands", "encoder"}
    for k, value in tags.items():
        if k not in technical and got.get(k) != value:
            raise media.MediaError(f"Audiobook metadata changed: {k}")
    result = media._run([media.FFMPEG, "-nostdin", "-v", "error", "-xerror",
                         "-i", str(candidate), "-map", "0:a:0", "-f", "null", "-"])
    if result.returncode:
        raise media.MediaError("Audiobook failed full decode verification")


def mute_script(spans, fade):
    # A linear product of thousands of expressions is costly for a multi-hour
    # audiobook and may exceed FFmpeg's parser recursion depth. Merge overlaps
    # in fade regions and use a balanced decision tree over time instead.
    fade = max(.001, fade)
    merged = []
    for start, end in sorted(spans):
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            raise ValueError("Invalid audiobook mute interval")
        if merged and start - merged[-1][1] <= 2*fade:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    def expr(parts):
        if len(parts) == 1:
            start, end = parts[0]
            return (f"min(1,max(0,({start:.3f}-t)/{fade:.3f})"
                    f"+max(0,(t-{end:.3f})/{fade:.3f}))")
        mid = len(parts)//2
        boundary = (parts[mid-1][1]+parts[mid][0])/2
        return f"if(lt(t,{boundary:.6f}),{expr(parts[:mid])},{expr(parts[mid:])})"
    # ASR timestamps are relative to the start of decoded audio, not the
    # container PTS (MP3 encoder delay and nonzero stream starts vary).
    chain = f"asetpts=PTS-STARTPTS,volume=volume='{expr(merged)}':eval=frame" if merged else "anull"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf8") as f:
        f.write(f"[0:a:0]{chain}[clean]")
        return Path(f.name)


def render(source, output, spans, settings):
    details, audio, _ = probe_details(source)
    has_cover = any(s.get("disposition", {}).get("attached_pic") for s in details["streams"])
    script = mute_script(spans, settings.fade)
    codec = "libmp3lame" if source.suffix.lower() == ".mp3" else "aac"
    expected_codec = "mp3" if codec == "libmp3lame" else "aac"
    if audio.get("codec_name") != expected_codec:
        raise media.MediaError("Unsupported audiobook codec; refusing lossy format conversion")
    bitrate = int(audio.get("bit_rate") or 96000)
    bitrate = min(320000, max(32000, bitrate))
    cmd = [media.FFMPEG, "-nostdin", "-v", "error", "-y", *media._threads(),
           "-i", str(source), "-filter_complex_script", str(script),
           "-map", "[clean]", "-map", "0:v?", "-map_metadata", "0", "-map_chapters", "0",
           "-c:v", "copy", "-c:a", codec, "-b:a", str(bitrate),
           "-ar", audio["sample_rate"]]
    if has_cover:
        cmd += ["-disposition:v", "attached_pic"]
    if source.suffix.lower() == ".mp3":
        cmd += ["-id3v2_version", "3", "-f", "mp3"]
    else:
        cmd += ["-f", "mp4"]
        if not has_cover:
            cmd += ["-movflags", "+use_metadata_tags"]
    try:
        result = media._run([*cmd, str(output)])
        if result.returncode and "Unrecognized option 'filter_complex_script'" in result.stderr:
            cmd[cmd.index("-filter_complex_script")] = "-/filter_complex"
            result = media._run([*cmd, str(output)])
        if result.returncode:
            raise media.MediaError("Audiobook render failed: " + result.stderr[:250])
    finally:
        script.unlink(missing_ok=True)
    verify(source, output)


def chunk_has_audio(path):
    """An empty transcript of audible audio is not a verified scan."""
    with wave.open(str(path), "rb") as wav:
        while data := wav.readframes(16000):
            samples = array.array("h", data)
            if sys.byteorder != "little":
                samples.byteswap()
            if samples and sum(v*v for v in samples) / len(samples) > 100**2:
                return True
    return False


def word_times(word, left, right):
    """Book-relative times for one transcribed word, or raise if unusable.

    Whisper regularly collapses a word to zero length (start == end). That is
    a real word, so it is widened rather than dropped, which would leave it
    audible, or refused, which would fail a whole book over one word.
    """
    a, b = float(word["start"])+left, float(word["end"])+left
    if not (math.isfinite(a) and math.isfinite(b) and b >= a and left - .1 <= a and b <= right + .1):
        raise ValueError("Invalid audiobook transcription timestamps")
    if a == b:
        a, b = max(left, a-COLLAPSED_WORD_PAD), min(right, b+COLLAPSED_WORD_PAD)
    return a, b


def merge_chunk_words(all_words, words_for_chunk, start, duration):
    # Prefer the report from the central ownership window, but never throw
    # away an unmatched word just because timestamps differ across a chunk
    # boundary. Deduplicate only overlapping words from different chunks.
    previous = [i for i in range(len(all_words)-1, -1, -1)
                if all_words[i]["end"] >= start-OVERLAP-.5] if start else []
    used = set()
    for word in words_for_chunk:
        midpoint = (word["start"]+word["end"])/2
        owner = start <= midpoint < min(duration, start+CHUNK_SECONDS)
        same = next((i for i in previous if i not in used
                     and words.normalize(all_words[i]["word"]) == words.normalize(word["word"])
                     and min(all_words[i]["end"], word["end"]) > max(all_words[i]["start"], word["start"])
                     and abs((all_words[i]["start"]+all_words[i]["end"])/2-midpoint) < .35), None)
        if same is not None:
            used.add(same)
            kept = all_words[same]
            best = word if owner and not kept["_owner"] else kept
            # Mute everything either pass heard: one may have cut the word short.
            all_words[same] = {**best, "start": min(kept["start"], word["start"]),
                               "end": max(kept["end"], word["end"]),
                               "_owner": owner or kept["_owner"]}
        else:
            all_words.append({**word, "_owner":owner})


def _hear(source, wav, settings, cache, left, right):
    """Words between two moments of the book, timed from its beginning."""
    result = media._run([media.FFMPEG, "-nostdin", "-v", "error", "-y",
                         "-ss", str(left), "-i", str(source), "-t", str(right-left),
                         "-map", "0:a:0", "-ac", "1", "-ar", "16000",
                         "-c:a", "pcm_s16le", str(wav)])
    if result.returncode:
        raise media.MediaError("Could not extract audiobook chunk")
    transcript = asr.transcribe(wav, model_name=settings.model, device=settings.device,
                                compute_type=settings.compute_type, trim_silence=settings.trim_silence,
                                free_vram=lambda: judge.release_vram(settings.judge_url),
                                remote_url=settings.asr_url if settings.asr_backend == "remote" else "",
                                remote_model=settings.asr_remote_model, remote_key=settings.asr_api_key,
                                cache_dir=cache, download_root=str(cache / "models"), keep_empty=False)
    heard = []
    for w in transcript.words:
        a, b = word_times(w, left, right)
        if min(right, b) > max(0, a):
            heard.append({**w, "start": max(0, a), "end": min(right, b)})
    return heard


def _hear_beside_speech(source, wav, settings, cache, left, right, duration, speech_until):
    """Listen again to a piece that gave no words, together with some speech.

    Music and room tone have no words, but nor does an engine that failed. If
    the speech is heard this time, the engine works and the piece has none.
    Returns the words in the piece itself, or raises if nothing was heard.
    """
    if speech_until is None:
        window = left, min(duration, right + CHUNK_SECONDS)
    else:
        window = max(0, min(left, speech_until - SPEECH_BEFORE)), right
    heard = _hear(source, wav, settings, cache, *window) if window[1] - window[0] <= 4 * CHUNK_SECONDS else []
    # A stray word made out of the music proves nothing.
    if speech_until is None:
        proven = any(w["start"] >= right for w in heard)
    else:
        proven = any(w["start"] < speech_until and w["end"] > speech_until - SPEECH_BEFORE for w in heard)
    if not proven:
        raise ValueError(f"No words returned for audible audiobook chunk at {left:.0f}s; file unchanged")
    return [w for w in heard if w["end"] > left and w["start"] < right]


def listen(source, work, settings, cache, pipeline, duration):
    all_words = []
    report = pipeline._progress(pipeline.job_id, "listening")
    wav = work / "chunk.wav"
    for start in range(0, max(1, math.ceil(duration)), CHUNK_SECONDS):
        if pipeline.should_cancel():
            from .pipeline import Cancelled
            raise Cancelled()
        left = max(0, start - OVERLAP)
        right = min(duration, start + CHUNK_SECONDS + OVERLAP)
        chunk = _hear(source, wav, settings, cache, left, right)
        if not chunk and chunk_has_audio(wav):
            chunk = _hear_beside_speech(source, wav, settings, cache, left, right, duration,
                                        max((w["end"] for w in all_words), default=None))
        merge_chunk_words(all_words, chunk, start, duration)
        heard = min(duration, start+CHUNK_SECONDS)
        report(heard/duration)
        db.update(pipeline.job_id, message=f"heard {heard/3600:.1f} of {duration/3600:.1f} hours")
    return sorted(({k:v for k,v in w.items() if k != "_owner"} for w in all_words),
                  key=lambda w:(w["start"],w["end"]))


def keep_original(path, revision, source):
    backup = backup_path(path, revision)
    backup.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup.parent.mkdir(mode=0o700, exist_ok=True)
    if backup.exists():
        if digest(backup) != revision:
            raise media.MediaError("Original backup checksum mismatch")
        os.utime(backup, None)  # the book needs it again, so its time starts over
        return backup
    return _copy_aside(source, backup, revision)


def keep_unknown(path, revision):
    """Save a file nobody recognises before the original takes its place.

    Under a name the cleanup skips: it may be the only copy there is.
    """
    target = backup_path(path, revision).with_name(f"unknown-{revision}{path.suffix.lower()}")
    if target.is_symlink():
        raise ValueError("Symlink audiobook backup")
    if target.exists() and digest(target) == revision:
        return target
    return _copy_aside(path, target, revision)


def _copy_aside(source, backup, revision):
    if media.free_space(backup.parent) < source.stat().st_size + 16 * 1024 * 1024:
        raise media.MediaError("Not enough space to preserve the original audiobook")
    with tempfile.NamedTemporaryFile(dir=backup.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        shutil.copy2(source, tmp)
        os.chmod(tmp, 0o600)
        os.utime(tmp, None)  # retention starts when backed up, not when acquired
        if digest(tmp) != revision:
            raise media.MediaError("Original changed while backing up")
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, backup)
        sync_dir(backup.parent)
        sync_dir(backup.parent.parent)
        sync_dir(backup.parent.parent.parent)
    finally:
        tmp.unlink(missing_ok=True)
    return backup


def prune(settings):
    days = settings.audiobook_backup_days
    root = config.CONFIG_DIR / "audiobook-backups"
    if days < 0 or not root.exists():
        return
    cutoff = time.time() - days * 86400
    for manifest in root.glob("*/manifest.json"):
        try:
            if manifest.is_symlink():
                continue
            record = json.loads(manifest.read_text())
            # Do not touch any backup until the replacement is committed.
            if record.get("pending") or record.get("status") not in ("censored", "restored"):
                continue
            path = safe_path(record["path"], settings)
            record = read_manifest(path)
            if store_for(path) != manifest.parent or record.get("signature") != signature(path):
                continue
            for file in manifest.parent.iterdir():
                if (file.is_file() and not file.is_symlink()
                        and file.suffix in FORMATS and len(file.stem) == 64
                        and all(c in "0123456789abcdef" for c in file.stem)
                        and file.stat().st_mtime < cutoff):
                    file.unlink()
        except (ValueError, OSError, KeyError, TypeError):
            continue


def replace_verified(output, path, settings, expected, checksum):
    # Pin the destination directory to prevent a symlink swap from directing
    # the rename elsewhere. This is not an external writer lock: on a shared
    # filesystem an uncooperative writer can still race the last stat/rename.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        check_unchanged(path, settings, expected, checksum)
        if not writable_destination(path):
            raise ValueError("Audiobook became read-only")
        old = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if stat_signature(old) != expected:
            raise ValueError("Audiobook changed before replacement")
        with output.open("rb") as f:
            candidate = os.fstat(f.fileno())
            if (candidate.st_uid, candidate.st_gid) != (old.st_uid, old.st_gid):
                os.fchown(f.fileno(), old.st_uid, old.st_gid)
            os.fchmod(f.fileno(), stat.S_IMODE(old.st_mode))
            os.utime(f.fileno(), ns=(old.st_atime_ns, old.st_mtime_ns))
            os.fsync(f.fileno())
        if not os.path.samestat(os.fstat(fd), path.parent.stat()):
            raise ValueError("Audiobook directory moved before replacement")
        if stat_signature(os.stat(path.name, dir_fd=fd, follow_symlinks=False)) != expected:
            raise ValueError("Audiobook changed before replacement")
        os.replace(output, path.name, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def _allowed_for(job, path, settings):
    """Words left alone in this book. Books were once listed by folder name,
    so a choice saved under that name still counts."""
    names = {job["title"], path.parent.name}
    return [w for name in names for w in settings.allow_words_by_title.get(name, [])]


def _swap(output, path, settings, pipeline, new_record, record, initial, current):
    """Journal, replace, commit. A failure leaves the record matching the file."""
    from . import bookrecovery
    from .pipeline import Cancelled
    with JOURNAL:
        write_manifest(path, new_record)
        # Check once more after persisting the journal, before replacing.
        if pipeline.should_cancel():
            write_manifest(path, record)
            raise Cancelled()
        try:
            replace_verified(output, path, settings, initial, current)
            final_signature = signature(path)
            check_unchanged(path, settings, final_signature, new_record["output"])
            write_manifest(path, {**{k: v for k, v in new_record.items() if k != "previous"},
                                  "pending": False, "status": new_record["target_status"],
                                  "signature": final_signature})
        except Exception:
            outcome = ""
            try:
                outcome = bookrecovery.settle(path, settings)[1]
            except Exception as exc:  # noqa: BLE001 - the first error is the one to report
                print(f"[censarr] audiobook left for recovery: {path.name}: {exc}", flush=True)
            if outcome != "committed":
                raise


def run(job, settings, cache, pipeline):
    from . import bookrecovery
    from .pipeline import Cancelled
    path = safe_path(job["path"], settings)
    if not settings.chaptarr.enabled or not path.is_file():
        raise ValueError("Audiobook is missing or Chaptarr is disabled")
    # Revalidate the configured discovery source before touching a file.
    # Folder mode is explicit, not an automatic fallback after an API error.
    if job["source"] == "audiobook-folder":
        if settings.audiobook_discovery != "folders" or job["source_id"] != folder_id(path):
            raise ValueError("Audiobook folder selection changed; refresh library")
    elif job["source"] == "chaptarr":
        if settings.audiobook_discovery != "chaptarr":
            raise ValueError("Audiobook discovery mode changed; refresh library")
        row = Chaptarr(settings.chaptarr.url, settings.chaptarr.api_key)._get(
            "bookfile/" + str(int(job["source_id"])))
        if not isinstance(row, dict) or row.get("path") != str(path):
            raise ValueError("Chaptarr file record changed; refresh library")
    else:
        raise ValueError("Unknown audiobook discovery source")
    pipeline._stage(job["id"], "probing", "reading audiobook")
    initial = signature(path)
    current = digest(path)
    check_unchanged(path, settings, initial)
    action = job["action"]
    record, outcome = bookrecovery.settle(path, settings, current, initial)
    # Neither the file from before the swap nor the one after. Only the person
    # can say it may go, by asking for the original; it is kept all the same.
    unknown = outcome == "unknown"
    if unknown and action != "restore":
        raise ValueError("Unresolved audiobook replacement; preserve backup and review")
    record = bookrecovery.recognise(path, settings, record, current, initial)
    if record.get("job_id") == job["id"] and record.get("output") == current:
        return {"status": "done", "muted": record.get("muted", 0),
                "message": "Recovered previously committed audiobook replacement"}
    if job["audiobook_signature"] and json.loads(job["audiobook_signature"]) != initial:
        raise ValueError("Audiobook changed since it was queued; refresh and select it again")
    if not record.get("output") and action != "restore":
        # A rename or move may have moved an already-censored file away from
        # its path-keyed manifest. Do not capture it as an "original".
        current_audio = audio_digest(path)
        for manifest in (config.CONFIG_DIR / "audiobook-backups").glob("*/manifest.json"):
            other = json.loads(manifest.read_text())
            if (other.get("path") != str(path) and
                    (other.get("status") == "censored" or other.get("pending")) and
                    other.get("output_audio") == current_audio):
                raise ValueError("This censored recording has a manifest at another path; reconcile the rename before processing")
    if (record.get("status") == "censored" and current != record.get("output")
            and record.get("output_audio") and audio_digest(path) == record["output_audio"]):
        # Never treat a metadata-only retag of our own muted audio as a new
        # original. Fail closed until metadata-aware restoration is implemented.
        raise ValueError("Censored audiobook was retagged; original audio unchanged. Restore/re-censor requires review")
    known = current == record.get("output") and record.get("status") == "censored"
    source = path
    original = current
    if known or unknown:
        original = record["original"]
        if action == "clean":
            return {"status": "skipped", "message": "already censored; use Re-censor to change rules"}
        source = backup_path(path, original)
        if not source.is_file() or digest(source) != original:
            raise ValueError("Original backup unavailable or invalid; cannot re-censor or restore")
    elif action == "restore" and outcome == "rolled back":
        return {"status": "done", "message": "The original was never replaced"}
    elif action == "restore":
        raise ValueError("Current file is not the recorded censored revision")
    db.update(job["id"], audiobook_revision=original)
    if action not in ("clean", "scan", "recensor", "restore"):
        raise ValueError("Unknown audiobook action")
    if action == "recensor" and not known:
        raise ValueError("No verified censored revision to re-censor; select Censor instead")
    if action == "scan":
        # Read-only pilot: scratch audio is under the persistent Censarr cache,
        # not on the audiobook mount. Only the separate scan manifest is written.
        cache.mkdir(parents=True, exist_ok=True)
        work_parent = cache
        required = 64 * 1024 * 1024
    else:
        if not writable_destination(path):
            raise ValueError("Audiobook is read-only; scan it without modifying the library")
        work_parent = path.parent
        required = path.stat().st_size + 128 * 1024 * 1024
    if media.free_space(work_parent) < required:
        raise ValueError("Not enough temporary space for audiobook processing")
    with tempfile.TemporaryDirectory(prefix=".censarr-book-", dir=work_parent) as tmp:
        work = Path(tmp)
        output = work / "candidate.part"  # not discoverable as an audiobook by scanners
        if action == "restore":
            if unknown:
                aside = keep_unknown(path, current)
            shutil.copy2(source, output)
            count = 0
            target = "restored"
        else:
            _, _, duration = probe_details(source)
            db.update(job["id"], duration=duration)
            pipeline._stage(job["id"], "listening", "listening to the whole audiobook; long books can take hours")
            heard = listen(source, work, settings, cache, pipeline, duration)
            if not heard:
                raise ValueError("No words returned; cannot verify audiobook scan")
            pipeline._stage(job["id"], "matching", "checking profanity rules")
            matcher = words.Matcher(categories=tuple(settings.categories),
                                    never=frozenset(words.NEVER) | {w.lower() for w in settings.allow_words}
                                    | {w.lower() for w in _allowed_for(job, path, settings)},
                                    extra=tuple(settings.custom_words),
                                    context_words=frozenset(settings.check_in_context))
            pipeline._stage(job["id"], "judging", "checking ambiguous words")
            matches, kept = pipeline._adjudicate(matcher.find(heard), heard, settings)
            from .pipeline import _apply_overrides
            matches, kept, _ = _apply_overrides(override_key(str(path), original), matches, kept)
            db.save_detections(job["id"], matches, kept)
            count = len(matches)
            if action == "scan" or (not matches and not known):
                check_unchanged(path, settings, initial, current)
                if not known:
                    write_manifest(path, {"status": "scanned", "signature": initial,
                                          "original": current, "muted": count})
                return {"status": "done", "muted": count, "message": f"Scanned: {count} words found; file unchanged"}
            pipeline._stage(job["id"], "muting", "rendering censored audiobook")
            if matches:
                render(source, output, words.to_spans(matches, settings.pad_start, settings.pad_end), settings)
            else:
                shutil.copy2(source, output)
            keep_original(path, original, source)
            target = "censored" if matches else "restored"
        pipeline._stage(job["id"], "verifying", "verifying replacement")
        if pipeline.should_cancel():
            raise Cancelled()
        check_unchanged(path, settings, initial, current)
        output_hash = digest(output)
        if digest(source) != original:
            raise ValueError("Original source changed during processing")
        if target == "restored" and output_hash != original:
            raise ValueError("Restore candidate checksum mismatch")
        # Ensure the original is durable and valid before any mutation.
        if digest(backup_path(path, original)) != original:
            raise ValueError("Original backup checksum mismatch")
        new_record = {"job_id": job["id"], "input": current, "original": original, "output": output_hash, "output_audio": audio_digest(output), "pending": True,
                      "target_status": target, "previous": {k:v for k,v in record.items() if k != "previous"},
                      "muted": count}
        _swap(output, path, settings, pipeline, new_record, record, initial, current)
    prune(settings)
    message = f"Audiobook {target} in place · {count} words muted"
    if unknown:
        message = f"Original restored. The file it replaced was kept as {aside}"
    return {"status": "done", "muted": count, "message": message}
