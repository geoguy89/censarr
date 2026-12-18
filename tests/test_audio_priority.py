"""Tests for censored audio track priority: config, FFmpeg muxing, reordering,
reversibility on removal, pipeline integration, and bulk preview/apply API."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from censarr import config, db, main, media, pipeline, validate, worker
from mediakit import audio_tags, make_media, run, srt, streams


# -- helpers ------------------------------------------------------------------

def _stream_hash(path: Path, map_spec: str) -> str:
    """MD5 of a single stream's encoded packets (proves stream-copy preservation)."""
    out = run([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
        "-map", map_spec, "-c", "copy", "-f", "streamhash", "-",
    ])
    return out.stdout.strip()


def _make_multitrack(
    dest: Path,
    audio_specs: list[dict],
    *,
    seconds: float = 3.0,
    sub_specs: list[dict] | None = None,
    attachment: Path | None = None,
) -> Path:
    """Build a synthetic media file with custom audio tracks, subtitles, and optional attachment."""
    container = dest.suffix.lower().lstrip(".")
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=size=160x90:rate=10:duration={seconds}",
    ]
    for i, spec in enumerate(audio_specs):
        freq = spec.get("freq", 440 + i * 110)
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}"]
    sub_inputs: list[int] = []
    for i, sub in enumerate(sub_specs or []):
        sub_path = dest.with_name(f"{dest.stem}_sub{i}.srt")
        srt(sub_path, seconds, [(0.2, 1.2, sub.get("text", f"sub {i}"))])
        sub_inputs.append(1 + len(audio_specs) + i)
        cmd += ["-i", str(sub_path)]

    cmd += ["-map", "0:v"]
    for i in range(len(audio_specs)):
        cmd += ["-map", f"{1 + i}:a"]
    for inp in sub_inputs:
        cmd += ["-map", f"{inp}:s"]

    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac"]
    for i, spec in enumerate(audio_specs):
        lang = spec.get("language")
        if lang:
            cmd += [f"-metadata:s:a:{i}", f"language={lang}"]
        title = spec.get("title")
        if title:
            cmd += [f"-metadata:s:a:{i}", f"title={title}"]
        disp = spec.get("disposition", "0")
        cmd += [f"-disposition:a:{i}", disp]

    if sub_specs:
        sub_codec = "mov_text" if container == "mp4" else "srt"
        cmd += ["-c:s", sub_codec]
        for i, sub in enumerate(sub_specs):
            if sub.get("language"):
                cmd += [f"-metadata:s:s:{i}", f"language={sub['language']}"]
            if sub.get("title"):
                cmd += [f"-metadata:s:s:{i}", f"title={sub['title']}"]
            cmd += [f"-disposition:s:{i}", sub.get("disposition", "0")]

    if attachment is not None and container == "mkv":
        cmd += ["-attach", str(attachment), "-metadata:s:t:0", "mimetype=application/x-truetype-font"]

    if container == "mkv":
        cmd += ["-default_mode", "passthrough"]
    cmd += ["-t", str(seconds), str(dest)]
    run(cmd)
    return dest


def _audio_dispositions(path: Path) -> list[dict[str, int]]:
    return [
        {k: int(v) for k, v in (s.get("disposition") or {}).items() if v}
        for s in streams(path) if s["codec_type"] == "audio"
    ]


# -- unit tests (no ffmpeg) ---------------------------------------------------

