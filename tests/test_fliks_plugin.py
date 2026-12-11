import time

import pytest

from h0melab.web import (
    db,
    fliks,
    fliks_plugin,
    seerr,
    seerr_matching,
    seerr_processing,
    tmdb,
)

KEY = "fka_" + "a" * 64

MOVIE = {
    "media_type": "movie",
    "tmdb_id": 157336,
    "title": "Interstellar",
    "release_year": 2014,
    "seasons": [],
}
SERIES = {
    "media_type": "tv",
    "tmdb_id": 1405,
    "title": "Dexter",
    "release_year": 2006,
    "seasons": [{"season_number": 1}, {"season_number": 2}],
}
HITS = [
    {"url": "https://filmpalast.to/interstellar", "source": "filmpalast"},
    {"url": "https://megakino.ms/interstellar", "source": "megakino"},
]


@pytest.fixture(autouse=True)
def clean_cache():
    fliks_plugin._search_cache.clear()
    yield
    fliks_plugin._search_cache.clear()


@pytest.fixture
def plugin(monkeypatch):
    monkeypatch.setenv(fliks.ENABLED, "1")
    monkeypatch.setenv(fliks.PLUGIN, "1")
    monkeypatch.setenv(fliks.URL, "http://fliks:4848")
    monkeypatch.setenv(fliks.API_KEY, KEY)
    monkeypatch.setattr(
        fliks, "media_details", lambda media_id: {"id": media_id, "folderName": None}
    )
    rescans = []
    monkeypatch.setattr(
        fliks, "schedule_rescan", lambda media_id, delay=None: rescans.append(media_id)
    )
    return rescans


@pytest.fixture
def sites(monkeypatch):
    """TMDB and the site search answer from memory; returns the search calls."""
    searched = []
    monkeypatch.setattr(tmdb, "configured", lambda: True)
    monkeypatch.setattr(
        tmdb,
        "identity_details",
        lambda kind, tmdb_id: dict(MOVIE if kind == "movie" else SERIES),
    )

    def candidates(identity):
        searched.append(identity["tmdb_id"])
        return [dict(hit) for hit in HITS]

    monkeypatch.setattr(seerr_processing, "candidates", candidates)
    # MegaKino first, as the pipeline prefers it for movies.
    monkeypatch.setattr(
        seerr_matching, "rank_candidates", lambda identity, hits: hits[::-1]
    )
    monkeypatch.setattr(
        seerr_matching, "assess_candidate", lambda identity, hit: {"eligible": True}
    )
    return searched


def grab_movie(**overrides):
    data = {
        "media_id": 70,
        "media_type": "movie",
        "tmdb_id": 157336,
        "title": "Interstellar",
        "method": "auto",
    }
    data.update(overrides)
    return fliks_plugin.grab(data)


def request_of(ref):
    return seerr.get_request(
        request_id=fliks_plugin.REQUEST_OFFSET + fliks_plugin.transfer_id(ref)
    )


def set_state(ref, status, queue_status=None, **queue):
    request = request_of(ref)
    with db.session() as conn:
        conn.execute(
            "UPDATE seerr_requests SET status=? WHERE request_id=?",
            (status, request["request_id"]),
        )
        fields = dict(queue, **({"status": queue_status} if queue_status else {}))
        if fields:
            conn.execute(
                "UPDATE download_queue SET "
                + ",".join(f"{k}=?" for k in fields)
                + " WHERE id=?",
                (*fields.values(), request["queue_id"]),
            )


def only(transfers):
    assert len(transfers) == 1
    return transfers[0]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def test_search_lists_the_sources_best_first(plugin, sites):
    results = fliks_plugin.search("movie", "157336")
    assert [r["site"] for r in results] == ["megakino", "filmpalast"]
    assert results[0]["title"] == "Interstellar (2014) [MegaKino]"
    assert results[0]["rank"] > results[1]["rank"]
    assert all(r["eligible"] for r in results)


