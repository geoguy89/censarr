"""In-place audiobook rendering, immutable backup and restoration."""
import os
from pathlib import Path

import pytest

from censarr import audiobooks, config, db, media, pipeline


@pytest.fixture
def book(home, tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("books").resolve()
    settings = config.Settings()
    settings.chaptarr.enabled = True
    settings.audiobook_roots = [str(root)]
    settings.audiobook_backup_days = 30
    path = root / "Story.m4b"
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", lambda self, endpoint, **kwargs: {
        "id": 12, "path": str(path)} if endpoint == "bookfile/12" else [
        {"id": 12, "path": str(path)}, {"id": 13, "path": str(root / "ebook.epub")},
        {"id": 14, "path": "/unapproved/title.mp3"}])
    return settings, path


def make_book(path):
    metadata = path.parent / "chapters.txt"
    metadata.write_text(";FFMETADATA1\ntitle=Story\nartist=Author\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1500\ntitle=One\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=1500\nEND=3000\ntitle=Two\n")
    out = media._run([media.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                      "sine=frequency=440:duration=3", "-i", str(metadata),
                      "-map_metadata", "1", "-map_chapters", "1", "-c:a", "aac", str(path)])
    assert out.returncode == 0, out.stderr


def test_discovery_only_approved_audio(book):
    settings, path = book
    path.touch()
    rows = audiobooks.catalog(settings)
    assert len(rows) == 1
    assert rows[0]["id"] == "12"
    assert rows[0]["status"] == "unscanned"
    assert settings.public()["chaptarr"]["api_key"] == ""


@pytest.mark.ffmpeg
def test_in_place_restore_does_not_modify_hardlink(book, home, monkeypatch):
    settings, path = book
    make_book(path)
    original = path.read_bytes()
    seeded = path.with_name("seed.m4b")
    os.link(path, seeded)
    monkeypatch.setattr(audiobooks, "listen", lambda *args: [
        {"word": "fuck", "start": .5, "end": .9, "probability": .99}])
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12")
    pipeline.run_job(jid, settings, home / "cache")
    job = db.get(jid)
    assert job["status"] == "done", job["message"]
    assert job["muted"] == 1
    assert seeded.read_bytes() == original
    assert path.read_bytes() != original
    assert audiobooks.status_for(path) == ("censored", True)
    _, _, duration = audiobooks.probe_details(path)
    assert abs(duration - 3) < .1
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12", action="restore")
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "done", db.get(jid)["message"]
    assert path.read_bytes() == original


@pytest.mark.ffmpeg
def test_scan_never_replaces(book, home, monkeypatch):
    settings, path = book
    make_book(path)
    sha = audiobooks.digest(path)
    monkeypatch.setattr(audiobooks, "listen", lambda *args: [
        {"word": "hello", "start": .5, "end": .9, "probability": .99}])
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12", action="scan")
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "done", db.get(jid)["message"]
    assert audiobooks.digest(path) == sha
    assert audiobooks.status_for(path) == ("scanned", False)


def test_reject_symlink(book):
    settings, path = book
    other = path.with_name("other.m4b")
    other.touch()
    path.symlink_to(other)
    with pytest.raises(ValueError, match="Symlink"):
        audiobooks.safe_path(str(path), settings)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("suffix", [".mp3", ".m4b"])
def test_render_with_embedded_cover_and_silence(book, suffix):
    import array
    import math
    import subprocess
    settings, path = book
    path = path.with_suffix(suffix)
    cover = path.with_name("cover.jpg")
    result = media._run([media.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                         "color=c=blue:s=96x96", "-frames:v", "1", str(cover)])
    assert result.returncode == 0, result.stderr
    result = media._run([media.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                         "sine=frequency=440:duration=3", "-i", str(cover),
                         "-map", "0:a", "-map", "1:v", "-c:v", "copy",
                         "-disposition:v:0", "attached_pic",
                         "-metadata", "title=Story", "-metadata", "artist=Author",
                         "-c:a", "libmp3lame" if suffix == ".mp3" else "aac", str(path)])
    assert result.returncode == 0, result.stderr
    out = path.with_name("candidate.part")
    audiobooks.render(path, out, [(1, 2)], settings)
    pcm = subprocess.check_output([media.FFMPEG, "-v", "error", "-i", str(out),
                                   "-map", "0:a", "-ar", "8000", "-ac", "1",
                                   "-f", "s16le", "-"])
    a = array.array("h", pcm)
    def rms(start, end):
        samples = a[int(start*8000):int(end*8000)]
        return math.sqrt(sum(x*x for x in samples)/len(samples))
    assert rms(.2,.7) > 100
    assert rms(1.2,1.8) < 10


