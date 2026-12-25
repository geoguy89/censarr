"""The saved audiobook list, its background update, and book details."""
import json
import threading
import time
from pathlib import Path

import pytest

from censarr import arr, audiobooks, bookdetails, bookshelf, config, db
from censarr.pipeline import BOOK_STAGES, STAGES


@pytest.fixture
def shelf(home, tmp_path_factory, monkeypatch):
    """Two books known to a stand-in Chaptarr, whose answers tests can change."""
    root = tmp_path_factory.mktemp("library").resolve()
    settings = config.Settings(audiobook_roots=[str(root)])
    settings.chaptarr = config.ArrConfig(url="http://chaptarr:8789", api_key="secret", enabled=True)
    config.save(settings)
    world = type("World", (), {})()
    world.settings, world.asked, world.gate, world.down = settings, [], None, False
    world.files, world.books = [], {}
    for n, title in ((1, "The Dead Sun"), (2, "Red Country")):
        path = root / f"{title} - Some Narrator" / f"file {n}.m4b"
        path.parent.mkdir()
        path.write_bytes(b"x" * 80_000)
        world.files.append({"id": n, "bookId": n, "path": str(path), "mediaInfo": {"audioBitRate": "64 kbps"}})
        world.books[n] = {"id": n, "title": title, "authorId": 7, "seriesTitle": "Saga #1",
                          "narratorNames": ["Ann  Reader", "Ann Reader"], "releaseDate": "2020-03-24T00:00:00Z",
                          "overview": "<p>One &amp; two.</p><script>x</script>", "images": [{"url": "/c.jpg"}]}

    def get(self, endpoint, **params):
        world.asked.append((endpoint, params))
        if world.gate:
            world.gate.wait(10)
        if world.down:
            raise arr.ArrError("could not reach Chaptarr", discovery_fallback=False)
        if endpoint == "author":
            return [{"id": 7, "authorName": "A. Writer"}]
        if endpoint == "book":
            return [world.books[i] for i in params["bookIds"] if i in world.books]
        if "bookFileIds" in params:
            return [f for f in world.files if f["id"] in params["bookFileIds"]]
        if params.get("authorId"):
            return list(world.files)
        raise arr.ArrError("500", discovery_fallback=True)
    monkeypatch.setattr(audiobooks.Chaptarr, "_get", get)
    return world


def test_titles_and_details_come_from_chaptarr(shelf, client):
    data = client.get("/api/audiobooks").json()
    assert [i["title"] for i in data["items"]] == ["Red Country", "The Dead Sun"]
    assert data["items"][0]["seconds"] == 10
    assert data["books"]["1"] == {
        "title": "The Dead Sun", "author": "A. Writer", "series": "Saga #1", "narrators": ["Ann Reader"],
        "released": "2020-03-24", "genres": [], "cover": True}
    assert client.get("/api/audiobooks/book/1").json() == {"overview": "One & two.\nx"}
    assert client.get("/api/audiobooks/book/999").json() == {"overview": ""}
    # Asked for by book, not the whole catalog, and not again on the next visit.
    assert [p for e, p in shelf.asked if e == "book"] == [{"bookIds": [1, 2]}]
    client.get("/api/audiobooks")
    assert len([e for e, _ in shelf.asked if e == "book"]) == 1


@pytest.mark.parametrize("every, one", [
    ("The Wheel of Time #7, 7 pt. 1/2; Ο Τροχός του Χρόνου (The Wheel of Time) #7; Kolo času #7.1; "
     "Sagan om Drakens återkomst #13; La Roue du Temps #13; Ajan pyörä #16", "The Wheel of Time #7"),
    ("מחזור כישור הזמן #9; The Wheel of Time #9, 9 pt. 2/2; La Roue du Temps #18", "The Wheel of Time #9"),
    ("La Roue du Temps #0; The Wheel of Time #0", "The Wheel of Time #0"),
    ("Harry Potter Korean Split-Volume Paperback #3, Part 1 of 2, 3, Part 2 of 2; Harry Potter #3", "Harry Potter #3"),
    ("The Enderverse #1; The First Formic War #1; Enderverse: Publication Order #13", "The First Formic War #1"),
    ("The Renegade Star Universe; Orion Colony #4", "Orion Colony #4"),
    ("Discworld #1", "Discworld #1"),
    ("Kolo času #7.1", "Kolo času #7.1"),        # the only one there is
    ("Warhammer 40,000", "Warhammer 40,000"),
    ("The Stormlight Archive #2.5", "The Stormlight Archive #2.5"),
    ("", ""), (None, ""), (" ; #4", ""),
])
def test_a_book_shows_one_series(every, one):
    assert bookdetails.series_name(every) == one
    assert bookdetails.series_name(one) == one