def test_search_is_cached_for_every_season(plugin, sites):
    fliks_plugin.search("series", 1405, 1)
    results = fliks_plugin.search("series", 1405, 2)
    assert sites == [1405]
    assert results[0]["title"].startswith("Dexter (2006) S02 [")


def test_a_season_tmdb_does_not_know_finds_nothing(plugin, sites):
    assert fliks_plugin.search("series", 1405, 9) == []


@pytest.mark.parametrize(
    "args",
    [
        ("book", 1, None),
        ("movie", "abc", None),
        ("movie", True, None),
        ("series", 1, -1),
    ],
)
def test_search_refuses_bad_input(plugin, sites, args):
    with pytest.raises(fliks_plugin.PluginError):
        fliks_plugin.search(*args)


def test_search_needs_tmdb(plugin, sites, monkeypatch):
    monkeypatch.setattr(tmdb, "configured", lambda: False)
    with pytest.raises(fliks_plugin.PluginError, match="TMDB"):
        fliks_plugin.search("movie", 157336)


# ---------------------------------------------------------------------------
# Grab
# ---------------------------------------------------------------------------
def test_grab_queues_a_pipeline_request(plugin, monkeypatch):
    monkeypatch.setattr(
        fliks,
        "media_details",
        lambda media_id: {"id": media_id, "folderName": "Interstellar (2014)"},
    )
    ref = grab_movie()
    assert ref == "h0melab-1"
    request = request_of(ref)
    assert request["payload"]["source"] == "fliks"
    assert request["payload"]["fliks_media_id"] == 70
    assert request["payload"]["seasons"] == []
    with db.session() as conn:
        queue = conn.execute(
            "SELECT source, request_key FROM download_queue WHERE id=?",
            (request["queue_id"],),
        ).fetchone()
        folder = conn.execute(
            "SELECT folder, own_folder FROM seerr_media WHERE tmdb_id=157336"
        ).fetchone()
    assert queue["source"] == "seerr"
    assert queue["request_key"] == "fliks-plugin:h0melab-1"
    assert tuple(folder) == ("Interstellar (2014)", 1)


def test_a_title_is_not_grabbed_twice(plugin):
    grab_movie()
    with pytest.raises(fliks_plugin.InFlight):
        grab_movie()


def test_each_season_is_its_own_transfer(plugin):
    series = {"media_id": 80, "media_type": "series", "tmdb_id": 1405}
    first = fliks_plugin.grab({**series, "season": 1})
    second = fliks_plugin.grab({**series, "season": 2})
    assert first != second
    assert request_of(second)["payload"]["seasons"] == [2]
    with pytest.raises(fliks_plugin.InFlight):
        fliks_plugin.grab({**series, "season": 1})


def test_a_finished_title_may_be_grabbed_again(plugin):
    ref = grab_movie()
    set_state(ref, "failed", "failed")
    assert grab_movie() != ref


@pytest.mark.parametrize(
    "overrides",
    [
        {"media_id": None},
        {"media_type": "book"},
        {"tmdb_id": "x"},
        {"media_type": "series"},
    ],
)
def test_grab_refuses_bad_input(plugin, overrides):
    with pytest.raises(fliks_plugin.PluginError):
        grab_movie(**overrides)


def test_a_release_picked_in_fliks_is_preferred(plugin, sites):
    fliks_plugin.search("movie", 157336)
    ref = grab_movie(method="manual", url=HITS[0]["url"])
    request = request_of(ref)
    assert request["selected_url"] == HITS[0]["url"]
    assert request["review_reason"] == "Chosen in Fliks"
    assert [h["url"] for h in request["candidates"]] == [HITS[0]["url"]]


def test_an_automatic_grab_keeps_the_ranking(plugin, sites):
    fliks_plugin.search("movie", 157336)
    ref = grab_movie(url=HITS[0]["url"])
    assert not request_of(ref)["selected_url"]


