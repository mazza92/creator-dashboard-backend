"""Gig briefs: an existing listing_brief column is recognised without DDL or autocommit changes."""
from services import gig_listing as gl


class Cur:
    def __init__(self, found):
        self.found, self.sql = found, []

    def execute(self, sql, *_a):
        self.sql.append(sql)

    def fetchone(self):
        return (1,) if self.found else None


class Conn:
    @property
    def autocommit(self):
        return False

    @autocommit.setter
    def autocommit(self, _v):
        raise AssertionError("set_session cannot be used inside a transaction")


def test_existing_column_needs_no_ddl():
    gl._BRIEF_COL_READY = False
    cur = Cur(found=True)
    assert gl._ensure_brief_column(Conn(), cur) is True
    assert not any("ALTER TABLE" in s for s in cur.sql)
    gl._BRIEF_COL_READY = False
