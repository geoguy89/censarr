"""Originals stay restorable, and a scan covers the whole recording."""
import errno
import json
import os
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from censarr import asr, audiobooks, bookrecovery, bookshelf, config, db, media, pipeline
from test_audiobooks import book, make_book  # noqa: F401 - `book` is a fixture

SWEAR = [{"word": "fuck", "start": .5, "end": .9, "probability": .99}]
DAY = 86400


@pytest.fixture
def shelf(book, home, monkeypatch):
    """A real small book, and a way to run jobs on it."""
    settings, path = book
    make_book(path)
    monkeypatch.setattr(audiobooks, "listen", lambda *a: list(SWEAR))

    def run(action="clean"):
        jid = db.enqueue("audiobook", "Story", str(path), source="chaptarr", source_id="12", action=action)
        pipeline.run_job(jid, settings, home / "cache")
        return db.get(jid)
    return SimpleNamespace(settings=settings, path=path, run=run, original=path.read_bytes())


def item(shelf):
    return audiobooks.catalog(shelf.settings)[0]


def backup(shelf):
    return next(audiobooks.store_for(shelf.path).glob("*.m4b"))


# -- how long an original is kept ----------------------------------------------

@pytest.mark.ffmpeg
@pytest.mark.parametrize("again", [("restore", "clean"), ("recensor",)])
def test_original_is_kept_from_the_latest_censor(shelf, again):
    assert shelf.run()["status"] == "done"
    kept = backup(shelf)
    for action in again[:-1]:
        assert shelf.run(action)["status"] == "done"
    old = time.time() - 31 * DAY
    os.utime(kept, (old, old))      # the first censor was 31 days ago
    assert shelf.run(again[-1])["status"] == "done"
    assert backup(shelf).exists()
    assert item(shelf)["can_restore"]
    assert shelf.run("restore")["status"] == "done"
    assert shelf.path.read_bytes() == shelf.original


# -- a file whose details changed but whose contents did not -------------------

def touch(path):
    os.utime(path, (1, 1))


def rewrite(path):
    copy = path.with_name("copy.part")
    copy.write_bytes(path.read_bytes())
    os.replace(copy, path)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("change", [lambda p: p.chmod(0o640), touch, rewrite])
def test_restore_survives_a_harmless_file_change(shelf, change):
    shelf.run()
    change(shelf.path)
    assert item(shelf)["status"] == "changed"
    assert bookrecovery.check(audiobooks.catalog(shelf.settings), shelf.settings) == 1
    assert item(shelf)["status"] == "censored"
    assert "restore" in item(shelf)["actions"]
    assert shelf.run("restore")["status"] == "done"
    assert shelf.path.read_bytes() == shelf.original


@pytest.mark.ffmpeg
def test_a_job_also_recognises_a_file_that_was_only_touched(shelf):
    shelf.run()
    touch(shelf.path)
    assert shelf.run()["status"] == "skipped"
    assert item(shelf)["can_restore"]


@pytest.mark.ffmpeg
def test_different_contents_are_never_taken_for_the_censored_file(shelf):
    shelf.run()
    data = bytearray(shelf.path.read_bytes())
    data[-1] ^= 1       # the same size
    shelf.path.write_bytes(data)
    assert bookrecovery.check(audiobooks.catalog(shelf.settings), shelf.settings) == 0
    assert item(shelf)["status"] == "changed"
    assert not item(shelf)["can_restore"]


@pytest.mark.ffmpeg
def test_changed_contents_are_read_once_not_on_every_listing(shelf, monkeypatch):
    shelf.run()
    data = bytearray(shelf.path.read_bytes())
    data[-1] ^= 1
    shelf.path.write_bytes(data)
    bookrecovery.check(audiobooks.catalog(shelf.settings), shelf.settings)
    monkeypatch.setattr(audiobooks, "digest", lambda p: pytest.fail("read again"))
    bookrecovery.check(audiobooks.catalog(shelf.settings), shelf.settings)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("last", ["clean", "restore"])
def test_automatic_leaves_a_touched_file_alone(shelf, last):
    shelf.run()
    if last == "restore":
        shelf.run("restore")
    touch(shelf.path)
    seen, queued = {}, 0
    for _ in range(4):
        n, seen = audiobooks.auto_queue(shelf.settings, seen)
        queued += n
    assert queued == 0