def test_grab_without_the_fliks_folder_still_queues(plugin, monkeypatch):
    def unreachable(media_id):
        raise fliks.FliksError("Fliks is not reachable")

    monkeypatch.setattr(fliks, "media_details", unreachable)
    ref = grab_movie()
    assert request_of(ref)["payload"]["fliks_folder"] is None


# ---------------------------------------------------------------------------
# Transfers
# ---------------------------------------------------------------------------
def test_new_transfer_is_queued(plugin):
    ref = grab_movie()
    entry = only(fliks_plugin.transfers())
    assert entry["ref"] == ref
    assert entry["media_id"] == 70
    assert entry["media_type"] == "movie"
    assert entry["state"] == "queued"
    assert entry["progress"] == 0.0
    assert entry["title"] == "Interstellar"


def test_running_transfer_reports_progress(plugin):
    ref = grab_movie()
    set_state(ref, "downloading", "running", current_bytes=250, total_bytes=1000)
    entry = only(fliks_plugin.transfers())
    assert entry["state"] == "active"
    assert entry["progress"] == 0.25
    assert entry["size_bytes"] == 1000


def test_a_running_file_reports_its_live_progress(plugin, monkeypatch):
    """Without byte counts, the file being written counts with the worker's percent."""
    from h0melab.models.common import common

    ref = grab_movie()
    set_state(ref, "downloading", "running")
    queue_id = fliks_plugin._queue_id(ref)
    live = {"active": True, "queue_id": queue_id, "percent": 60.0}
    monkeypatch.setattr(common, "get_ffmpeg_progress", lambda: dict(live))
    assert only(fliks_plugin.transfers())["progress"] == 0.6

    with db.session() as conn:
        conn.execute(
            "UPDATE download_queue SET total_episodes=4,current_episode=2 WHERE id=?",
            (queue_id,),
        )
    live["percent"] = 50.0
    assert only(fliks_plugin.transfers())["progress"] == 0.625

    live["queue_id"] = queue_id + 1  # another item's file does not count
    assert only(fliks_plugin.transfers())["progress"] == 0.5


@pytest.mark.parametrize(
    "status,queue_status,state",
    [
        ("manual_review", None, "paused"),
        ("cancelled", "cancelled", "failed"),
        ("failed", "failed", "failed"),
    ],
)
def test_transfer_states(plugin, status, queue_status, state):
    ref = grab_movie()
    set_state(ref, status, queue_status)
    entry = only(fliks_plugin.transfers())
    assert entry["state"] == state
    if state != "paused":
        assert entry["error"]


def test_finished_download_waits_for_fliks_to_hold_the_file(plugin, monkeypatch):
    ref = grab_movie()
    set_state(ref, "completed", "completed")
    monkeypatch.setattr(fliks, "media_details", lambda media_id: {"files": []})
    entry = only(fliks_plugin.transfers())
    assert entry["state"] == "importing"
    assert entry["progress"] == 1.0
    assert plugin == [70]

    monkeypatch.setattr(fliks, "media_details", lambda media_id: {"files": [{"id": 1}]})
    with db.session() as conn:
        conn.execute("UPDATE fliks_transfers SET import_checked=0")
    assert only(fliks_plugin.transfers())["state"] == "imported"
    # Once settled, Fliks is not asked again and no second rescan is started.
    monkeypatch.setattr(fliks, "media_details", None)
    assert only(fliks_plugin.transfers())["state"] == "imported"
    assert plugin == [70]