def test_default_config_and_upgrade_backward_compatibility(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", cfg)

    # Fresh install defaults to preserve
    assert config.load().censored_audio_priority == "preserve"

    # Existing config.yaml without the key upgrades to preserve
    cfg.write_text("track_title: Censored - English\n", encoding="utf8")
    assert config.load().censored_audio_priority == "preserve"

    # Round-trip save/load
    s = config.load()
    s.censored_audio_priority = "first_and_default"
    config.save(s)
    assert config.load().censored_audio_priority == "first_and_default"


def test_validate_audio_priority_choices():
    for valid in ("preserve", "first", "first_and_default"):
        clean, errors = validate.check({"censored_audio_priority": valid})
        assert not errors
        assert clean["censored_audio_priority"] == valid

    _, errors = validate.check({"censored_audio_priority": "invalid_mode"})
    assert "censored_audio_priority" in errors


def test_cleaned_language_handling():
    def _a(lang):
        return media.AudioStream(0, 0, "aac", 2, 48000, lang, "", True)

    assert media.cleaned_language(_a("eng")) == "eng"
    assert media.cleaned_language(_a("spa")) == "spa"
    assert media.cleaned_language(_a("")) == ""
    assert media.cleaned_language(_a("und")) == ""
    assert media.cleaned_language(_a("unknown")) == ""


def test_matches_priority_logic():
    def _probe(tracks):
        return media.Probe(Path("x.mkv"), 10.0, 1, tracks, "mkv")

    c_last = media.AudioStream(2, 1, "aac", 2, 48000, "eng", "Censored - English", False, mark="1")
    o_first_def = media.AudioStream(1, 0, "aac", 2, 48000, "eng", "Original", True)
    p_preserve = _probe([o_first_def, c_last])
    assert media.matches_priority(p_preserve, "preserve")
    assert not media.matches_priority(p_preserve, "first")
    assert not media.matches_priority(p_preserve, "first_and_default")

    c_first_nodef = media.AudioStream(1, 0, "aac", 2, 48000, "eng", "Censored - English", False, mark="1")
    o_second_def = media.AudioStream(2, 1, "aac", 2, 48000, "eng", "Original", True)
    p_first = _probe([c_first_nodef, o_second_def])
    assert media.matches_priority(p_first, "preserve")
    assert media.matches_priority(p_first, "first")
    assert not media.matches_priority(p_first, "first_and_default")

    c_first_def = media.AudioStream(1, 0, "aac", 2, 48000, "eng", "Censored - English", True, mark="1")
    o_second_nodef = media.AudioStream(2, 1, "aac", 2, 48000, "eng", "Original", False)
    p_first_def = _probe([c_first_def, o_second_nodef])
    assert media.matches_priority(p_first_def, "first_and_default")
    assert not media.matches_priority(p_first_def, "first")

    # Fails first_and_default if another audio track is still default
    p_both_def = _probe([c_first_def, o_second_def])
    assert not media.matches_priority(p_both_def, "first_and_default")


def test_restore_default_args_cases():
    o0 = media.AudioStream(1, 1, "aac", 2, 48000, "eng", "A", False)
    o1 = media.AudioStream(2, 2, "aac", 2, 48000, "spa", "B", False)

    # Recorded single index
    c = media.AudioStream(0, 0, "aac", 2, 48000, "eng", "C", True, orig_default="1")
    assert media._restore_default_args([o0, o1], [c], audio_offset=0) == ["-disposition:a:1", "+default"]

    # Recorded multiple indices
    c_multi = media.AudioStream(0, 0, "aac", 2, 48000, "eng", "C", True, orig_default="0,1")
    assert media._restore_default_args([o0, o1], [c_multi], audio_offset=0) == [
        "-disposition:a:0", "+default", "-disposition:a:1", "+default",
    ]

    # Recorded "none" -> restore nothing
    c_none = media.AudioStream(0, 0, "aac", 2, 48000, "eng", "C", True, orig_default="none")
    assert media._restore_default_args([o0, o1], [c_none], audio_offset=0) == []

    # Missing tag (MP4/legacy) -> conservative fallback to first remaining audio track
    c_notag = media.AudioStream(0, 0, "aac", 2, 48000, "eng", "C", True, orig_default="")
    assert media._restore_default_args([o0, o1], [c_notag], audio_offset=0) == ["-disposition:a:0", "+default"]


# -- real ffmpeg tests --------------------------------------------------------

@pytest.mark.ffmpeg
@pytest.mark.parametrize("ext", ["mkv", "mp4"])
@pytest.mark.parametrize("priority", ["preserve", "first", "first_and_default"])
def test_build_cleaned_file_all_priorities(tmp_path, ext, priority):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    src = _make_multitrack(
        tmp_path / f"ep.{ext}",
        [
            {"language": "eng", "title": "English Main", "disposition": "default"},
            {"language": "eng", "title": "English Commentary", "disposition": "comment"},
            {"language": "spa", "title": "Spanish", "disposition": "0"},
        ],
        sub_specs=[
            {"language": "eng", "title": "English", "disposition": "default"},
            {"language": "eng", "title": "Forced", "disposition": "forced"},
        ],
    )
    orig = media.probe(src)
    orig_disps = _audio_dispositions(src)
    orig_v_hash = _stream_hash(src, "0:v:0")
    orig_a_hashes = [_stream_hash(src, f"0:a:{i}") for i in range(3)]

    dest = tmp_path / f"out_{priority}.{ext}"
    track = media.pick_source_track(orig)
    media.build_cleaned_file(orig, track, [(0.5, 1.0)], dest, priority=priority)
    got = media.verify_replacement(orig, dest, expected_priority=priority)

    assert len(got.audio) == 4
    assert len(got.subtitles) == 2
    assert _stream_hash(dest, "0:v:0") == orig_v_hash

    disps = _audio_dispositions(dest)
    if priority == "preserve":
        assert got.cleaned_track.audio_index == 3
        assert not got.audio[3].default
        assert got.audio[0].default
        for i in range(3):
            assert _stream_hash(dest, f"0:a:{i}") == orig_a_hashes[i]
    elif priority == "first":
        assert got.cleaned_track.audio_index == 0
        assert not got.audio[0].default
        assert got.audio[1].default
        if ext == "mkv" or orig_disps[1].get("comment") == 1:
            assert disps[2].get("comment") == 1
        assert not got.audio[2].default
        assert not got.audio[3].default
        for i in range(3):
            assert _stream_hash(dest, f"0:a:{i + 1}") == orig_a_hashes[i]
    else:  # first_and_default
        assert got.cleaned_track.audio_index == 0
        assert got.audio[0].default
        assert not got.audio[1].default
        assert not got.audio[2].default
        assert not got.audio[3].default
        # Commentary disposition must survive clearing default!
        if ext == "mkv" or orig_disps[1].get("comment") == 1:
            assert disps[2].get("comment") == 1
        for i in range(3):
            assert _stream_hash(dest, f"0:a:{i + 1}") == orig_a_hashes[i]

    # Subtitle dispositions preserved (where supported by container/ffmpeg)
    orig_subs = [s for s in streams(src) if s["codec_type"] == "subtitle"]
    sub_streams = [s for s in streams(dest) if s["codec_type"] == "subtitle"]
    if ext == "mkv" or orig_subs[0]["disposition"].get("default") == 1:
        assert sub_streams[0]["disposition"].get("default") == 1
    if ext == "mkv" or orig_subs[1]["disposition"].get("forced") == 1:
        assert sub_streams[1]["disposition"].get("forced") == 1


@pytest.mark.ffmpeg
def test_mkv_attachments_foreign_language_and_missing_language(tmp_path):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    font = tmp_path / "font.ttf"
    font.write_bytes(b"\x00\x01\x00\x00fakefontdata")

    # Foreign primary language + attachment
    src_spa = _make_multitrack(
        tmp_path / "foreign.mkv",
        [{"language": "spa", "title": "Spanish", "disposition": "default"}],
        attachment=font,
    )
    orig_spa = media.probe(src_spa)
    assert orig_spa.attachments == 1
    dst_spa = tmp_path / "foreign_out.mkv"
    media.build_cleaned_file(
        orig_spa, media.pick_source_track(orig_spa), [(0.5, 1.0)], dst_spa,
        priority="first_and_default",
    )
    got_spa = media.verify_replacement(orig_spa, dst_spa, expected_priority="first_and_default")
    assert got_spa.attachments == 1
    assert got_spa.audio[0].language == "spa"

    # Missing language metadata -> do not fabricate "eng"
    src_nolang = _make_multitrack(
        tmp_path / "nolang.mkv",
        [{"title": "Main", "disposition": "default"}],
    )
    orig_nl = media.probe(src_nolang)
    dst_nl = tmp_path / "nolang_out.mkv"
    media.build_cleaned_file(
        orig_nl, media.pick_source_track(orig_nl), [(0.5, 1.0)], dst_nl,
        priority="first_and_default",
    )
    got_nl = media.verify_replacement(orig_nl, dst_nl, expected_priority="first_and_default")
    assert got_nl.audio[0].language in ("", "und")


@pytest.mark.ffmpeg
def test_mkv_reversibility_restores_exact_defaults_and_none(tmp_path):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)

    # Case 1: second track (index 1) was default -> restored on removal
    src = _make_multitrack(
        tmp_path / "second_def.mkv",
        [
            {"language": "eng", "title": "Stereo", "disposition": "0"},
            {"language": "eng", "title": "Surround", "disposition": "default"},
        ],
    )
    orig = media.probe(src)
    cleaned = tmp_path / "second_def_clean.mkv"
    media.build_cleaned_file(orig, media.pick_source_track(orig), [(0.5, 1.0)],
                             cleaned, priority="first_and_default")
    p_clean = media.probe(cleaned)
    assert p_clean.audio[0].default
    assert p_clean.audio[0].orig_default == "1"
    assert not p_clean.audio[1].default and not p_clean.audio[2].default

    restored = tmp_path / "second_def_restored.mkv"
    media.remove_cleaned_track(p_clean, restored)
    p_rest = media.verify_replacement(p_clean, restored, expected_audio=2, expect_cleaned=False)
    assert not p_rest.audio[0].default
    assert p_rest.audio[1].default

    # Case 2: no original track was default -> none default after removal
    src_none = _make_multitrack(
        tmp_path / "no_def.mkv",
        [{"language": "eng", "title": "A", "disposition": "0"}],
    )
    orig_none = media.probe(src_none)
    assert not orig_none.audio[0].default
    cleaned_none = tmp_path / "no_def_clean.mkv"
    media.build_cleaned_file(orig_none, orig_none.audio[0], [(0.5, 1.0)],
                             cleaned_none, priority="first_and_default")
    p_cn = media.probe(cleaned_none)
    assert p_cn.audio[0].default
    assert p_cn.audio[0].orig_default == "none"

    restored_none = tmp_path / "no_def_restored.mkv"
    media.remove_cleaned_track(p_cn, restored_none)
    p_rn = media.verify_replacement(p_cn, restored_none, expected_audio=1, expect_cleaned=False)
    assert not p_rn.audio[0].default