def test_retention_starts_on_backup_not_source_mtime(book):
    import time
    settings, path = book
    path.write_bytes(b"original")
    os.utime(path, (1, 1))
    rev = audiobooks.digest(path)
    backup = audiobooks.keep_original(path, rev, path)
    audiobooks.write_manifest(path, {"status": "censored", "original": rev, "output": rev, "signature": audiobooks.signature(path)})
    audiobooks.prune(settings)
    assert backup.exists()
    os.utime(backup, (1, 1))
    audiobooks.prune(settings)
    assert not backup.exists()


def test_automatic_poll_requires_stability(book):
    settings, path = book
    path.write_bytes(b"book")
    n, seen = audiobooks.auto_queue(settings, {})
    assert n == 0
    n, seen = audiobooks.auto_queue(settings, seen)
    assert n == 1
    n, seen = audiobooks.auto_queue(settings, seen)
    assert n == 0


@pytest.mark.ffmpeg
def test_source_changed_while_listening_is_not_overwritten(book, home, monkeypatch):
    settings, path = book
    make_book(path)
    replacement = b"replacement from Chaptarr"
    def change_source(*args):
        # Simulate an upstream replacement after the source opened.
        path.write_bytes(replacement)
        return [{"word": "hello", "start": .2, "end": .5, "probability": .99}]
    monkeypatch.setattr(audiobooks, "listen", change_source)
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12", action="scan")
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "failed"
    assert path.read_bytes() == replacement


def test_audiobook_api_configuration_and_queue(book, client):
    settings, path = book
    path.write_bytes(b"book")
    saved = client.put("/api/settings", json={
        "chaptarr": {"url": "http://chaptarr:8789", "api_key": "secret", "enabled": True},
        "audiobook_roots": settings.audiobook_roots, "audiobook_backup_days": 30})
    assert saved.status_code == 200
    assert saved.json()["chaptarr"]["api_key"] == "********"
    listing = client.get("/api/audiobooks")
    assert listing.status_code == 200
    assert listing.json()["items"][0]["id"] == "12"
    queued = client.post("/api/audiobooks/jobs", json={"ids": ["12"], "action": "scan"})
    assert queued.status_code == 200
    assert queued.json()["queued"] == 1
    assert client.post("/api/audiobooks/jobs", json={"ids": ["12"], "action": "scan"}).json()["queued"] == 0
    assert db.get(queued.json()["ids"][0])["kind"] == "audiobook"


def test_chaptarr_author_scoped_discovery_when_global_returns_500(monkeypatch):
    calls = []

    def get(self, endpoint, **params):
        calls.append((endpoint, params))
        if endpoint == "bookfile" and not params:
            raise audiobooks.arr.ArrError("500 from bookfile")
        if endpoint == "author":
            return [{"id": 1}, {"id": 2}]
        if endpoint == "bookfile" and "authorId" in params:
            return [{"id": params["authorId"], "path": "/audiobooks/book.m4b"}]
        pytest.fail(f"Unexpected request: {endpoint} {params}")

    monkeypatch.setattr(audiobooks.Chaptarr, "_get", get)
    rows = audiobooks.Chaptarr("http://chaptarr", "key").files()
    assert [row["id"] for row in rows] == [1, 2]
    assert len(calls) == 4


def test_chaptarr_falls_back_to_author_scoped_books(monkeypatch):
    def get(self, endpoint, **params):
        if endpoint == "author":
            return [{"id": 1}]
        if endpoint == "book":
            assert params == {"authorId": 1}
            return [{"id": 2, "title": "Book", "hasFile": True},
                    {"id": 3, "hasFile": False}]
        if endpoint == "bookfile" and params == {"bookId": 2}:
            return [{"id": 4, "path": "/audiobooks/book.m4b"}]
        raise audiobooks.arr.ArrError("500 from bookfile")

    monkeypatch.setattr(audiobooks.Chaptarr, "_get", get)
    assert audiobooks.Chaptarr("http://chaptarr", "key").files() == [
        {"id": 4, "path": "/audiobooks/book.m4b", "_book_title": "Book"}]