def test_season_import_needs_every_downloaded_episode(plugin, monkeypatch):
    ref = fliks_plugin.grab(
        {"media_id": 80, "media_type": "series", "tmdb_id": 1405, "season": 1}
    )
    set_state(ref, "completed", "completed")
    with db.session() as conn:
        for episode in (1, 2):
            conn.execute(
                "INSERT INTO seerr_files VALUES ('tv',1405,1,?,?,1,1)",
                (episode, f"/tv/Dexter S01E0{episode}.mkv"),
            )

    def details(have):
        episodes = [{"episodeNumber": n, "hasFile": n in have} for n in (1, 2, 3)]
        return lambda media_id: {
            "seasons": [
                {
                    "seasonNumber": 2,
                    "episodes": [{"episodeNumber": 1, "hasFile": True}],
                },
                {"seasonNumber": 1, "episodes": episodes},
            ]
        }

    monkeypatch.setattr(fliks, "media_details", details({1}))
    assert only(fliks_plugin.transfers())["state"] == "importing"
    monkeypatch.setattr(fliks, "media_details", details({1, 2}))
    with db.session() as conn:
        conn.execute("UPDATE fliks_transfers SET import_checked=0")
    assert only(fliks_plugin.transfers())["state"] == "imported"


def test_import_fails_when_fliks_never_sees_the_files(plugin, monkeypatch):
    ref = grab_movie()
    set_state(ref, "completed", "completed")
    monkeypatch.setattr(fliks, "media_details", lambda media_id: {"files": []})
    fliks_plugin.transfers()
    with db.session() as conn:
        conn.execute(
            "UPDATE fliks_transfers SET import_checked=0, import_since=?",
            (time.time() - fliks_plugin.IMPORT_TIMEOUT_SECONDS - 1,),
        )
    entry = only(fliks_plugin.transfers())
    assert entry["state"] == "import-failed"
    assert "Fliks" in entry["error"]

    fliks_plugin.retry_import(ref)
    assert only(fliks_plugin.transfers())["state"] == "importing"
    assert plugin == [70, 70]


def test_unreachable_fliks_keeps_the_transfer_importing(plugin, monkeypatch):
    ref = grab_movie()
    set_state(ref, "completed", "completed")

    def unreachable(media_id):
        raise fliks.FliksError("Fliks is not reachable")

    monkeypatch.setattr(fliks, "media_details", unreachable)
    assert only(fliks_plugin.transfers())["state"] == "importing"


def test_announced_old_transfers_leave_the_list(plugin):
    ref = grab_movie()
    set_state(ref, "failed", "failed")
    with db.session() as conn:
        conn.execute(
            "UPDATE fliks_transfers SET created=?",
            (time.time() - fliks_plugin.KEEP_FINISHED_SECONDS - 1,),
        )
    assert only(fliks_plugin.transfers())["announced"] is None
    fliks_plugin.announced(ref, "failed")
    assert fliks_plugin.transfers() == []


def test_announced_needs_a_final_state_and_a_known_ref(plugin):
    ref = grab_movie()
    with pytest.raises(fliks_plugin.PluginError):
        fliks_plugin.announced(ref, "active")
    with pytest.raises(fliks_plugin.UnknownTransfer):
        fliks_plugin.announced("h0melab-99", "failed")
    with pytest.raises(fliks_plugin.UnknownTransfer):
        fliks_plugin.announced("other-1", "failed")


def test_remove_cancels_the_download(plugin):
    ref = grab_movie()
    fliks_plugin.remove(ref)
    assert only(fliks_plugin.transfers())["state"] == "failed"


def test_pause_and_resume(plugin):
    ref = grab_movie()
    fliks_plugin.pause(ref)
    assert only(fliks_plugin.transfers())["state"] == "paused"
    fliks_plugin.resume(ref)
    assert only(fliks_plugin.transfers())["state"] == "queued"


# ---------------------------------------------------------------------------
# Settings and connection
# ---------------------------------------------------------------------------
def test_plugin_mode_is_a_setting():
    updates = {}
    fliks.collect_settings({"plugin": True}, updates)
    assert updates == {fliks.PLUGIN: "1"}
    from h0melab.web.settings_store import SettingsError

    with pytest.raises(SettingsError):
        fliks.collect_settings({"plugin": "yes"}, {})


