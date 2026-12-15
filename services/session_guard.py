"""Don't mint a session for visitors who don't have one (Dec 2026).

flask-session's Redis save_session sets a cookie and writes a Redis key on every response, even for an empty
anonymous session. Two costs:
- Vercel's CDN never caches a response carrying Set-Cookie, so the public brand pages (Cache-Control s-maxage=300)
  were never cached: a crawler burst on 3 brand pages (Dec 15, 00:49 UTC) sent every hit to the database and
  maxed out its 200 connections for a minute (logins and webhooks failed too).
- A Redis key per anonymous hit.

A session with data, or one the code marked modified, is saved as before (logins, OAuth state, ...). An empty
session for a request that came with no session cookie is skipped: nothing to keep, no cookie.
"""
from __future__ import annotations


def guard_empty_sessions(app) -> None:
    interface = app.session_interface
    original = interface.save_session
    cookie_name = app.config.get("SESSION_COOKIE_NAME", "session")

    def save_session(flask_app, session, response):
        from flask import request
        try:
            had_cookie = bool(request.cookies.get(cookie_name))
        except RuntimeError:
            had_cookie = True
        # Flask keeps internal flags in the session ('_permanent', '_fresh', ...): they aren't data.
        data = {k: v for k, v in dict(session or {}).items() if not str(k).startswith("_")}
        if not had_cookie and not data:
            return None
        return original(flask_app, session, response)

    interface.save_session = save_session
