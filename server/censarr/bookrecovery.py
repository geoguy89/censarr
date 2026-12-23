"""Putting the records of censored audiobooks right again.

A replacement cut short leaves a journal behind, and a permissions repair, a
move between disks or a restored date makes a file look changed when it is
not. Both are settled here by reading what the file holds, never by guessing:
contents nobody recognises are left alone.
"""
from __future__ import annotations

import json

from . import audiobooks, config

# Files already read and found to be something else, by path: the file as it
# was then and the contents looked for. Reading a book in full takes seconds,
# so it is not done again until either changes.
_DIFFERENT: dict[str, tuple] = {}


def settle(path, settings, current=None, found=None):
    """(record, outcome) for a journal: "committed", "rolled back", "unknown",
    or "" when nothing was pending."""
    record = audiobooks.read_manifest(path)
    if not record.get("pending"):
        return record, ""
    found = found or audiobooks.signature(path)
    if current is None:
        if _DIFFERENT.get(str(path)) == (found, record["input"], record["output"]):
            return record, "unknown"
        current = audiobooks.digest(path)       # before the lock: it can take a while
    with audiobooks.JOURNAL:
        audiobooks.check_unchanged(path, settings, found)
        record = audiobooks.read_manifest(path)
        if not record.get("pending"):
            return record, ""                   # a job got there first
        if current == record["output"]:
            settled = {**{k: v for k, v in record.items() if k != "previous"}, "pending": False,
                       "status": record.get("target_status", "censored"), "signature": found}
            outcome = "committed"
        elif current == record["input"]:
            settled, outcome = record.get("previous") or {}, "rolled back"
        else:
            _DIFFERENT[str(path)] = (found, record["input"], record["output"])
            return record, "unknown"
        audiobooks.write_manifest(path, settled)
        return settled, outcome


def recognise(path, settings, record, current=None, found=None):
    """The record, brought up to date if the file still holds what it says."""
    found = found or audiobooks.signature(path)
    known = record.get("signature")
    if not known or record.get("pending") or known == found:
        return record
    expected = record.get("output") or record["original"]
    if current is None:
        # Another size is another file; there is no need to read it.
        if known[0] != found[0] or _DIFFERENT.get(str(path)) == (found, expected):
            return record
        current = audiobooks.digest(path)
    if current != expected:
        _DIFFERENT[str(path)] = (found, expected)
        return record
    audiobooks.check_unchanged(path, settings, found)
    with audiobooks.JOURNAL:
        latest = audiobooks.read_manifest(path)
        if latest != record:
            return latest       # a job got there first
        updated = {**record, "signature": found}
        audiobooks.write_manifest(path, updated)
        return updated


def check(items, settings, progress=None) -> int:
    """Settle every listed book that looks changed or was cut short."""
    doubtful = [i for i in items if i["status"] in ("changed", "recovery required")]
    fixed = 0
    for done, item in enumerate(doubtful, 1):
        try:
            path = audiobooks.safe_path(item["path"], settings)
            if item["status"] == "changed":
                before = audiobooks.read_manifest(path)
                fixed += recognise(path, settings, before) != before
            else:
                fixed += settle(path, settings)[1] in ("committed", "rolled back")
        except (audiobooks.media.MediaError, ValueError, OSError) as exc:
            print(f"[censarr] audiobook not settled: {item['name']}: {exc}", flush=True)
        if progress:
            progress("checking", done, len(doubtful))
    return fixed


def recover_all(settings) -> int:
    """Settle every replacement that was cut short, before any job runs.

    Needs neither the job, which may have been cleared, nor Chaptarr.
    """
    fixed = 0
    for manifest in (config.CONFIG_DIR / "audiobook-backups").glob("*/manifest.json"):
        try:
            record = json.loads(manifest.read_text())
            if not isinstance(record, dict) or not record.get("pending"):
                continue
            path = audiobooks.safe_path(record["path"], settings)
            if path.is_file() and audiobooks.store_for(path) == manifest.parent:
                fixed += settle(path, settings)[1] in ("committed", "rolled back")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            print(f"[censarr] audiobook record not recovered: {manifest.parent.name}: {exc}", flush=True)
    return fixed