@pytest.mark.ffmpeg
def test_mp4_removal_falls_back_to_first_audio_default(tmp_path):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    src = make_media(tmp_path / "ep.mp4", seconds=3.0)
    orig = media.probe(src)
    cleaned = tmp_path / "ep_clean.mp4"
    media.build_cleaned_file(orig, orig.audio[0], [(0.5, 1.0)], cleaned, priority="first_and_default")
    p_clean = media.probe(cleaned)
    assert p_clean.audio[0].default and not p_clean.audio[1].default

    restored = tmp_path / "ep_restored.mp4"
    media.remove_cleaned_track(p_clean, restored)
    p_rest = media.verify_replacement(p_clean, restored, expected_audio=1, expect_cleaned=False)
    assert p_rest.audio[0].default


@pytest.mark.ffmpeg
@pytest.mark.parametrize("ext", ["mkv", "mp4"])
def test_reorder_existing_censored_file_and_idempotency(tmp_path, ext):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    # Build a classic (preserve) censored file with special characters in filename
    src = _make_multitrack(
        tmp_path / f"Show [2026] 'S01E01' — Café.{ext}",
        [
            {"language": "eng", "title": "Original", "disposition": "default"},
            {"language": "eng", "title": "Commentary", "disposition": "comment"},
        ],
    )
    orig = media.probe(src)
    classic = tmp_path / f"Show [2026] 'S01E01' — Café_classic.{ext}"
    media.build_cleaned_file(orig, orig.audio[0], [(0.5, 1.0)], classic, priority="preserve")
    p_classic = media.probe(classic)
    assert p_classic.cleaned_track.audio_index == 2

    # Capture stream hashes and dispositions before reorder
    classic_disps = _audio_dispositions(classic)
    v_hash = _stream_hash(classic, "0:v:0")
    orig0_hash = _stream_hash(classic, "0:a:0")
    orig1_hash = _stream_hash(classic, "0:a:1")
    clean_hash = _stream_hash(classic, "0:a:2")

    # Reorder -> first_and_default (stream copy only!)
    reordered = tmp_path / f"reordered.{ext}"
    media.reorder_cleaned_track(p_classic, reordered, 2, "first_and_default")
    p_re = media.verify_replacement(p_classic, reordered, expected_audio=3,
                                    expected_priority="first_and_default")
    assert media.matches_priority(p_re, "first_and_default")
    assert _stream_hash(reordered, "0:v:0") == v_hash
    assert _stream_hash(reordered, "0:a:0") == clean_hash
    assert _stream_hash(reordered, "0:a:1") == orig0_hash
    assert _stream_hash(reordered, "0:a:2") == orig1_hash
    if ext == "mkv" or classic_disps[1].get("comment") == 1:
        assert _audio_dispositions(reordered)[2].get("comment") == 1

    # Demote first_and_default -> first (restores original default on a:1)
    demoted = tmp_path / f"demoted.{ext}"
    media.reorder_cleaned_track(p_re, demoted, 0, "first")
    p_dem = media.verify_replacement(p_re, demoted, expected_audio=3, expected_priority="first")
    assert media.matches_priority(p_dem, "first")
    assert not p_dem.audio[0].default
    assert p_dem.audio[1].default