def test_series_saved_by_an_earlier_version_are_tidied(shelf, client):
    client.get("/api/audiobooks")
    path = config.CONFIG_DIR / "audiobook-details.json"
    saved = json.loads(path.read_text())
    saved["books"]["1"]["series"] = "Kolo času #7.1; The Wheel of Time #7, 7 pt. 1/2"
    bookshelf.forget()
    path.write_text(json.dumps(saved))
    assert client.get("/api/audiobooks").json()["books"]["1"]["series"] == "The Wheel of Time #7"


def test_the_saved_list_shows_while_the_next_one_is_made(shelf, client, monkeypatch):
    first = client.get("/api/audiobooks").json()
    # As after a restart: nothing in memory, and Chaptarr slow to answer.
    bookshelf.forget()
    audiobooks.forget_rows()
    monkeypatch.setattr(bookshelf, "WAIT_WITH_LIST", 0.05)
    shelf.gate = threading.Event()
    try:
        began = time.monotonic()
        again = client.get("/api/audiobooks").json()
        assert time.monotonic() - began < 2
        assert again["refreshing"] and [i["id"] for i in again["items"]] == [i["id"] for i in first["items"]]
        assert again["books"] == first["books"]
        assert client.get("/api/audiobooks/progress").json()["progress"]["step"] == "start"
    finally:
        shelf.gate.set()
    for _ in range(100):
        now = client.get("/api/audiobooks/progress").json()
        if not now["refreshing"]:
            break
        time.sleep(0.05)
    assert now["version"] == first["version"], "nothing changed, so the page need not load it again"


def test_a_saved_list_still_tells_what_a_job_did(shelf, client):
    items = client.get("/api/audiobooks").json()["items"]
    item = next(i for i in items if i["id"] == "1")
    assert "clean" in item["actions"]
    db.enqueue("audiobook", item["title"], item["path"], action="scan")
    path = Path(item["path"])
    audiobooks.write_manifest(path, {
        "status": "scanned", "signature": audiobooks.signature(path), "path": str(path),
        "original": audiobooks.digest(path), "muted": 4})
    shelf.asked.clear()
    after = next(i for i in client.get("/api/audiobooks?saved=true").json()["items"] if i["id"] == "1")
    assert (after["status"], after["scan_hits"], after["job"]["status"], after["actions"]) == ("scanned", 4, "queued", [])
    assert shelf.asked == []


def test_an_old_list_cannot_queue_a_file_that_changed(shelf, client):
    items = client.get("/api/audiobooks").json()["items"]
    Path(items[0]["path"]).write_bytes(b"replaced since")
    saved = client.get("/api/audiobooks?saved=true").json()["items"][0]
    r = client.post("/api/audiobooks/jobs", json={"action": "clean", "ids": [saved["id"]],
                                                  "selection": {saved["id"]: saved["selection_token"]}})
    assert r.status_code == 409 and db.recent() == []


def test_a_failed_update_keeps_the_list_and_says_so(shelf, client):
    client.get("/api/audiobooks")
    shelf.down = True
    data = client.get("/api/audiobooks?refresh=true").json()
    assert len(data["items"]) == 2 and "could not reach Chaptarr" in data["error"]
    # With nothing saved there is only the error to show.
    shelf.settings.chaptarr.url = "http://elsewhere"
    config.save(shelf.settings)
    assert client.get("/api/audiobooks").status_code == 502


def test_a_damaged_saved_list_is_made_again(shelf, client):
    client.get("/api/audiobooks")
    bookshelf.forget()
    (config.CONFIG_DIR / "audiobook-list.json").write_text('{"items": [')
    assert len(client.get("/api/audiobooks").json()["items"]) == 2
    assert json.loads((config.CONFIG_DIR / "audiobook-list.json").read_text())["items"]


def test_covers_are_asked_for_by_number_only(shelf):
    url, headers = bookdetails.cover(shelf.settings, "12")
    assert url == "http://chaptarr:8789/api/v1/mediacover/Books/12/cover.jpg" and headers["X-Api-Key"] == "secret"
    for bad in ("../../system/status", "12/../1", "", "²"):
        assert bookdetails.cover(shelf.settings, bad) is None


def test_words_allowed_under_the_old_folder_title_still_count(shelf):
    path = Path(shelf.files[0]["path"])
    shelf.settings.allow_words_by_title = {"The Dead Sun": ["damn"], path.parent.name: ["hell"], "Other": ["no"]}
    assert set(audiobooks._allowed_for({"title": "The Dead Sun"}, path, shelf.settings)) == {"damn", "hell"}


def test_the_bar_of_an_audiobook_follows_the_listening():
    assert BOOK_STAGES.keys() == STAGES.keys()
    low, high = BOOK_STAGES["listening"]
    assert high - low > 0.8
    ends = [BOOK_STAGES[s] for s in ("probing", "listening", "matching", "judging", "muting", "verifying")]
    assert all(a[1] == b[0] for a, b in zip(ends, ends[1:]))