def test_explicit_folder_discovery_ignores_ebooks_and_symlinks(book, monkeypatch):
    settings, path = book
    settings.audiobook_discovery = "folders"
    path.write_bytes(b"audio")
    path.with_name("ebook.epub").touch()
    path.with_name("linked.m4b").symlink_to(path)
    staging = path.parent / ".censarr-book-test"
    staging.mkdir()
    (staging / "temporary.m4b").touch()
    def no_api(*args, **kwargs):
        pytest.fail("Folder discovery must not call Chaptarr")
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", no_api)
    items = audiobooks.catalog(settings)
    assert len(items) == 1
    assert items[0]["source"] == "audiobook-folder"
    assert items[0]["id"] == audiobooks.folder_id(path)


@pytest.mark.ffmpeg
def test_explicit_folder_scan_is_read_only(book, home, monkeypatch):
    settings, path = book
    settings.audiobook_discovery = "folders"
    make_book(path)
    original = audiobooks.digest(path)
    monkeypatch.setattr(audiobooks, "listen", lambda *args: [
        {"word": "hello", "start": .5, "end": .9, "probability": .99}])
    jid = db.enqueue("audiobook", "Story", str(path), source="audiobook-folder",
                     source_id=audiobooks.folder_id(path), action="scan")
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "done", db.get(jid)["message"]
    assert audiobooks.digest(path) == original


def test_folder_discovery_rejects_missing_root(book):
    settings, path = book
    settings.audiobook_discovery = "folders"
    settings.audiobook_roots = [str(path.parent / "missing")]
    with pytest.raises(ValueError, match="missing or unsafe"):
        audiobooks.catalog(settings)


def test_folder_mode_api_persists_source_and_queues(book, client, monkeypatch):
    settings, path = book
    path.write_bytes(b"book")
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", lambda *a, **k: pytest.fail("Unexpected API request"))
    response = client.put("/api/settings", json={
        "chaptarr": {"enabled": True}, "audiobook_discovery": "folders",
        "audiobook_roots": settings.audiobook_roots})
    assert response.status_code == 200
    assert response.json()["audiobook_discovery"] == "folders"
    items = client.get("/api/audiobooks").json()["items"]
    assert len(items) == 1
    queued = client.post("/api/audiobooks/jobs", json={"ids": [items[0]["id"]], "action": "scan"})
    assert queued.status_code == 200
    assert db.get(queued.json()["ids"][0])["source"] == "audiobook-folder"


def test_queued_revision_changed_is_rejected(book, home, monkeypatch):
    import json
    settings, path = book
    path.write_bytes(b"first revision")
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12",
                     audiobook_signature=json.dumps(audiobooks.signature(path)))
    path.write_bytes(b"replacement revision")
    monkeypatch.setattr(audiobooks, "listen", lambda *a: pytest.fail("Stale job listened"))
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "failed"
    assert "changed since" in db.get(jid)["message"]
    assert path.read_bytes() == b"replacement revision"


def test_pending_unknown_revision_preserves_journal(book, home):
    settings, path = book
    path.write_bytes(b"unexpected replacement")
    record = {"pending": True, "input": "a"*64, "output": "b"*64, "original": "a"*64}
    audiobooks.write_manifest(path, record)
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12")
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "failed"
    assert audiobooks.read_manifest(path)["pending"] is True
    assert path.read_bytes() == b"unexpected replacement"


def test_prune_retains_backup_if_playable_file_changed(book):
    settings, path = book
    path.write_bytes(b"original")
    revision = audiobooks.digest(path)
    backup = audiobooks.keep_original(path, revision, path)
    audiobooks.write_manifest(path, {"status": "censored", "original": revision, "output": revision,
                                    "signature": audiobooks.signature(path)})
    os.utime(backup, (1, 1))
    path.write_bytes(b"new import")
    audiobooks.prune(settings)
    assert backup.exists()