@pytest.mark.ffmpeg
def test_verify_replacement_checks_interleave_when_cleaned_is_first(tmp_path, monkeypatch):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    src = make_media(tmp_path / "ep.mkv", seconds=4.0)
    orig = media.probe(src)
    out = tmp_path / "out.mkv"
    media.build_cleaned_file(orig, orig.audio[0], [(0.5, 1.0)], out, priority="first_and_default")

    seen_calls = []
    orig_check = media.check_interleave

    def spy(path, cleaned_index, duration, reference=0):
        seen_calls.append((cleaned_index, reference))
        return orig_check(path, cleaned_index, duration, reference=reference)

    monkeypatch.setattr(media, "check_interleave", spy)
    media.verify_replacement(orig, out, expected_priority="first_and_default")
    assert seen_calls == [(0, 1)]


@pytest.mark.ffmpeg
def test_reprocess_already_censored_file_no_duplicates(tmp_path):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    src = make_media(tmp_path / "ep.mkv", seconds=3.0)
    orig = media.probe(src)
    first_pass = tmp_path / "pass1.mkv"
    media.build_cleaned_file(orig, orig.audio[0], [(0.5, 1.0)], first_pass, priority="first_and_default")
    p1 = media.probe(first_pass)
    assert len(p1.audio) == 2 and p1.audio[0].is_cleaned and p1.audio[0].orig_default == "0"

    # Re-censor dropping the previous censored track (index 0)
    second_pass = tmp_path / "pass2.mkv"
    media.build_cleaned_file(p1, media.pick_source_track(p1), [(1.0, 1.5)], second_pass,
                             drop_audio=(0,), priority="first_and_default")
    p2 = media.verify_replacement(p1, second_pass, expected_audio=2, expected_priority="first_and_default")
    assert sum(1 for a in p2.audio if a.is_cleaned) == 1
    assert p2.audio[0].orig_default == "0"


