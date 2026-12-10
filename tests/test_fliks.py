import json

import pytest

from h0melab.web import db, fliks, seerr, seerr_processing
from h0melab.web.settings_store import SettingsError

KEY = "fka_" + "a" * 64


def row(**overrides):
    data = {
        "id": 7,
        "mediaType": "movie",
        "kind": "add",
        "tmdbId": 157336,
        "title": "Interstellar",
        "status": "approved",
        "seasons": None,
        "user": {"id": 2, "username": "eric", "avatar": None},
    }
    data.update(overrides)
    return data


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv(fliks.ENABLED, "1")
    monkeypatch.setenv(fliks.URL, "http://fliks:4848")
    monkeypatch.setenv(fliks.API_KEY, KEY)


def serve(monkeypatch, rows, calls=None):
    def fake_get(path, **params):
        if calls is not None:
            calls.append((path, params))
        assert path == "/api/requests"
        assert params["status"] == "approved"
        start = (params["page"] - 1) * params["limit"]
        return {"data": rows[start : start + params["limit"]], "total": len(rows)}

    monkeypatch.setattr(fliks, "_get", fake_get)


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------
def test_movie_request_becomes_pipeline_payload():
    payload = fliks.to_payload(row())
    assert payload["source"] == "fliks"
    assert payload["media_type"] == "movie"
    assert payload["tmdb_id"] == 157336
    assert payload["seasons"] == []
    assert payload["request_id"] == fliks.ID_OFFSET + 7
    assert payload["request_key"] == "fliks:7"
    assert payload["requested_by"] == "eric"


def test_series_request_keeps_its_seasons():
    payload = fliks.to_payload(row(mediaType="series", tmdbId=1405, seasons=[2, 1, 2]))
    assert payload["media_type"] == "tv"
    assert payload["seasons"] == [1, 2]


@pytest.mark.parametrize("seasons", [None, []])
def test_whole_series_request_asks_for_the_seasons(seasons):
    asked = []

    def resolve(tmdb_id):
        asked.append(tmdb_id)
        return [1, 2, 3]

    payload = fliks.to_payload(
        row(mediaType="series", tmdbId=1405, seasons=seasons), resolve
    )
    assert asked == [1405]
    assert payload["seasons"] == [1, 2, 3]


def test_whole_series_seasons_skip_specials_and_empty_seasons(monkeypatch):
    from h0melab.web import tmdb

    monkeypatch.setattr(tmdb, "configured", lambda: True)
    monkeypatch.setattr(
        tmdb,
        "identity_details",
        lambda kind, tmdb_id: {
            "seasons": [
                {"season_number": 0, "episode_count": 4},
                {"season_number": 1, "episode_count": 10},
                {"season_number": 2, "episode_count": 8},
                {"season_number": 3, "episode_count": 0},
            ]
        },
    )
    assert fliks._whole_series_seasons(1405) == [1, 2]


@pytest.mark.parametrize(
    "overrides",
    [
        {"mediaType": "book"},
        {"mediaType": "album"},
        {"kind": "delete"},
        {"id": None},
        {"id": True},
    ],
)
def test_requests_the_downloader_cannot_serve_are_skipped(overrides):
    assert fliks.to_payload(row(**overrides)) is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"tmdbId": None},
        {"tmdbId": "157336"},
        {"mediaType": "series", "seasons": ["1"]},
        {"mediaType": "series", "seasons": [-1]},
        {"mediaType": "series", "seasons": "1,2"},
    ],
)
def test_invalid_requests_are_refused(overrides):
    with pytest.raises(ValueError):
        fliks.to_payload(row(**overrides), lambda _tmdb_id: [1])


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def test_settings_are_validated():
    updates = {}
    fliks.collect_settings(
        {"enabled": True, "url": "http://fliks:4848/", "api_key": KEY, "interval": 60},
        updates,
    )
    assert updates == {
        fliks.ENABLED: "1",
        fliks.URL: "http://fliks:4848",
        fliks.API_KEY: KEY,
        fliks.INTERVAL: "60",
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"url": "ftp://fliks"},
        {"url": "http://user:pw@fliks"},
        {"api_key": "not-a-key"},
        {"interval": 5},
        {"interval": True},
        {"enabled": "yes"},
        {"enabled": True},
        {"enabled": True, "url": "http://fliks:4848"},
    ],
)
def test_bad_settings_are_refused(payload):
    with pytest.raises(SettingsError):
        fliks.collect_settings(payload, {})


def test_settings_never_expose_the_key(configured):
    data = fliks.settings()
    assert data["key_set"] is True
    assert KEY not in json.dumps(data)


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------
def test_poll_queues_new_requests_once(configured, monkeypatch):
    serve(monkeypatch, [row(), row(id=8, mediaType="series", tmdbId=1405, seasons=[1])])
    assert fliks.sync_once() == 2
    assert fliks.sync_once() == 0

    with db.session() as conn:
        queue = conn.execute(
            "SELECT title, source, request_key FROM download_queue ORDER BY id"
        ).fetchall()
        requests = conn.execute(
            "SELECT request_id, payload FROM seerr_requests ORDER BY request_id"
        ).fetchall()
    assert [tuple(r) for r in queue] == [
        ("Interstellar", "seerr", "fliks:7"),
        ("Interstellar", "seerr", "fliks:8"),
    ]
    assert [r["request_id"] for r in requests] == [
        fliks.ID_OFFSET + 7,
        fliks.ID_OFFSET + 8,
    ]
    assert json.loads(requests[1]["payload"])["seasons"] == [1]


