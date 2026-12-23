"""Finding Chaptarr without typing, and the folder browser."""
from __future__ import annotations

import pytest

from censarr import chaptarr_setup, config, main
from stubs import Stub


@pytest.fixture
def chaptarr(tmp_path_factory, monkeypatch):
    books = tmp_path_factory.mktemp("media").resolve() / "audiobooks"
    books.mkdir()
    stub = Stub().start()
    stub.books = books
    stub.route("GET", "/initialize.json", {"apiKey": "found-key", "apiRoot": "/api/v1"})
    stub.route("GET", "/api/v1/system/status", {"appName": "Chaptarr", "version": "1.0"})
    stub.route("GET", "/api/v1/rootfolder", [
        {"path": str(books), "isEffectiveDefaultAudiobook": True},
        {"path": "/not/mounted/here", "isEffectiveDefaultAudiobook": True}])
    monkeypatch.setattr(chaptarr_setup, "candidates", lambda s, typed="": [typed or stub.url])
    yield stub
    stub.server.shutdown()


def test_connect_saves_the_key_without_showing_it(home, client, chaptarr):
    answer = client.post("/api/audiobooks/connect", json={})
    assert answer.json() == {"found": True, "connected": True, "url": chaptarr.url,
                             "version": "1.0", "folders": [str(chaptarr.books)],
                             "missing": ["/not/mounted/here"]}
    assert "found-key" not in answer.text
    saved = config.load().chaptarr
    assert (saved.url, saved.api_key, saved.enabled) == (chaptarr.url, "found-key", False)


def test_login_required_finds_only_the_address(home, client, chaptarr):
    chaptarr.route("GET", "/initialize.json", lambda r: (401, {}))
    chaptarr.route("GET", "/login", b"<title>Login - Chaptarr</title>")
    assert client.post("/api/audiobooks/connect", json={}).json() == {
        "found": True, "connected": False, "url": chaptarr.url}
    assert config.load().chaptarr.api_key == ""


@pytest.mark.parametrize("status,app", [(200, "Readarr"), (404, "Chaptarr")])
def test_something_else_answering_is_not_chaptarr(home, client, chaptarr, status, app):
    chaptarr.route("GET", "/initialize.json", lambda r: (status, {"apiKey": "k"}))
    chaptarr.route("GET", "/api/v1/system/status", {"appName": app, "version": "1"})
    assert client.post("/api/audiobooks/connect", json={}).json() == {"found": False}


def test_a_saved_key_is_never_sent_while_searching(home, client, chaptarr):
    settings = config.load()
    settings.chaptarr = config.ArrConfig(url="http://127.0.0.1:9", api_key="saved-secret")
    config.save(settings)
    assert client.post("/api/audiobooks/connect", json={}).json()["connected"]
    assert "saved-secret" not in str([r.headers for r in chaptarr.requests])


def test_a_working_connection_is_kept(home, client, chaptarr):
    settings = config.load()
    settings.chaptarr = config.ArrConfig(url=chaptarr.url, api_key="mine", enabled=True)
    config.save(settings)
    assert client.post("/api/audiobooks/connect", json={}).json()["connected"]
    assert config.load().chaptarr == config.ArrConfig(url=chaptarr.url, api_key="mine", enabled=True)


def test_bad_address_is_refused(home, client):
    answer = client.post("/api/audiobooks/connect", json={"url": "ftp://x"})
    assert answer.status_code in (400, 422) and "chaptarr.url" in answer.text


def test_places_to_look(monkeypatch, tmp_path):
    table = tmp_path / "route"
    table.write_text("Iface Destination Gateway\neth0 00000000 010011AC 0003\n")
    monkeypatch.setattr(chaptarr_setup, "ROUTES", table)
    settings = config.Settings(sonarr=config.ArrConfig(url="http://10.0.0.5:8989"))
    assert chaptarr_setup.candidates(settings, "http://typed:1") == [
        "http://typed:1", "http://172.17.0.1:8789", "http://chaptarr:8789",
        "http://host.docker.internal:8789", "http://10.0.0.5:8789"]


def test_browse_stays_inside_mounted_folders(home, client, tmp_path_factory, monkeypatch):
    media = tmp_path_factory.mktemp("media").resolve()
    base = media / "mount"
    (base / "Books" / "Author").mkdir(parents=True)
    (base / ".hidden").mkdir()
    (base / "file.m4b").write_bytes(b"x")
    outside = media / "outside"
    outside.mkdir()
    (base / "link").symlink_to(outside)
    monkeypatch.setattr(main, "_visible_roots", lambda: [str(base), str(config.CONFIG_DIR)])
    monkeypatch.setattr(chaptarr_setup, "MAYBE_MEDIA", ())
    get = lambda path="": client.get("/api/audiobooks/folders", params={"path": path})
    assert get().json()["folders"] == [{"path": str(base), "name": str(base)}]
    top = get(str(base)).json()
    assert top["parent"] == "" and [f["name"] for f in top["folders"]] == ["Books"]
    assert get(str(base / "Books")).json()["parent"] == str(base)
    for bad in (str(outside), str(base / "link"), str(base / ".." / "outside"),
                "/etc", "relative", str(base / "gone")):
        assert get(bad).status_code == 400, bad