# -- pipeline & API tests (Phase 4 bulk preview / apply) ----------------------

@pytest.fixture
def isolated_app(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.yaml")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "censarr.sqlite")
    db._local.conn = None
    db._schema_ready = False
    monkeypatch.setattr(main.worker, "nudge", lambda: None)
    return tmp_path


@pytest.mark.ffmpeg
def test_bulk_preview_apply_and_pipeline_reorder(isolated_app, monkeypatch):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    client = TestClient(main.app)

    # Create two already-censored files:
    # ep1: classic (preserve) -> needs remux
    # ep2: already first_and_default -> already matching
    # ep3: missing on disk -> ambiguous
    raw1 = make_media(isolated_app / "raw1.mkv", seconds=3.0)
    ep1 = isolated_app / "ep1.mkv"
    media.build_cleaned_file(media.probe(raw1), media.probe(raw1).audio[0], [(0.5, 1.0)],
                             ep1, priority="preserve")

    raw2 = make_media(isolated_app / "raw2.mkv", seconds=3.0)
    ep2 = isolated_app / "ep2.mkv"
    media.build_cleaned_file(media.probe(raw2), media.probe(raw2).audio[0], [(0.5, 1.0)],
                             ep2, priority="first_and_default")

    ep3 = isolated_app / "missing.mkv"

    # Record finished clean jobs for all three
    for idx, (title, p) in enumerate([("Show A", ep1), ("Show B", ep2), ("Show C", ep3)], start=1):
        jid = db.enqueue("episode", title, str(p), subtitle=f"S01E0{idx}")
        db.update(jid, status="done", muted=5, added_bytes=123456, finished_at=1000.0 + idx)

    # Default setting is preserve -> apply is refused
    resp = client.post("/api/library/audio-priority/apply")
    assert resp.status_code == 400

    # Update setting to first_and_default
    resp = client.put("/api/settings", json={"censored_audio_priority": "first_and_default"})
    assert resp.status_code == 200
    assert resp.json()["censored_audio_priority"] == "first_and_default"

    # Preview
    prev = client.get("/api/library/audio-priority/preview").json()
    assert prev["priority"] == "first_and_default"
    assert prev["eligible"] == 2
    assert prev["already_matching"] == 1
    assert prev["needs_remux"] == 1
    assert prev["rewrite_bytes"] == ep1.stat().st_size
    assert prev["temp_bytes"] == ep1.stat().st_size + 512 * 1024 * 1024
    assert prev["ambiguous_count"] == 1

    # Apply -> queues only ep1
    applied = client.post("/api/library/audio-priority/apply").json()
    assert applied["queued"] == 1
    assert applied["already_matching"] == 1
    assert applied["ambiguous_count"] == 1

    # Second apply while queued -> does not double-queue
    applied2 = client.post("/api/library/audio-priority/apply").json()
    assert applied2["queued"] == 0
    assert applied2["already_queued"] == 1

    # Execute the queued reorder job via pipeline.run_job
    job = db.next_queued()
    assert job is not None
    assert job["action"] == "reorder"
    assert job["path"] == str(ep1)
    pipeline.run_job(job["id"], config.load(), isolated_app / "cache")

    finished = db.get(job["id"])
    assert finished["status"] == "done"

    # ep1 is now first_and_default!
    p_after = media.probe(ep1)
    assert media.matches_priority(p_after, "first_and_default")

    # Original censorship history and stats are completely preserved!
    st = db.stats()
    assert st["cleaned_files"] == 3
    assert st["words_muted"] == 15
    assert st["added_bytes"] == 123456 * 3
    cp = db.cleaned_paths([str(ep1)])
    assert cp[str(ep1)]["muted"] == 5
    assert cp[str(ep1)]["added_bytes"] == 123456

    # Preview again -> ep1 now already_matching, 0 needs_remux
    prev2 = client.get("/api/library/audio-priority/preview").json()
    assert prev2["already_matching"] == 2
    assert prev2["needs_remux"] == 0


# -- additional edge-case tests -----------------------------------------------

@pytest.mark.ffmpeg
def test_multiple_defaults_no_defaults_and_special_dispositions_mkv(tmp_path):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)

    # 1) Multiple existing default tracks + hearing_impaired + visual_impaired + dub
    src = _make_multitrack(
        tmp_path / "multi_def.mkv",
        [
            {"language": "eng", "title": "Main", "disposition": "default"},
            {"language": "eng", "title": "AD", "disposition": "default+visual_impaired"},
            {"language": "eng", "title": "HI", "disposition": "hearing_impaired"},
            {"language": "fre", "title": "French Dub", "disposition": "dub"},
        ],
    )
    orig = media.probe(src)
    assert orig.audio[0].default and orig.audio[1].default

    # Mode: first -> both original defaults remain default, censored is NOT default
    out_first = tmp_path / "multi_first.mkv"
    media.build_cleaned_file(orig, orig.audio[0], [(0.5, 1.0)], out_first, priority="first")
    p_first = media.verify_replacement(orig, out_first, expected_priority="first")
    assert not p_first.audio[0].default
    assert p_first.audio[1].default and p_first.audio[2].default
    disps_first = _audio_dispositions(out_first)
    assert disps_first[2].get("visual_impaired") == 1
    assert disps_first[3].get("hearing_impaired") == 1
    assert disps_first[4].get("dub") == 1

    # Mode: first_and_default -> only censored is default, special flags preserved, orig_default="0,1"
    out_def = tmp_path / "multi_def_out.mkv"
    media.build_cleaned_file(orig, orig.audio[0], [(0.5, 1.0)], out_def, priority="first_and_default")
    p_def = media.verify_replacement(orig, out_def, expected_priority="first_and_default")
    assert p_def.audio[0].default
    assert p_def.audio[0].orig_default == "0,1"
    assert not any(a.default for a in p_def.audio[1:])
    disps_def = _audio_dispositions(out_def)
    assert disps_def[2].get("visual_impaired") == 1
    assert disps_def[3].get("hearing_impaired") == 1
    assert disps_def[4].get("dub") == 1

    # Removal restores BOTH original defaults (0 and 1) and preserves special flags
    restored = tmp_path / "multi_restored.mkv"
    media.remove_cleaned_track(p_def, restored)
    p_rest = media.verify_replacement(p_def, restored, expected_audio=4, expect_cleaned=False)
    assert p_rest.audio[0].default and p_rest.audio[1].default
    assert not p_rest.audio[2].default and not p_rest.audio[3].default
    disps_rest = _audio_dispositions(restored)
    assert disps_rest[1].get("visual_impaired") == 1
    assert disps_rest[2].get("hearing_impaired") == 1
    assert disps_rest[3].get("dub") == 1

    # 2) No existing default track in `first` mode -> none auto-promoted to default
    src_nodef = _make_multitrack(
        tmp_path / "no_def_first.mkv",
        [{"language": "eng", "title": "A", "disposition": "0"}],
    )
    orig_nd = media.probe(src_nodef)
    out_nd = tmp_path / "no_def_first_out.mkv"
    media.build_cleaned_file(orig_nd, orig_nd.audio[0], [(0.5, 1.0)], out_nd, priority="first")
    p_nd = media.verify_replacement(orig_nd, out_nd, expected_priority="first")
    assert not p_nd.audio[0].default and not p_nd.audio[1].default