def test_video_queue_cannot_bypass_book_path_guard(book, client):
    settings, path = book
    path.write_bytes(b"book")
    response = client.put("/api/settings", json={"audiobook_roots": settings.audiobook_roots})
    assert response.status_code == 200
    response = client.post("/api/jobs", json={"items": [{"kind": "movie", "path": str(path)}]})
    assert response.status_code == 400


def test_bulk_mutation_requires_explicit_confirmation(book, client):
    settings, path = book
    path.write_bytes(b"book")
    client.put("/api/settings", json={"chaptarr": {"enabled": True},
                                      "audiobook_roots": settings.audiobook_roots})
    for payload in ({"all": True, "action": "clean"}, {"all": "false", "action": "clean"}):
        assert client.post("/api/audiobooks/jobs", json=payload).status_code == 400


def test_root_alias_cannot_approve_entire_filesystem(book):
    settings, path = book
    settings.audiobook_roots = ["//"]
    with pytest.raises(ValueError):
        audiobooks.safe_path(str(path), settings)


@pytest.mark.ffmpeg
def test_recovered_committed_job_is_idempotent(book, home, monkeypatch):
    settings, path = book
    make_book(path)
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12")
    monkeypatch.setattr(audiobooks, "listen", lambda *a: [
        {"word": "fuck", "start": .5, "end": .9, "probability": .99}])
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "done", db.get(jid)["message"]
    checksum = audiobooks.digest(path)
    monkeypatch.setattr(audiobooks, "listen", lambda *a: pytest.fail("Recovered job listened"))
    pipeline.run_job(jid, settings, home / "cache")
    assert db.get(jid)["status"] == "done", db.get(jid)["message"]
    assert audiobooks.digest(path) == checksum


def test_chaptarr_auth_failure_does_not_fan_out(monkeypatch):
    calls = []
    def get(self, endpoint, **params):
        calls.append(endpoint)
        raise audiobooks.arr.ArrError("401", discovery_fallback=False)
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", get)
    with pytest.raises(audiobooks.arr.ArrError):
        audiobooks.Chaptarr("http://example.test", "invalid").files()
    assert calls == ["bookfile"]


def test_bulk_selection_does_not_include_new_imports(book, client):
    settings, path = book
    settings.audiobook_discovery = "folders"
    path.write_bytes(b"book")
    client.put("/api/settings", json={"chaptarr": {"enabled": True},
        "audiobook_discovery": "folders", "audiobook_roots": settings.audiobook_roots})
    item = client.get("/api/audiobooks").json()["items"][0]
    path.with_name("new.m4b").write_bytes(b"new book")
    result = client.post("/api/audiobooks/jobs", json={"all": True, "action": "scan",
        "selection": {item["id"]: item["selection_token"]}})
    assert result.status_code == 200
    assert result.json()["queued"] == 1
    assert db.get(result.json()["ids"][0])["path"] == str(path)


def test_snapshot_rejects_changed_file_before_any_jobs_are_queued(book, client):
    settings, path = book
    path.write_bytes(b"book")
    client.put("/api/settings", json={"chaptarr": {"enabled": True},
        "audiobook_roots": settings.audiobook_roots})
    item = client.get("/api/audiobooks").json()["items"][0]
    path.write_bytes(b"new revision")
    result = client.post("/api/audiobooks/jobs", json={"action": "clean",
        "ids": [item["id"]], "selection": {item["id"]: item["selection_token"]}})
    assert result.status_code == 409
    assert not db.recent()


def test_corrupt_manifest_does_not_hide_other_books(book):
    settings, path = book
    settings.audiobook_discovery = "folders"
    path.write_bytes(b"book")
    other = path.with_name("other.mp3")
    other.write_bytes(b"other")
    folder = audiobooks.store_for(path)
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text("{invalid")
    items = {i["name"]: i for i in audiobooks.catalog(settings)}
    assert items[path.name]["status"] == "review required"
    assert items[path.name]["actions"] == []
    assert items[other.name]["actions"] == ["scan", "clean"]


