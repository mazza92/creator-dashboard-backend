"""Pitch drawer: free creator with every pitch written and unsent sees which brands, and can swap one (once)."""
from types import SimpleNamespace
from unittest import mock

import routes.polly as rp


class FakeCur:
    def __init__(self, rows=None):
        self.rows = rows or []

    def execute(self, *_a, **_k):
        pass

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, cur):
        self.cur, self.commits, self.rollbacks = cur, 0, 0

    def cursor(self, *a, **k):
        return self.cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_waiting_lists_pending_brands_and_swap_left():
    conn = FakeConn(FakeCur([(7, "Glow Recipe"), (9, "Byoma")]))
    with mock.patch("services.unlock_quota.pending_send_ids", return_value={9, 7}):
        out = rp._waiting_pitches(conn, 1, {})
    assert out == {"brands": [{"id": 7, "name": "Glow Recipe"}, {"id": 9, "name": "Byoma"}], "can_swap": True}


def test_swap_releases_a_pending_pitch_once_a_month():
    state = SimpleNamespace(notes={})
    conn = FakeConn(FakeCur())
    with mock.patch("services.unlock_quota.pending_send_ids", return_value={7}), \
            mock.patch("services.unlock_quota.release_unsent", return_value=True) as rel:
        assert rp._drawer_swap(conn, 1, state, "7") is True
        rel.assert_called_once()
        assert rp._drawer_swap(conn, 1, state, "7") is False  # the free swap is spent
    assert rel.call_count == 1


def test_swap_ignores_brands_that_are_not_waiting():
    state = SimpleNamespace(notes={})
    with mock.patch("services.unlock_quota.pending_send_ids", return_value={7}), \
            mock.patch("services.unlock_quota.release_unsent") as rel:
        assert rp._drawer_swap(FakeConn(FakeCur()), 1, state, 99) is False
    rel.assert_not_called()
    assert state.notes == {}


def test_nothing_waiting_means_a_plain_paywall():
    with mock.patch("services.unlock_quota.pending_send_ids", return_value=set()):
        assert rp._waiting_pitches(FakeConn(FakeCur()), 1, {}) is None


def test_preview_gives_the_credit_back_only_when_the_draft_took_it():
    state = SimpleNamespace(notes={"pending_pitch": {"brand_id": 7, "name": "Moon Juice"}}, balance=None)
    conn = FakeConn(FakeCur())
    with mock.patch("services.unlock_quota.pending_send_ids", return_value=set()), \
            mock.patch("services.unlock_quota.brand_already_delivered", return_value=False):
        assert rp._brand_held(conn, 1, 7) is False
    with mock.patch("services.unlock_quota.release_unsent", return_value=True) as rel, \
            mock.patch.object(rp, "_unlock_balance", return_value={"remaining": 3}):
        rp._release_preview(conn, 1, 7, state)
    rel.assert_called_once()
    assert "pending_pitch" not in state.notes and state.balance == {"remaining": 3}
    with mock.patch("services.unlock_quota.pending_send_ids", return_value={7}):
        assert rp._brand_held(conn, 1, 7) is True  # already written before: never released