@pytest.mark.ffmpeg
@pytest.mark.parametrize("ext", ["mkv", "mp4"])
def test_build_first_and_default_with_censored_subtitles(tmp_path, ext):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    src = make_media(tmp_path / f"with_subs.{ext}", seconds=3.0, subtitles=True)
    orig = media.probe(src)
    masked = srt(tmp_path / "masked.srt", 3.0, [(0.2, 1.0, "oh ****")])
    out = tmp_path / f"out_subs.{ext}"
    media.build_cleaned_file(
        orig, orig.audio[0], [(0.5, 1.0)], out,
        subtitles=masked, priority="first_and_default",
    )
    got = media.verify_replacement(
        orig, out, expected_audio=2, expected_subtitles=2,
        expected_priority="first_and_default",
    )
    assert got.audio[0].is_cleaned and got.audio[0].default
    assert len(got.our_subtitles) == 1


@pytest.mark.ffmpeg
def test_chapters_container_metadata_and_multiple_video_streams_preserved(tmp_path):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    meta = tmp_path / "meta.txt"
    meta.write_text(
        ";FFMETADATA1\n"
        "title=My Episode Title\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1500\ntitle=Intro\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1500\nEND=3000\ntitle=Main\n",
        encoding="utf8",
    )
    src = tmp_path / "chapters_2v.mkv"
    run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=3",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=3",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
        "-i", str(meta),
        "-map", "0:v", "-map", "1:v", "-map", "2:a",
        "-map_metadata", "3", "-map_chapters", "3",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-metadata:s:a:0", "language=eng",
        "-disposition:a:0", "default",
        "-t", "3", str(src),
    ])
    orig = media.probe(src)
    assert orig.video_streams == 2

    out = tmp_path / "chapters_2v_out.mkv"
    media.build_cleaned_file(orig, orig.audio[0], [(0.5, 1.0)], out, priority="first_and_default")
    got = media.verify_replacement(orig, out, expected_priority="first_and_default")
    assert got.video_streams == 2

    info = json.loads(run([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_chapters", str(out),
    ]).stdout)
    assert info["format"]["tags"].get("title") == "My Episode Title"
    assert [c["tags"]["title"] for c in info["chapters"]] == ["Intro", "Main"]


