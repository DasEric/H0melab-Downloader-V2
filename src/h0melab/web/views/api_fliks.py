"""Fliks integration (admin only).

Status, connection test and an immediate poll for the settings page, and the
endpoints the H0melab plugin inside Fliks calls with a downloader API key.
"""

from flask import jsonify, request

from ...logger import get_logger
from .. import (
    fliks,
    fliks_catalog,
    fliks_plugin,
    fliks_renumber,
    seerr_processing,
    tmdb,
)

logger = get_logger(__name__)

PLUGIN = "/integrations/fliks/plugin"
ACTIONS = {
    "remove": fliks_plugin.remove,
    "pause": fliks_plugin.pause,
    "resume": fliks_plugin.resume,
    "retry-import": fliks_plugin.retry_import,
}


def register(bp):
    bp.add_url_rule("/integrations/fliks/status", view_func=fliks_status)
    bp.add_url_rule("/integrations/fliks/test", view_func=fliks_test, methods=["POST"])
    bp.add_url_rule("/integrations/fliks/sync", view_func=fliks_sync, methods=["POST"])
    bp.add_url_rule("/integrations/fliks/renumber", view_func=fliks_renumber_series)
    bp.add_url_rule(
        "/integrations/fliks/renumber/<int:media_id>",
        view_func=fliks_renumber_plan,
        methods=["GET"],
    )
    bp.add_url_rule(
        "/integrations/fliks/renumber/<int:media_id>",
        endpoint="fliks_renumber_apply",
        view_func=fliks_renumber_apply,
        methods=["POST"],
    )
    bp.add_url_rule(f"{PLUGIN}/search", view_func=fliks_plugin_search)
    bp.add_url_rule(f"{PLUGIN}/tmdb", view_func=fliks_plugin_tmdb)
    bp.add_url_rule(f"{PLUGIN}/grab", view_func=fliks_plugin_grab, methods=["POST"])
    bp.add_url_rule(f"{PLUGIN}/transfers", view_func=fliks_plugin_transfers)
    bp.add_url_rule(
        f"{PLUGIN}/transfers/<ref>/announced",
        view_func=fliks_plugin_announced,
        methods=["POST"],
    )
    bp.add_url_rule(
        f"{PLUGIN}/transfers/<ref>/<action>",
        view_func=fliks_plugin_action,
        methods=["POST"],
    )


# Fliks repeats a call answered 429 or 503 by itself. Fliks 7.8.0 loses count when
# such a repeat is cut off (the next letter typed, its 3 s search limit) and then
# holds back every later call to the downloader until Fliks is restarted. 425 (Too
# Early) is an error Fliks neither repeats nor counts as an outage.
RETRY_LATER = 425


def _plugin_off():
    if not fliks_plugin.enabled():
        return jsonify(
            error="The Fliks plugin is not enabled in the downloader settings"
        ), 409
    return None


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def fliks_plugin_search():
    off = _plugin_off()
    if off:
        return off
    args = request.args
    try:
        results = fliks_plugin.search(
            args.get("media_type"), args.get("tmdb_id"), args.get("season")
        )
    except fliks_plugin.PluginError as exc:
        return jsonify(error=str(exc)), 400
    except fliks_plugin.SearchRunning as exc:
        logger.warning("Fliks plugin search is slow: %s", exc)
        return jsonify(error=str(exc)), RETRY_LATER
    except seerr_processing.ProviderSearchUnavailable as exc:
        # One site is down or refuses: no fault of the downloader, and after a 502
        # Fliks holds back its searches for other titles too.
        logger.warning("Fliks plugin search is incomplete: %s", exc)
        return jsonify(error=str(exc)), RETRY_LATER
    except Exception:
        logger.exception("Fliks plugin search failed")
        return jsonify(error="Search failed"), 502
    return jsonify(results=results)


def fliks_plugin_tmdb():
    """TMDB for the plugin's metadata provider; searches and lists only what the sites have."""
    off = _plugin_off()
    if off:
        return off
    params = {k: v for k, v in request.args.items() if k != "path"}
    try:
        status, body, _retry = fliks_catalog.relay(request.args.get("path"), params)
    except fliks_catalog.RelayError as exc:
        return jsonify(error=str(exc)), 400
    except (fliks_catalog.Incomplete, tmdb.TMDBError) as exc:
        return jsonify(status_message=str(exc)), RETRY_LATER
    except Exception:
        logger.exception("Fliks TMDB relay failed")
        return jsonify(status_message="Relay failed"), 502
    response = jsonify(body if body is not None else {})
    if status in (429, 503):
        status = RETRY_LATER
    response.status_code = status if 200 <= status < 600 else 502
    return response


def fliks_plugin_grab():
    off = _plugin_off()
    if off:
        return off
    try:
        ref = fliks_plugin.grab(_body())
    except fliks_plugin.InFlight as exc:
        # Fliks' sweep reads this key as "another grab is under way".
        return jsonify(
            error={"key": "download.grab.errors.already_in_flight", "message": str(exc)}
        ), 409
    except fliks_plugin.PluginError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ref=ref), 201


def fliks_plugin_transfers():
    off = _plugin_off()
    if off:
        return off
    return jsonify(transfers=fliks_plugin.transfers())


def fliks_plugin_announced(ref):
    off = _plugin_off()
    if off:
        return off
    try:
        fliks_plugin.announced(ref, _body().get("state"))
    except fliks_plugin.PluginError as exc:
        return jsonify(error=str(exc)), 404 if isinstance(
            exc, fliks_plugin.UnknownTransfer
        ) else 400
    return jsonify(ok=True)


def fliks_plugin_action(ref, action):
    off = _plugin_off()
    if off:
        return off
    handler = ACTIONS.get(action)
    if handler is None:
        return jsonify(error="Unknown action"), 404
    try:
        handler(ref)
    except fliks_plugin.PluginError as exc:
        return jsonify(error=str(exc)), 404 if isinstance(
            exc, fliks_plugin.UnknownTransfer
        ) else 400
    return jsonify(ok=True)


def fliks_status():
    from .. import media_targets, tmdb

    return jsonify(
        **fliks.status(),
        tmdb_configured=tmdb.configured(),
        targets_configured=media_targets.read()["enabled"],
    )


def fliks_test():
    try:
        version = fliks.test_connection()
    except fliks.FliksError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    return jsonify(ok=True, version=version)


def fliks_sync():
    if not fliks.enabled():
        return jsonify(error="Fliks integration is disabled"), 400
    try:
        added = fliks.sync_once()
    except fliks.FliksError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    return jsonify(ok=True, added=added)


# ---------------------------------------------------------------------------
# Renaming older files to Fliks' (TMDB's) episode numbers
# ---------------------------------------------------------------------------
def _renumber(call):
    if not fliks.enabled():
        return jsonify(error="Fliks integration is disabled"), 400
    try:
        return jsonify(call())
    except fliks.FliksError as exc:
        return jsonify(error=str(exc)), 502
    except tmdb.TMDBError as exc:
        return jsonify(error=f"TMDB: {exc}"), 502
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


def fliks_renumber_series():
    return _renumber(lambda: {"series": fliks.library_series()})


def fliks_renumber_plan(media_id):
    return _renumber(lambda: fliks_renumber.plan(media_id))


def fliks_renumber_apply(media_id):
    token = _body().get("token")
    if not isinstance(token, str) or not token:
        return jsonify(error="Confirm a preview first"), 400
    return _renumber(lambda: fliks_renumber.apply(media_id, token))
