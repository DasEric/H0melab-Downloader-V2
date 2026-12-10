"""Fliks integration: status, connection test and an immediate poll (admin only)."""

from flask import jsonify

from .. import fliks


def register(bp):
    bp.add_url_rule("/integrations/fliks/status", view_func=fliks_status)
    bp.add_url_rule("/integrations/fliks/test", view_func=fliks_test, methods=["POST"])
    bp.add_url_rule("/integrations/fliks/sync", view_func=fliks_sync, methods=["POST"])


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