@pytest.mark.ffmpeg
def test_renamed_track_is_recognized_and_reordered(isolated_app):
    # Censor under an older track title, then rename track_title in settings
    media.set_clean_title("Old Clean Name")
    raw = make_media(isolated_app / "raw_renamed.mkv", seconds=3.0)
    ep = isolated_app / "ep_renamed.mkv"
    media.build_cleaned_file(media.probe(raw), media.probe(raw).audio[0], [(0.5, 1.0)],
                             ep, title="Old Clean Name", priority="preserve")

    s = config.load()
    s.track_title = "Family - English"
    s.known_track_titles = ["Old Clean Name"]
    s.censored_audio_priority = "first_and_default"
    config.save(s)

    jid = db.enqueue("episode", "Renamed Show", str(ep), subtitle="S01E01")
    db.update(jid, status="done", muted=2, added_bytes=50000, finished_at=1000.0)

    prev = worker.priority_preview(config.load())
    assert prev["eligible"] == 1
    assert prev["needs_remux"] == 1
    assert prev["ambiguous_count"] == 0

    applied = worker.queue_priority_apply(config.load())
    assert applied["queued"] == 1
    job = db.next_queued()
    pipeline.run_job(job["id"], config.load(), isolated_app / "cache")
    assert db.get(job["id"])["status"] == "done"

    media.set_clean_title("Family - English", ["Old Clean Name"])
    p_after = media.probe(ep)
    assert len(p_after.audio) == 2
    assert media.matches_priority(p_after, "first_and_default")


@pytest.mark.ffmpeg
def test_ambiguous_multiple_cleaned_tracks_and_corrupt_file_skipped(isolated_app):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)

    # Corrupt file
    corrupt = isolated_app / "corrupt.mkv"
    corrupt.write_bytes(b"not a valid mkv")

    # File with TWO Cens-arr-marked audio tracks (ambiguous)
    raw = make_media(isolated_app / "raw_ambig.mkv", seconds=3.0)
    ambig = isolated_app / "ambig.mkv"
    run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(raw),
        "-map", "0:v", "-map", "0:a:0", "-map", "0:a:0", "-map", "0:a:0",
        "-c", "copy",
        "-metadata:s:a:1", f"title={media.DEFAULT_CLEAN_TITLE}",
        "-metadata:s:a:1", f"{media.MARK_KEY}={media.MARK_VALUE}",
        "-metadata:s:a:2", f"title={media.DEFAULT_CLEAN_TITLE}",
        "-metadata:s:a:2", f"{media.MARK_KEY}={media.MARK_VALUE}",
        str(ambig),
    ])
    before_bytes = ambig.read_bytes()

    for idx, p in enumerate((corrupt, ambig), start=1):
        jid = db.enqueue("episode", f"Bad {idx}", str(p))
        db.update(jid, status="done", muted=1, added_bytes=100, finished_at=1000.0 + idx)

    s = config.load()
    s.censored_audio_priority = "first_and_default"
    config.save(s)

    prev = worker.priority_preview(s)
    assert prev["needs_remux"] == 0
    assert prev["ambiguous_count"] == 2

    # Direct reorder job on ambiguous file skips safely without touching bytes
    rj = db.enqueue("episode", "Ambig", str(ambig), action="reorder")
    pipeline.run_job(rj, s, isolated_app / "cache")
    assert db.get(rj)["status"] == "skipped"
    assert "multiple" in db.get(rj)["message"].lower()
    assert ambig.read_bytes() == before_bytes