def test_fliks_ids_never_collide_with_seerr_ids(configured, monkeypatch):
    seerr.accept(
        seerr.parse_payload(
            {
                "notification_type": "MEDIA_APPROVED",
                "media_type": "movie",
                "media_tmdbid": "603",
                "request_id": "7",
                "subject": "The Matrix",
            }
        )
    )
    serve(monkeypatch, [row(id=7)])
    assert fliks.sync_once() == 1
    with db.session() as conn:
        keys = [
            r[0]
            for r in conn.execute("SELECT request_key FROM download_queue ORDER BY id")
        ]
    assert keys == ["seerr:7", "fliks:7"]


def test_poll_reads_every_page(configured, monkeypatch):
    monkeypatch.setattr(fliks, "PAGE_SIZE", 2)
    calls = []
    serve(monkeypatch, [row(id=i, tmdbId=100 + i) for i in range(1, 6)], calls)
    assert fliks.sync_once() == 5
    assert [params["page"] for _path, params in calls] == [1, 2, 3]


def test_a_broken_request_does_not_block_the_others(configured, monkeypatch):
    serve(monkeypatch, [row(id=1, tmdbId=None), row(id=2)])
    assert fliks.sync_once() == 1


def test_whole_series_is_not_resolved_again_once_queued(configured, monkeypatch):
    asked = []

    def resolve(tmdb_id):
        asked.append(tmdb_id)
        return [1]

    monkeypatch.setattr(fliks, "_whole_series_seasons", resolve)
    serve(monkeypatch, [row(mediaType="series", tmdbId=1405, seasons=None)])
    fliks.sync_once()
    fliks.sync_once()
    assert asked == [1405]


def test_failed_poll_is_reported(configured, monkeypatch):
    def unreachable(path, **params):
        raise fliks.FliksError("Fliks is not reachable")

    monkeypatch.setattr(fliks, "_get", unreachable)
    with pytest.raises(fliks.FliksError):
        fliks.sync_once()
    assert fliks.status()["last_error"] == "Fliks is not reachable"


def test_api_key_goes_in_the_header(configured, monkeypatch):
    sent = {}

    class Response:
        status_code = 200

        def json(self):
            return {"data": [], "total": 0}

    def fake_get(url, **kwargs):
        sent.update(url=url, **kwargs)
        return Response()

    monkeypatch.setattr(fliks.niquests, "get", fake_get)
    assert fliks.approved_requests() == []
    assert sent["url"] == "http://fliks:4848/api/requests"
    assert sent["headers"]["X-Api-Key"] == KEY
    assert KEY not in sent["url"]


@pytest.mark.parametrize(
    "code,message", [(401, "API key"), (403, "requests.manage"), (500, "500")]
)
def test_http_errors_are_explained(configured, monkeypatch, code, message):
    class Response:
        status_code = code

    monkeypatch.setattr(fliks.niquests, "get", lambda url, **kwargs: Response())
    with pytest.raises(fliks.FliksError, match=message):
        fliks.approved_requests()


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
def test_fliks_request_runs_without_seerr_enabled(configured, monkeypatch):
    serve(monkeypatch, [row()])
    fliks.sync_once()
    with db.session() as conn:
        qid = conn.execute("SELECT id FROM download_queue").fetchone()[0]
    reviews, looked_up = [], []
    monkeypatch.setattr(
        seerr_processing,
        "review",
        lambda item, message, *a, **k: reviews.append(message),
    )
    monkeypatch.setattr(seerr_processing, "retry_later", lambda *a, **k: False)
    monkeypatch.setattr(seerr, "notify", lambda *args: None)

    def lookup(*args, **kwargs):
        looked_up.append(args)
        raise seerr_processing.tmdb.TMDBError("stop here")

    monkeypatch.setattr(seerr_processing.tmdb, "identity_details", lookup)
    seerr_processing.prepare(db.get_queue_item(qid))
    assert looked_up == [("movie", 157336, None)]
    assert not any("disabled" in message for message in reviews)


def test_disabled_fliks_holds_its_requests(configured, monkeypatch):
    serve(monkeypatch, [row()])
    fliks.sync_once()
    monkeypatch.setenv(fliks.ENABLED, "0")
    with db.session() as conn:
        qid = conn.execute("SELECT id FROM download_queue").fetchone()[0]
    reviews = []
    monkeypatch.setattr(
        seerr_processing, "review", lambda item, message: reviews.append(message)
    )
    seerr_processing.prepare(db.get_queue_item(qid))
    assert reviews == ["Fliks integration is disabled; enable it before retrying"]
