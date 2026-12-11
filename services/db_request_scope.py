"""Close every DB connection a request opened and forgot to close (Dec 2026).

Each request (crons included) opens its own psycopg2 connection to the Supabase pooler, and not every path
closes it. On serverless instances a leaked connection stays open until the instance is frozen or recycled, so
when several crons fire on the same minute the pooler hit its 200-client limit (EMAXCONN, Dec 11 13:30).

`install(app)` wraps `psycopg2.connect` so connections opened inside a request are remembered, and closes the
ones still open when that request ends. Only connections opened on the request's own thread are closed:
background threads (Polly's streaming turn, async email senders) manage their own.
"""

from __future__ import annotations

import threading

import psycopg2
from flask import has_request_context, request

_KEY = "_db_request_conns"
_installed = False


def _conns():
    """This request's list. Kept in the request's WSGI environ, NOT flask.g: a request made inside another
    request (e.g. pitch draft calling generate-pr-package through a test request context) shares the outer
    app context and its g, so g-based tracking closed the outer request's connection mid-request (Dec 11)."""
    env = request.environ
    conns = env.get(_KEY)
    if conns is None:
        conns = []
        env[_KEY] = conns
    return conns


def _remember(conn) -> None:
    if not has_request_context():
        return
    try:
        _conns().append((threading.get_ident(), conn))
    except Exception:
        pass


def close_leftovers() -> int:
    """Close this thread's connections from the current request that are still open. Returns how many."""
    try:
        conns = list(_conns())
    except Exception:
        return 0
    me = threading.get_ident()
    closed, keep = 0, []
    for owner, conn in conns:
        if owner != me:
            keep.append((owner, conn))
            continue
        try:
            if not conn.closed:
                try:
                    conn.rollback()
                except Exception:
                    pass
                conn.close()
                closed += 1
        except Exception:
            pass
    try:
        request.environ[_KEY] = keep
    except Exception:
        pass
    return closed


def install(app) -> None:
    global _installed
    if _installed:
        return
    _installed = True
    original = psycopg2.connect

    def tracked_connect(*args, **kwargs):
        conn = original(*args, **kwargs)
        _remember(conn)
        return conn

    tracked_connect.__wrapped__ = original
    psycopg2.connect = tracked_connect

    @app.teardown_request
    def _close_request_db_connections(_exc=None):
        n = close_leftovers()
        if n:
            from flask import request
            print(f"[db] closed {n} leftover connection(s) after {request.method} {request.path}")