@pytest.mark.ffmpeg
def test_reorder_safety_disk_space_validation_cancel_backup_and_idempotency(isolated_app, monkeypatch):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    raw = make_media(isolated_app / "raw_safe.mkv", seconds=3.0)
    ep = isolated_app / "ep_safe.mkv"
    media.build_cleaned_file(media.probe(raw), media.probe(raw).audio[0], [(0.5, 1.0)],
                             ep, priority="preserve")
    orig_bytes = ep.read_bytes()

    s = config.load()
    s.censored_audio_priority = "first_and_default"
    s.keep_backup = True
    config.save(s)

    # 1) Insufficient disk space -> fails without touching file or leaving scratch dirs
    monkeypatch.setattr(media, "free_space", lambda _p: 100)
    j_space = db.enqueue("episode", "Space", str(ep), action="reorder")
    pipeline.run_job(j_space, s, isolated_app / "cache")
    assert db.get(j_space)["status"] == "failed"
    assert "free space" in db.get(j_space)["message"].lower()
    assert ep.read_bytes() == orig_bytes
    assert not list(isolated_app.glob("censarr-*"))
    monkeypatch.undo()

    # 2) Failed validation -> original file preserved, scratch cleaned up
    monkeypatch.setattr(media, "verify_replacement",
                        lambda *a, **kw: (_ for _ in ()).throw(media.MediaError("bad output")))
    j_val = db.enqueue("episode", "Val", str(ep), action="reorder")
    pipeline.run_job(j_val, s, isolated_app / "cache")
    assert db.get(j_val)["status"] == "failed"
    assert ep.read_bytes() == orig_bytes
    assert not list(isolated_app.glob("censarr-*"))
    monkeypatch.undo()

    # 3) Cancelled mid-flight -> original file preserved, status cancelled
    j_cancel = db.enqueue("episode", "Cancel", str(ep), action="reorder")
    pipeline.run_job(j_cancel, s, isolated_app / "cache", should_cancel=lambda: True)
    assert db.get(j_cancel)["status"] == "cancelled"
    assert ep.read_bytes() == orig_bytes
    assert not list(isolated_app.glob("censarr-*"))

    # 4) Successful reorder with keep_backup=True + refresh call
    refreshes = []
    monkeypatch.setattr(pipeline.arr, "refresh_for",
                        lambda settings, path, **item: (refreshes.append(path), "Plex refreshed")[1])
    j_ok = db.enqueue("episode", "OK", str(ep), action="reorder")
    pipeline.run_job(j_ok, s, isolated_app / "cache")
    assert db.get(j_ok)["status"] == "done"
    assert refreshes == [str(ep)]
    assert ep.with_suffix(".mkv.censarr-backup").is_file()
    assert ep.with_suffix(".mkv.censarr-backup").read_bytes() == orig_bytes
    assert media.matches_priority(media.probe(ep), "first_and_default")

    # 5) Idempotency: running reorder again skips without rewriting or refreshing
    refreshes.clear()
    mtime_before = ep.stat().st_mtime_ns
    j_idem = db.enqueue("episode", "Idem", str(ep), action="reorder")
    pipeline.run_job(j_idem, s, isolated_app / "cache")
    assert db.get(j_idem)["status"] == "skipped"
    assert ep.stat().st_mtime_ns == mtime_before
    assert refreshes == []

    # 6) Switching back to preserve does not touch files and skips reorder jobs
    s.censored_audio_priority = "preserve"
    config.save(s)
    j_pres = db.enqueue("episode", "Preserve", str(ep), action="reorder")
    pipeline.run_job(j_pres, s, isolated_app / "cache")
    assert db.get(j_pres)["status"] == "skipped"
    assert media.matches_priority(media.probe(ep), "first_and_default")


def test_verify_replacement_rejects_wrong_priority_and_disposition(tmp_path):
    media.set_clean_title(media.DEFAULT_CLEAN_TITLE)
    orig = media.Probe(
        Path("in.mkv"), 10.0, 1,
        [media.AudioStream(1, 0, "aac", 2, 48000, "eng", "Orig", True)],
        "mkv", attachments=1,
    )
    # Candidate where cleaned track is at index 1 instead of 0
    bad_order = media.Probe(
        Path("out.mkv"), 10.0, 1,
        [
            media.AudioStream(1, 0, "aac", 2, 48000, "eng", "Orig", True),
            media.AudioStream(2, 1, "aac", 2, 48000, "eng", media.DEFAULT_CLEAN_TITLE, False, mark="1"),
        ],
        "mkv", attachments=1,
    )
    orig_probe = media.probe
    try:
        media.probe = lambda _p: bad_order
        with pytest.raises(media.MediaError, match="audio index 1, expected 0"):
            media.verify_replacement(orig, Path("out.mkv"), expected_priority="first_and_default")

        # Candidate where cleaned track is at 0 but not default
        not_def = media.Probe(
            Path("out.mkv"), 10.0, 1,
            [
                media.AudioStream(1, 0, "aac", 2, 48000, "eng", media.DEFAULT_CLEAN_TITLE, False, mark="1"),
                media.AudioStream(2, 1, "aac", 2, 48000, "eng", "Orig", True),
            ],
            "mkv", attachments=1,
        )
        media.probe = lambda _p: not_def
        with pytest.raises(media.MediaError, match="not marked as default"):
            media.verify_replacement(orig, Path("out.mkv"), expected_priority="first_and_default")

        # Candidate that lost an attachment
        lost_att = media.Probe(
            Path("out.mkv"), 10.0, 1,
            [
                media.AudioStream(1, 0, "aac", 2, 48000, "eng", media.DEFAULT_CLEAN_TITLE, True, mark="1"),
                media.AudioStream(2, 1, "aac", 2, 48000, "eng", "Orig", False),
            ],
            "mkv", attachments=0,
        )
        media.probe = lambda _p: lost_att
        with pytest.raises(media.MediaError, match="0 attachments, the original had 1"):
            media.verify_replacement(orig, Path("out.mkv"), expected_priority="first_and_default")
    finally:
        media.probe = orig_probe