def test_expired_backup_disables_recensor_and_restore(book):
    settings, path = book
    path.write_bytes(b"book")
    audiobooks.write_manifest(path, {"status":"censored", "signature":audiobooks.signature(path),
                                    "original": "a"*64, "output": "b"*64})
    item = audiobooks.catalog(settings)[0]
    assert not item["can_restore"]
    assert item["actions"] == []


def test_folder_check_is_read_only_and_reports_missing_mount(book, client):
    settings, path = book
    result = client.post("/api/audiobooks/check", json={"discovery":"folders",
        "roots":[str(path.parent), str(path.parent/"missing")]})
    assert result.status_code == 200
    data = result.json()
    assert not data["ok"]
    assert data["roots"][0]["readable"] and data["roots"][0]["writable"]
    assert not data["roots"][1]["readable"]
    assert not (path.parent/"missing").exists()


def test_retry_ignores_old_failed_job_with_active_job_for_same_path(book):
    _, path = book
    first = db.enqueue("audiobook", "Book", str(path))
    db.update(first, status="failed")
    second = db.enqueue("audiobook", "Book", str(path))
    assert db.retry_failed([first]) == 0
    assert db.get(first)["status"] == "failed"
    assert db.get(second)["status"] == "queued"


@pytest.mark.ffmpeg
def test_read_only_file_can_scan_but_cannot_be_modified(book, home, monkeypatch):
    settings, path = book
    make_book(path)
    original = audiobooks.digest(path)
    path.chmod(0o444)
    monkeypatch.setattr(audiobooks, "listen", lambda *args: [
        {"word":"fuck", "start":.5, "end":.9, "probability":.99}])
    item = audiobooks.catalog(settings)[0]
    assert item["actions"] == ["scan"]
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12", action="scan")
    pipeline.run_job(jid, settings, home/"cache")
    assert db.get(jid)["status"] == "done", db.get(jid)["message"]
    assert audiobooks.digest(path) == original
    jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12", action="clean")
    pipeline.run_job(jid, settings, home/"cache")
    assert db.get(jid)["status"] == "failed"
    assert "read-only" in db.get(jid)["message"]
    assert audiobooks.digest(path) == original


@pytest.mark.ffmpeg
def test_many_mute_spans_render_with_bounded_expression(book):
    settings, path = book
    make_book(path)
    output = path.with_name("candidate.part")
    # Thousands of intervals exercise FFmpeg parser depth even on a short
    # synthetic fixture. The first span is inside its actual duration.
    spans = [(1, 2)] + [(10 + 2*i, 10.5 + 2*i) for i in range(2500)]
    audiobooks.render(path, output, spans, settings)
    assert output.is_file()


def test_audiobook_grouping_root_level_files_are_not_one_book(book):
    settings, path = book
    settings.audiobook_discovery = "folders"
    path.write_bytes(b"book")
    path.with_name("Other.m4b").write_bytes(b"another")
    items = audiobooks.catalog(settings)
    assert len({i["group"] for i in items}) == 2


def test_overlap_merger_preserves_boundary_word_even_if_owners_disagree():
    # Both ASR passes placed the word just outside their central window.
    words = []
    audiobooks.merge_chunk_words(words,[{"word":"fuck","start":299.9,"end":300.3}],0,600)
    audiobooks.merge_chunk_words(words,[{"word":"fuck","start":299.7,"end":300.1}],300,600)
    assert len(words) == 1
    assert words[0]["word"] == "fuck"


def test_overlap_merger_preserves_two_actual_repetitions():
    words = []
    audiobooks.merge_chunk_words(words,[{"word":"hello","start":299.4,"end":299.65},
                                       {"word":"hello","start":299.8,"end":300.05}],0,600)
    audiobooks.merge_chunk_words(words,[{"word":"hello","start":299.42,"end":299.67},
                                       {"word":"hello","start":299.82,"end":300.1}],300,600)
    assert len(words) == 2


