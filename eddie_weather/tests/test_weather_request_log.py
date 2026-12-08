"""The request log: a start and an end line for every request of the app (2026-12-08)."""

import logging

from flask import Blueprint, Flask, Response

from eddie_weather import request_log


def _app():
    app = Flask(__name__)
    watched = Blueprint("watched", __name__)
    request_log.install(watched)
    app.register_blueprint(watched)
    other = Blueprint("other", __name__)

    @other.route("/other/<name>")
    def other_route(name):
        return Response("x" * 2_000_000)

    @other.route("/broken")
    def broken():
        raise RuntimeError("boom")

    app.register_blueprint(other)
    return app


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _capture(call):
    handler = _Lines()
    request_log.log.addHandler(handler)
    try:
        return call(), handler.lines
    finally:
        request_log.log.removeHandler(handler)


def test_every_request_of_the_app_gets_a_start_and_an_end_line():
    response, lines = _capture(lambda: _app().test_client().get("/other/czml?date=2021-07-14&aoi=a"))
    assert response.status_code == 200 and len(response.data) == 2_000_000
    assert len(lines) == 2
    start, end = lines
    assert start.startswith("REQ> ") and start.endswith("GET /other/czml?date=2021-07-14&aoi=a")
    ident = start.split()[1]
    assert end.startswith(f"REQ< {ident} pid=") and " 200 " in end and "2.00MB GET /other/czml?" in end


def test_a_failing_request_still_fails_as_before_and_leaves_a_start_line():
    app = _app()
    app.config["PROPAGATE_EXCEPTIONS"] = False
    response, lines = _capture(lambda: app.test_client().get("/broken"))
    assert response.status_code == 500
    assert lines[0].startswith("REQ> ") and lines[0].endswith("GET /broken")
