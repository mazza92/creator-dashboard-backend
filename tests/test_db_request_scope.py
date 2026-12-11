"""Connections a request opens and forgets are closed when the request ends; other threads' are left alone."""
import threading
from unittest import mock

from flask import Flask

from services import db_request_scope as scope


class FakeConn:
    def __init__(self):
        self.closed = 0

    def rollback(self):
        pass

    def close(self):
        self.closed = 1


def _app():
    app = Flask(__name__)

    @app.teardown_request
    def _td(_exc=None):
        scope.close_leftovers()

    return app


def test_leaked_connection_is_closed_at_request_end():
    app = _app()
    leaked, closed_ok = FakeConn(), FakeConn()
    with app.test_request_context("/x"):
        scope._remember(leaked)
        scope._remember(closed_ok)
        closed_ok.close()
        app.do_teardown_request()
    assert leaked.closed == 1


def test_other_threads_connections_are_not_closed():
    app = _app()
    from_thread = FakeConn()
    with app.test_request_context("/x"):
        scope._remember(FakeConn())
        conns = scope._conns()
        t = threading.Thread(target=lambda: conns.append((-1, from_thread)))
        t.start(); t.join()
        app.do_teardown_request()
    assert from_thread.closed == 0


def test_outside_a_request_nothing_is_tracked():
    scope._remember(FakeConn())  # no request context: must not raise


def test_install_wraps_psycopg2_connect_once():
    app = _app()
    with mock.patch.object(scope, "_installed", False), \
            mock.patch("psycopg2.connect", side_effect=lambda *a, **k: FakeConn()) as fake:
        scope.install(app)
        import psycopg2
        with app.test_request_context("/x"):
            conn = psycopg2.connect("postgres://x")
            app.do_teardown_request()
        assert conn.closed == 1
        psycopg2.connect = fake  # restore the patched object for mock cleanup


def test_nested_request_does_not_close_the_outer_requests_connection():
    """Dec 11: pitch draft calls generate-pr-package through a nested request context; the nested teardown
    closed the outer connection ('connection already closed', every pitch draft 500)."""
    app = _app()
    outer, inner = FakeConn(), FakeConn()
    with app.test_request_context("/outer"):
        scope._remember(outer)
        with app.test_request_context("/inner"):
            scope._remember(inner)
            app.do_teardown_request()
        assert inner.closed == 1
        assert outer.closed == 0
        app.do_teardown_request()
    assert outer.closed == 1
