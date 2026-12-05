"""Home grid: brands the creator's autopilot already scheduled or sent are flagged."""
from datetime import datetime, timezone

import brand_apply_routes as bar


class Cur:
    def __init__(self, rows):
        self.rows, self.params = rows, None

    def execute(self, _sql, params):
        self.params = params

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    def rollback(self):
        pass


def test_marks_scheduled_and_sent_brands_on_screen():
    when = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    cur = Cur([(1, "approved", when, None), (2, "sent", None, when)])
    out = bar.autopilot_marks(Conn(cur), 5, [1, 2, "x"])
    assert cur.params == (5, [1, 2])
    assert out == {"1": {"status": "scheduled", "at": when.isoformat()}, "2": {"status": "sent", "at": when.isoformat()}}


def test_nothing_on_screen_means_no_query():
    assert bar.autopilot_marks(None, 5, []) == {}