def test_plugin_needs_the_integration_enabled(plugin, monkeypatch):
    assert fliks_plugin.enabled()
    monkeypatch.setenv(fliks.ENABLED, "0")
    assert not fliks_plugin.enabled()


def test_connection_test_in_plugin_mode_checks_media_read(plugin, monkeypatch):
    sent = []
    codes = [200, 404, 404]

    class Response:
        def __init__(self, code):
            self.status_code = code

        def json(self):
            return {"version": "7.6.0"}

    def fake_request(method, url, **kwargs):
        sent.append((method, url))
        return Response(codes.pop(0))

    monkeypatch.setattr(fliks.niquests, "request", fake_request)
    assert fliks.test_connection() == "7.6.0"
    assert sent[1] == ("GET", "http://fliks:4848/api/media/2147483647")


def test_media_details_needs_media_read(plugin, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv(fliks.URL, "http://fliks:4848")
    monkeypatch.setenv(fliks.API_KEY, KEY)

    class Response:
        status_code = 403

    monkeypatch.setattr(
        fliks.niquests, "request", lambda method, url, **kwargs: Response()
    )
    with pytest.raises(fliks.FliksError, match="media.read"):
        fliks.media_details(70)


# ---------------------------------------------------------------------------
# HTTP endpoints
# ---------------------------------------------------------------------------
BASE = "/api/integrations/fliks/plugin"


def test_endpoints_need_plugin_mode(client, plugin, monkeypatch):
    monkeypatch.setenv(fliks.PLUGIN, "0")
    assert client.get(f"{BASE}/transfers").status_code == 409


def test_endpoints_need_a_full_access_key(auth_client, plugin, api_key):
    raw, _ = api_key(scope="write")
    response = auth_client.get(f"{BASE}/transfers", headers={"X-API-Key": raw})
    assert response.status_code == 403
    raw, _ = api_key(scope="admin")
    response = auth_client.get(f"{BASE}/transfers", headers={"X-API-Key": raw})
    assert response.status_code == 200
    assert response.get_json() == {"transfers": []}


def test_endpoints_refuse_anonymous_calls(auth_client, plugin):
    assert auth_client.get(f"{BASE}/transfers").status_code in (401, 302)


def test_search_and_grab_over_http(client, plugin, sites):
    response = client.get(f"{BASE}/search?media_type=movie&tmdb_id=157336")
    assert response.status_code == 200
    assert response.get_json()["results"][0]["site"] == "megakino"

    body = {"media_id": 70, "media_type": "movie", "tmdb_id": 157336}
    response = client.post(f"{BASE}/grab", json=body)
    assert response.status_code == 201
    assert response.get_json() == {"ref": "h0melab-1"}

    response = client.post(f"{BASE}/grab", json=body)
    assert response.status_code == 409
    assert response.get_json()["error"]["key"].endswith(".already_in_flight")


def test_bad_requests_over_http(client, plugin, sites):
    assert client.get(f"{BASE}/search?media_type=book&tmdb_id=1").status_code == 400
    assert client.post(f"{BASE}/grab", json=[]).status_code == 400
    assert client.post(f"{BASE}/transfers/h0melab-5/remove").status_code == 404
    assert client.post(f"{BASE}/transfers/h0melab-5/explode").status_code == 404
    response = client.post(f"{BASE}/transfers/h0melab-5/announced", json={"state": "x"})
    assert response.status_code == 400


def test_queue_actions_over_http(client, plugin):
    ref = grab_movie()
    assert client.post(f"{BASE}/transfers/{ref}/pause").status_code == 200
    assert client.post(f"{BASE}/transfers/{ref}/resume").status_code == 200
    assert client.post(f"{BASE}/transfers/{ref}/remove").status_code == 200
    response = client.post(
        f"{BASE}/transfers/{ref}/announced", json={"state": "failed"}
    )
    assert response.status_code == 200
    assert (
        client.get(f"{BASE}/transfers").get_json()["transfers"][0]["announced"]
        == "failed"
    )