@pytest.mark.ffmpeg
@pytest.mark.parametrize("trouble", ["unreadable", "slow"])
def test_one_changed_book_does_not_hold_up_the_others(shelf, monkeypatch, trouble):
    shelf.settings.audiobook_discovery = "folders"
    jid = db.enqueue("audiobook", "Story", str(shelf.path), source="audiobook-folder",
                     source_id=audiobooks.folder_id(shelf.path))
    pipeline.run_job(jid, shelf.settings, config.CONFIG_DIR / "cache")
    assert db.get(jid)["status"] == "done"
    touch(shelf.path)
    other = shelf.path.with_name("Zebra.m4b")
    other.write_bytes(b"new book")
    if trouble == "unreadable":
        monkeypatch.setattr(audiobooks, "digest", lambda p: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    else:
        monkeypatch.setattr(audiobooks, "AUTO_READ_SECONDS", -1)
        monkeypatch.setattr(audiobooks, "digest", lambda p: pytest.fail("no time left"))
    seen = {}
    for _ in range(3):
        _, seen = audiobooks.auto_queue(shelf.settings, seen)
    assert [j["path"] for j in db.recent(-1, status="queued")] == [str(other)]


@pytest.mark.ffmpeg
def test_opening_the_page_brings_restore_back(shelf, client):
    shelf.settings.chaptarr.url = "http://chaptarr"
    config.save(shelf.settings)
    shelf.run()
    shelf.path.chmod(0o640)
    client.get("/api/audiobooks")
    bookshelf._RUN["thread"] and bookshelf._RUN["thread"].join(30)
    got = client.get("/api/audiobooks?saved=true").json()["items"][0]
    assert got["status"] == "censored"
    assert "restore" in got["actions"]


# -- a replacement that stops partway ------------------------------------------

@pytest.mark.ffmpeg
def test_a_refused_replacement_leaves_the_book_as_it_was(shelf, monkeypatch):
    def refuse(*a):
        raise PermissionError(errno.EPERM, "Operation not permitted")
    monkeypatch.setattr(audiobooks, "replace_verified", refuse)
    assert shelf.run()["status"] == "failed"
    assert shelf.path.read_bytes() == shelf.original
    assert item(shelf)["actions"] == ["scan", "clean"]


@pytest.mark.ffmpeg
def test_a_refused_recensor_still_offers_restore(shelf, monkeypatch):
    shelf.run()
    monkeypatch.setattr(audiobooks, "listen", lambda *a: [{**SWEAR[0], "end": 1.8}])
    monkeypatch.setattr(audiobooks, "replace_verified",
                        lambda *a: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    assert shelf.run("recensor")["status"] == "failed"
    assert item(shelf)["status"] == "censored"
    assert "restore" in item(shelf)["actions"]


class Killed(BaseException):
    """The container stopping: nothing after it runs."""


def killed_at(shelf, monkeypatch, step):
    """Leave the disk as a power cut just before or after the swap would."""
    real = audiobooks.replace_verified

    def stop(*a):
        if step == "after":
            real(*a)
        raise Killed()
    monkeypatch.setattr(audiobooks, "replace_verified", stop)
    with pytest.raises(Killed):
        shelf.run()
    monkeypatch.setattr(audiobooks, "replace_verified", real)
    assert audiobooks.read_manifest(shelf.path)["pending"] is True
    db.connect().execute("DELETE FROM job")     # and nothing left to retry it


@pytest.mark.ffmpeg
@pytest.mark.parametrize("step,status", [("before", "unscanned"), ("after", "censored")])
def test_a_power_cut_is_repaired_without_the_job_or_chaptarr(shelf, monkeypatch, step, status):
    killed_at(shelf, monkeypatch, step)
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", lambda *a, **k: pytest.fail("asked Chaptarr"))
    assert bookrecovery.recover_all(shelf.settings) == 1
    assert audiobooks.status_for(shelf.path) == (status, status == "censored")
    assert (shelf.path.read_bytes() == shelf.original) == (step == "before")


@pytest.mark.ffmpeg
@pytest.mark.parametrize("step", ["before", "after"])
def test_opening_the_list_also_repairs_it(shelf, monkeypatch, step):
    killed_at(shelf, monkeypatch, step)
    assert item(shelf)["status"] == "recovery required"
    assert bookrecovery.check(audiobooks.catalog(shelf.settings), shelf.settings) == 1
    assert item(shelf)["actions"]


@pytest.mark.ffmpeg
@pytest.mark.parametrize("days", [30, 0])
def test_an_unknown_file_can_be_replaced_by_the_original_without_losing_it(shelf, monkeypatch, days):
    killed_at(shelf, monkeypatch, "after")
    unknown = b"a file from somewhere else"
    shelf.path.write_bytes(unknown)
    assert bookrecovery.recover_all(shelf.settings) == 0
    assert shelf.path.read_bytes() == unknown
    assert item(shelf)["status"] == "recovery required"
    assert item(shelf)["actions"] == ["restore"]
    shelf.settings.audiobook_backup_days = days
    job = shelf.run("restore")
    assert job["status"] == "done", job["message"]
    assert shelf.path.read_bytes() == shelf.original
    kept = next(audiobooks.store_for(shelf.path).glob("unknown-*.m4b"))
    assert str(kept) in job["message"]
    os.utime(kept, (1, 1))
    audiobooks.prune(shelf.settings)
    assert kept.read_bytes() == unknown, "it may be the only copy there is"


@pytest.mark.ffmpeg
def test_an_unknown_file_is_read_once_not_on_every_listing(shelf, monkeypatch):
    killed_at(shelf, monkeypatch, "after")
    shelf.path.write_bytes(b"a file from somewhere else")
    bookrecovery.recover_all(shelf.settings)
    monkeypatch.setattr(audiobooks, "digest", lambda p: pytest.fail("read again"))
    assert bookrecovery.settle(shelf.path, shelf.settings)[1] == "unknown"


@pytest.mark.ffmpeg
def test_restore_after_a_cut_before_the_swap_has_nothing_to_do(shelf, monkeypatch):
    killed_at(shelf, monkeypatch, "before")
    job = shelf.run("restore")
    assert job["status"] == "done", job["message"]
    assert shelf.path.read_bytes() == shelf.original


@pytest.mark.ffmpeg
def test_a_damaged_record_elsewhere_does_not_stop_recovery(shelf, monkeypatch):
    killed_at(shelf, monkeypatch, "after")
    bad = audiobooks.store_for(shelf.path.with_name("bad.m4b"))
    bad.mkdir()
    (bad / "manifest.json").write_text("")
    assert bookrecovery.recover_all(shelf.settings) == 1


# -- a file another program changes, a full disk, a damaged result --------------

@pytest.mark.ffmpeg
def test_a_file_replaced_just_before_the_swap_is_left_alone(shelf, monkeypatch):
    real = audiobooks.replace_verified

    def beaten(*a):
        shelf.path.write_bytes(b"newer import")
        return real(*a)
    monkeypatch.setattr(audiobooks, "replace_verified", beaten)
    assert shelf.run()["status"] == "failed"
    assert shelf.path.read_bytes() == b"newer import"


@pytest.mark.ffmpeg
def test_no_room_for_the_original_means_no_replacement(shelf, monkeypatch):
    backups = config.CONFIG_DIR / "audiobook-backups"
    real = media.free_space
    monkeypatch.setattr(media, "free_space",
                        lambda p: 0 if Path(p).resolve().is_relative_to(backups.resolve()) else real(p))
    job = shelf.run()
    assert job["status"] == "failed"
    assert "space" in job["message"]
    assert shelf.path.read_bytes() == shelf.original
    assert not list(shelf.path.parent.glob(".censarr-book-*"))


@pytest.mark.ffmpeg
def test_a_full_disk_after_the_swap_does_not_strand_the_book(shelf, monkeypatch):
    real, full = audiobooks.write_manifest, []

    def write(path, record):
        if not record.get("pending") and record.get("output") and not full:
            full.append(1)
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, record)
    monkeypatch.setattr(audiobooks, "write_manifest", write)
    job = shelf.run()
    assert full and job["status"] == "done", job["message"]
    assert "restore" in item(shelf)["actions"]


@pytest.mark.ffmpeg
@pytest.mark.parametrize("damage", [["-map_chapters", "-1"], ["-t", "2"], ["-metadata", "title=Other"]])
def test_a_damaged_result_is_never_published(shelf, monkeypatch, damage):
    real = media._run

    def run(cmd, *a, **k):
        if cmd[-1].endswith("candidate.part") and "-c:a" in cmd:
            cmd = [*cmd[:-1], *damage, cmd[-1]]
        return real(cmd, *a, **k)
    monkeypatch.setattr(media, "_run", run)
    assert shelf.run()["status"] == "failed"
    assert shelf.path.read_bytes() == shelf.original


@pytest.mark.ffmpeg
def test_no_room_to_work_stops_before_listening(shelf, monkeypatch):
    monkeypatch.setattr(media, "free_space", lambda p: 0)
    monkeypatch.setattr(audiobooks, "listen", lambda *a: pytest.fail("listened"))
    job = shelf.run()
    assert job["status"] == "failed" and "space" in job["message"]


@pytest.mark.ffmpeg
def test_a_bad_copy_of_the_original_stops_the_job(shelf, monkeypatch):
    real = audiobooks.shutil.copy2

    def copy(source, target):
        real(source, target)
        if "audiobook-backups" in str(target):
            Path(target).write_bytes(b"short")
    monkeypatch.setattr(audiobooks.shutil, "copy2", copy)
    assert shelf.run()["status"] == "failed"
    assert shelf.path.read_bytes() == shelf.original
    assert not list(audiobooks.store_for(shelf.path).glob("*.m4b"))


@pytest.mark.ffmpeg
@pytest.mark.parametrize("stage", ["verifying", "journal"])
def test_cancelling_late_leaves_the_book_as_it_was(shelf, home, monkeypatch, stage):
    stop = []
    if stage == "verifying":
        real = audiobooks.keep_original
        monkeypatch.setattr(audiobooks, "keep_original", lambda *a: (real(*a), stop.append(1)))
    else:
        real = audiobooks.write_manifest
        monkeypatch.setattr(audiobooks, "write_manifest", lambda p, r: (
            real(p, r), stop.append(1) if r.get("pending") else None))
    jid = db.enqueue("audiobook", "Story", str(shelf.path), source="chaptarr", source_id="12")
    pipeline.run_job(jid, shelf.settings, home / "cache", should_cancel=lambda: bool(stop))
    assert stop and db.get(jid)["status"] == "cancelled"
    assert shelf.path.read_bytes() == shelf.original
    assert audiobooks.status_for(shelf.path) == ("unscanned", False)


@pytest.mark.ffmpeg
def test_a_censored_book_that_was_renamed_is_not_taken_for_an_original(shelf):
    shelf.run()
    moved = shelf.path.with_name("Renamed.m4b")
    shelf.path.rename(moved)
    settings = shelf.settings
    settings.audiobook_discovery = "folders"
    jid = db.enqueue("audiobook", "Story", str(moved), source="audiobook-folder",
                     source_id=audiobooks.folder_id(moved))
    pipeline.run_job(jid, settings, config.CONFIG_DIR / "cache")
    assert db.get(jid)["status"] == "failed"
    assert "another path" in db.get(jid)["message"]


@pytest.mark.ffmpeg
def test_a_retagged_censored_book_is_not_taken_for_an_original(shelf):
    shelf.run()
    tagged = shelf.path.with_name("tagged.m4b")
    ff("-i", shelf.path, "-map", "0:a", "-c", "copy", "-metadata", "title=New", tagged)
    os.replace(tagged, shelf.path)
    job = shelf.run()
    assert job["status"] == "failed" and "retagged" in job["message"]
    assert backup(shelf).read_bytes() == shelf.original


@pytest.mark.ffmpeg
def test_cleanup_leaves_an_unsettled_book_alone(shelf, monkeypatch):
    killed_at(shelf, monkeypatch, "after")
    os.utime(backup(shelf), (1, 1))
    audiobooks.prune(shelf.settings)
    assert backup(shelf).read_bytes() == shelf.original


# -- hearing all of it ----------------------------------------------------------

def ff(*args):
    out = media._run([media.FFMPEG, "-v", "error", "-y", *map(str, args)])
    assert out.returncode == 0, out.stderr


def heard_by(monkeypatch, answer):
    """Stand in for Whisper; returns the length of each piece it was given."""
    pieces = []

    def transcribe(wav, **k):
        with wave.open(str(wav)) as w:
            pieces.append(w.getnframes() / w.getframerate())
        return asr.Transcript(answer(pieces), "en", pieces[-1], "test")
    monkeypatch.setattr(asr, "transcribe", transcribe)
    return pieces


FAKE_JOB = SimpleNamespace(job_id=1, _progress=lambda *a: lambda f: None, should_cancel=lambda: False)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("kind", ["no header", "joined"])
def test_an_mp3_that_understates_its_length_is_heard_and_censored_whole(tmp_path, kind):
    path = tmp_path / "book.mp3"
    if kind == "no header":
        ff("-f", "lavfi", "-i", "anoisesrc=d=30:a=0.8:r=44100", "-f", "lavfi", "-i",
           "sine=f=500:d=60:sample_rate=44100", "-filter_complex", "[0][1]concat=n=2:v=0:a=1",
           "-c:a", "libmp3lame", "-q:a", "5", "-write_xing", "0", path)
    else:
        for n in (1, 2):
            ff("-f", "lavfi", "-i", f"sine=f={n}00:d={30*n}", "-c:a", "libmp3lame", "-q:a", "5", tmp_path / f"{n}.mp3")
        path.write_bytes((tmp_path / "1.mp3").read_bytes() + (tmp_path / "2.mp3").read_bytes())
    declared = float(json.loads(media._run([media.FFPROBE, "-v", "error", "-show_format", "-of", "json",
                                            str(path)]).stdout)["format"]["duration"])
    _, _, duration = audiobooks.probe_details(path)
    assert declared < 88 and abs(duration - 90) < .3
    if kind == "no header":
        out = tmp_path / "candidate.part"
        audiobooks.render(path, out, [(80, 82)], config.Settings())
        assert abs(audiobooks.probe_details(out)[2] - 90) < .3


@pytest.fixture
def listener(home, tmp_path, monkeypatch):
    monkeypatch.setattr(audiobooks, "CHUNK_SECONDS", 10)

    def listen(path):
        return audiobooks.listen(path, tmp_path, config.Settings(), home / "cache", FAKE_JOB,
                                 audiobooks.probe_details(path)[2])
    return listen


def tone(path, seconds):
    ff("-f", "lavfi", "-i", f"sine=f=440:d={seconds}", "-c:a", "aac", path)
    return path


@pytest.mark.ffmpeg
def test_closing_music_does_not_fail_the_book(listener, tmp_path, monkeypatch):
    path = tone(tmp_path / "b.m4b", 12)
    # Speech only at 1s, so the last piece has none until heard with the first.
    def answer(pieces):
        return [{"word": "hello", "start": 1, "end": 1.4}] if pieces[-1] > 9 else []
    pieces = heard_by(monkeypatch, answer)
    assert [w["word"] for w in listener(path)] == ["hello"]
    assert len(pieces) == 3, "the wordless piece is heard again together with speech"


@pytest.mark.ffmpeg
def test_opening_music_does_not_fail_the_book(listener, tmp_path, monkeypatch):
    path = tone(tmp_path / "b.m4b", 30)
    calls = heard_by(monkeypatch, lambda p: [] if len(p) == 1 else [
        {"word": "hello", "start": 15 if len(p) == 2 else 5, "end": 15.5 if len(p) == 2 else 5.5}])
    words = listener(path)
    assert words and calls


@pytest.mark.ffmpeg
def test_words_found_on_the_second_listen_are_kept(listener, tmp_path, monkeypatch):
    path = tone(tmp_path / "b.m4b", 12)
    # The first pass misses the ending; the second hears a word 11s in.
    def answer(pieces):
        if len(pieces) == 1:
            return [{"word": "hello", "start": 1, "end": 1.4}]
        return [] if len(pieces) == 2 else [{"word": "hello", "start": 1, "end": 1.4},
                                            {"word": "fuck", "start": 11, "end": 11.4}]
    heard_by(monkeypatch, answer)
    words = listener(path)
    assert [w["word"] for w in words] == ["hello", "fuck"]
    assert abs(words[1]["start"] - 11) < .01


@pytest.mark.ffmpeg
def test_an_engine_that_hears_nothing_is_still_refused(listener, tmp_path, monkeypatch):
    path = tone(tmp_path / "b.m4b", 12)
    heard_by(monkeypatch, lambda p: [])
    with pytest.raises(ValueError, match="No words returned"):
        listener(path)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("seconds,first,again", [
    (45, [{"word": "hello", "start": 9, "end": 9.4}], 12),   # the speech was not heard again
    (12, [], 11),                                            # a short book with nothing to compare
])
def test_a_stray_word_does_not_prove_the_engine_works(listener, tmp_path, monkeypatch, seconds, first, again):
    path = tone(tmp_path / "b.m4b", seconds)
    monkeypatch.setattr(audiobooks, "SPEECH_BEFORE", 5)
    heard_by(monkeypatch, lambda p: first if len(p) == 1 else [] if len(p) == 2 and first
             else [{"word": "you", "start": again, "end": again + .3}] if len(p) == (3 if first else 2) else [])
    with pytest.raises(ValueError, match="No words returned"):
        listener(path)


def test_an_empty_answer_is_not_remembered(tmp_path, monkeypatch):
    wav = tmp_path / "a.wav"
    with wave.open(str(wav), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(b"\1\2" * 16000)
    answers = [[], [], [{"word": "hello", "start": 0, "end": .4}]]
    monkeypatch.setattr(asr, "transcribe_remote",
                        lambda *a: asr.Transcript(answers.pop(0), "en", 1.0, "x"))
    def ask(**k):
        return asr.transcribe(wav, remote_url="http://x", remote_model="m", cache_dir=tmp_path / "c", **k).words
    assert ask() == []                       # films keep remembering it
    assert ask(keep_empty=False) == []       # an older saved empty answer is not trusted
    assert ask(keep_empty=False)[0]["word"] == "hello"
    assert ask(keep_empty=False)[0]["word"] == "hello"
    assert answers == []


# -- the saved Chaptarr key ------------------------------------------------------

@pytest.fixture
def asked(client, monkeypatch):
    settings = config.load()
    settings.chaptarr = config.ArrConfig(url="http://chaptarr:8789", api_key="SAVED", enabled=True)
    config.save(settings)
    seen = []

    def get(self, endpoint, **params):
        seen.append((self.url, self.api_key))
        return {"version": "1", "appName": "Chaptarr"} if endpoint == "system/status" else []
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", get)
    return seen


ROUTES = [("/api/audiobooks/check", {"connection_only": True}),
          ("/api/audiobooks/check", {"roots": [], "discovery": "chaptarr"}),
          ("/api/settings/test/chaptarr", {})]


@pytest.mark.parametrize("route,body", ROUTES)
@pytest.mark.parametrize("typed", ["", "********", None])
def test_saved_key_is_never_sent_to_another_address(client, asked, book, route, body, typed):
    body = {**body, "url": "http://elsewhere:8789", "api_key": typed}
    if "roots" in body:
        body["roots"] = book[0].audiobook_roots
    answer = client.post(route, json=body)
    assert asked == []
    assert "key" in answer.text.lower()


@pytest.mark.parametrize("route,body", [ROUTES[0], ROUTES[2]])
def test_saved_key_still_works_for_its_own_address(client, asked, route, body):
    client.post(route, json={**body, "url": "http://chaptarr:8789/", "api_key": "********"})
    assert asked == [("http://chaptarr:8789", "SAVED")]
    client.post(route, json={**body, "url": "http://elsewhere:8789", "api_key": "TYPED"})
    assert asked[-1] == ("http://elsewhere:8789", "TYPED")


def test_a_new_address_cannot_be_saved_with_the_old_key(client, asked):
    for key in ({"api_key": "********"}, {}):
        r = client.put("/api/settings", json={"chaptarr": {"url": "http://elsewhere:8789", **key}})
        assert r.status_code == 400
        assert "chaptarr.api_key" in r.json()["errors"]
    assert config.load().chaptarr.url == "http://chaptarr:8789"
    r = client.put("/api/settings", json={"chaptarr": {"url": "http://elsewhere:8789", "api_key": "NEW"}})
    assert r.status_code == 200
    assert (config.load().chaptarr.url, config.load().chaptarr.api_key) == ("http://elsewhere:8789", "NEW")
    assert client.put("/api/settings", json={"chaptarr": {"url": "", "api_key": "********"}}).status_code == 200