def test_audible_chunk_with_empty_transcript_is_not_silence(tmp_path):
    import wave
    import array
    wav = tmp_path / "chunk.wav"
    with wave.open(str(wav), "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        output.writeframes(array.array("h",[5000]*16000).tobytes())
    assert audiobooks.chunk_has_audio(wav)
    with wave.open(str(wav), "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        output.writeframes(array.array("h",[0]*16000).tobytes())
    assert not audiobooks.chunk_has_audio(wav)


def test_plausible_but_incomplete_manifest_blocks_write(book, home):
    settings, path = book
    path.write_bytes(b"possibly censored")
    audiobooks.write_manifest(path, {"status":"censored", "original":"a"*64,
                                    "signature":audiobooks.signature(path)})
    item = audiobooks.catalog(settings)[0]
    assert item["status"] == "review required"
    assert item["actions"] == []
    jid = db.enqueue("audiobook","Story",str(path),source="chaptarr",source_id="12")
    pipeline.run_job(jid,settings,home/"cache")
    assert db.get(jid)["status"] == "failed"
    assert path.read_bytes() == b"possibly censored"


def test_collapsed_whisper_word_is_widened_not_refused():
    # faster-whisper gives some real words start == end; one of them must not
    # fail a whole book, and it must stay long enough to be muted.
    a, b = audiobooks.word_times({"start": 32.98, "end": 32.98}, 297, 603)
    assert a < 329.98 < b
    assert audiobooks.word_times({"start": 0, "end": 0}, 0, 10)[0] == 0
    assert audiobooks.word_times({"start": 1, "end": 1.4}, 0, 10) == (1, 1.4)


@pytest.mark.parametrize("start,end", [(5, 4), (1, 11), (-1, 2), (float("nan"), 2)])
def test_impossible_whisper_times_are_still_refused(start, end):
    with pytest.raises(ValueError, match="timestamps"):
        audiobooks.word_times({"start": start, "end": end}, 0, 10)


@pytest.mark.ffmpeg
def test_listen_keeps_a_collapsed_word(book, home, monkeypatch, tmp_path):
    from types import SimpleNamespace
    settings, path = book
    make_book(path)
    monkeypatch.setattr(audiobooks.asr, "transcribe", lambda *a, **k: SimpleNamespace(
        words=[{"word": "hello", "start": .2, "end": .6}, {"word": "fuck", "start": 1.0, "end": 1.0}]))
    fake = SimpleNamespace(job_id=1, _progress=lambda *a: lambda f: None, should_cancel=lambda: False)
    heard = audiobooks.listen(path, tmp_path, settings, home / "cache", fake, 3.0)
    assert [w["word"] for w in heard] == ["hello", "fuck"]
    assert heard[1]["end"] > heard[1]["start"]


def test_overlap_merger_mutes_everything_either_pass_heard():
    words = []
    audiobooks.merge_chunk_words(words, [{"word": "motherfucker", "start": 299.8, "end": 300.6}], 0, 600)
    audiobooks.merge_chunk_words(words, [{"word": "motherfucker", "start": 300.0, "end": 300.3}], 300, 600)
    assert len(words) == 1
    assert (words[0]["start"], words[0]["end"]) == (299.8, 300.6)


@pytest.fixture
def live(book, monkeypatch):
    """Two managed files, and a record of what Chaptarr is asked."""
    settings, path = book
    settings.chaptarr.url, settings.chaptarr.api_key = "http://chaptarr", "key"
    other = path.with_name("Other.m4b")
    path.touch()
    other.touch()
    rows = {12: {"id": 12, "path": str(path)}, 13: {"id": 13, "path": str(other)}}
    asked = []

    def get(self, endpoint, **params):
        asked.append(params)
        if endpoint == "author":
            return [{"id": 1}]
        if "bookFileIds" in params:
            if any(i not in rows for i in params["bookFileIds"]):
                raise audiobooks.arr.ArrError("500")
            return [rows[i] for i in params["bookFileIds"]]
        if "authorId" in params:
            return list(rows.values())
        raise audiobooks.arr.ArrError("500")
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", get)
    config.save(settings)
    return settings, rows, asked


def lists(asked):
    return sum("authorId" in params for params in asked)


def test_chaptarr_list_is_remembered_but_the_disk_is_not(live):
    settings, rows, asked = live
    first = audiobooks.catalog(settings)
    Path(rows[12]["path"]).write_bytes(b"changed")
    second = audiobooks.catalog(settings)
    assert lists(asked) == 1
    assert {i["id"]: i["size"] for i in second}["12"] == 7
    assert first[0]["id"] == second[0]["id"]
    audiobooks.catalog(settings, refresh=True)
    assert lists(asked) == 2
    settings.chaptarr.url = "http://another"
    audiobooks.catalog(settings)
    assert lists(asked) == 3


def test_remembered_list_expires_and_failures_are_not_remembered(live, monkeypatch):
    settings, rows, asked = live
    audiobooks.catalog(settings)
    monkeypatch.setattr(audiobooks, "ROWS_TTL", 0)
    audiobooks.catalog(settings)
    assert lists(asked) == 2
    rows.clear()
    monkeypatch.setattr(audiobooks, "ROWS_TTL", 300)
    assert audiobooks.catalog(settings, refresh=True) == []
    audiobooks.catalog(settings)
    assert lists(asked) == 4


def test_queueing_rechecks_only_the_picked_file(live, client):
    settings, rows, asked = live
    item = next(i for i in client.get("/api/audiobooks").json()["items"] if i["id"] == "12")
    asked.clear()
    r = client.post("/api/audiobooks/jobs", json={
        "action": "scan", "ids": ["12"], "selection": {"12": item["selection_token"]}})
    assert r.json()["queued"] == 1
    assert asked == [{"bookFileIds": [12]}]


def test_queueing_refuses_a_file_chaptarr_has_moved_or_deleted(live, client):
    settings, rows, asked = live
    items = {i["id"]: i["selection_token"] for i in client.get("/api/audiobooks").json()["items"]}
    rows[12] = {"id": 12, "path": rows[13]["path"]}
    r = client.post("/api/audiobooks/jobs", json={
        "action": "clean", "ids": ["12"], "selection": {"12": items["12"]}})
    assert r.status_code == 409
    client.get("/api/audiobooks")
    assert lists(asked) == 2, "the outdated list must be dropped"
    del rows[13]
    r = client.post("/api/audiobooks/jobs", json={
        "action": "clean", "ids": ["13"], "selection": {"13": items["13"]}})
    assert r.status_code == 409
    assert db.recent() == []


def test_large_selections_are_confirmed_in_batches(live, monkeypatch):
    settings, rows, asked = live
    monkeypatch.setattr(audiobooks, "CONFIRM_BATCH", 1)
    assert len(audiobooks.catalog(settings, only={"12", "13", "nonsense"})) == 2
    assert asked == [{"bookFileIds": [12]}, {"bookFileIds": [13]}]


def test_refresh_button_asks_chaptarr_again(live, client):
    settings, rows, asked = live
    client.get("/api/audiobooks")
    client.get("/api/audiobooks?refresh=true")
    assert lists(asked) == 2


def test_listing_looks_at_each_file_and_folder_only_once(book, monkeypatch):
    # Unraid's file system takes about half a millisecond per call, so a
    # listing that made 40 of them per file took 100 seconds for 5,000 files.
    settings, path = book
    settings.audiobook_discovery = "folders"
    for n in range(50):
        (path.parent / f"Part {n}.mp3").touch()
    audiobooks.catalog(settings)
    calls = []
    for name in ("stat", "lstat", "access", "statvfs"):
        real = getattr(os, name)
        monkeypatch.setattr(os, name, lambda *a, _real=real, **k: (calls.append(a), _real(*a, **k))[1])
    assert len(audiobooks.catalog(settings)) == 50
    assert len(calls) < 50 * 4


def test_listing_agrees_with_the_checks_a_job_makes(book):
    settings, path = book
    root = path.parent
    real = root / "Real"
    real.mkdir()
    (real / "a.mp3").touch()
    (real / "folder.mp3").mkdir()
    (root / "Linked").symlink_to(real)
    (real / "link.mp3").symlink_to(real / "a.mp3")
    listing = audiobooks._Listing(settings)
    for value in ("Real/a.mp3", "Real/gone.mp3", "Real/folder.mp3", "Real/link.mp3", "Linked/a.mp3",
                  ".hidden/a.mp3", "Real/../Real/a.mp3", "../outside.mp3", "Real/a.epub"):
        def allowed(check):
            try:
                check(f"{root}/{value}")
                return True
            except ValueError:
                return False
        assert allowed(listing.find) == allowed(lambda v: audiobooks.safe_path(v, settings)), value
