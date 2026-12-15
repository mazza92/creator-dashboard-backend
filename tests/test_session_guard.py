"""Anonymous visitors get no session cookie, so public pages can be CDN-cached; real sessions still save."""
import unittest

from flask import Flask, session
from flask.sessions import SecureCookieSessionInterface

from services.session_guard import guard_empty_sessions


def _app():
    app = Flask(__name__)
    app.secret_key = "t"
    app.session_interface = SecureCookieSessionInterface()
    guard_empty_sessions(app)

    @app.get("/public")
    def public():
        return "ok"

    @app.get("/login")
    def login():
        session["user_id"] = 1
        return "in"

    @app.get("/logout")
    def logout():
        session.clear()
        return "out"
    return app


class SessionGuard(unittest.TestCase):
    def test_anonymous_request_gets_no_cookie(self):
        r = _app().test_client().get("/public")
        self.assertNotIn("Set-Cookie", r.headers)

    def test_login_still_sets_the_cookie_and_logout_clears_it(self):
        c = _app().test_client()
        self.assertIn("session=", c.get("/login").headers.get("Set-Cookie", ""))
        out = c.get("/logout").headers.get("Set-Cookie", "")
        self.assertIn("session=;", out.replace("session=; ", "session=;"))

    def test_redis_sessions_like_production(self):
        from unittest.mock import MagicMock
        from flask_session import Session

        redis = MagicMock()
        redis.get.return_value = None
        app = Flask(__name__)
        app.secret_key = "t"
        app.config.update(SESSION_TYPE="redis", SESSION_REDIS=redis, SESSION_PERMANENT=True,
                          SESSION_REFRESH_EACH_REQUEST=False)
        Session(app)
        guard_empty_sessions(app)

        @app.get("/api/public/brands/x")
        def brand():
            return "ok"

        @app.get("/login")
        def login():
            session["user_id"] = 1
            return "in"
        c = app.test_client()
        self.assertNotIn("Set-Cookie", c.get("/api/public/brands/x").headers)  # CDN can cache it
        self.assertEqual(redis.set.call_count + redis.setex.call_count, 0)     # no Redis key per visitor
        self.assertIn("session=", c.get("/login").headers.get("Set-Cookie", ""))


if __name__ == "__main__":
    unittest.main()
