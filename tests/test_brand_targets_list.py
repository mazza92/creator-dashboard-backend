"""GET /api/pr-crm/targets: the Directory shows saved brands as saved after a reload."""
import os
import unittest
from unittest.mock import patch

import psycopg2

import brand_apply_routes as bar
from services.brand_feed import ensure_targets


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None)


class TargetsList(unittest.TestCase):
    def setUp(self):
        try:
            c = _conn()
        except Exception as err:  # pragma: no cover
            self.skipTest(f"no local postgres: {err}")
        cur = c.cursor()
        ensure_targets(cur)
        cur.execute("DELETE FROM creator_brand_targets WHERE creator_id IN (9901, 9902)")
        cur.executemany("INSERT INTO creator_brand_targets (creator_id, brand_id, source) VALUES (%s, %s, %s)",
                        [(9901, 11, 'directory'), (9901, 12, 'matches'), (9902, 13, 'directory')])
        c.commit()
        c.close()

    def _get(self, creator_id):
        import app as m
        with patch.object(bar, "get_creator_id_from_session", return_value=creator_id), \
             patch.object(bar, "get_db_connection", side_effect=_conn):
            return m.app.test_client().get("/api/pr-crm/targets")

    def test_lists_only_this_creators_saved_brands(self):
        r = self._get(9901)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sorted(r.get_json()["ids"]), [11, 12])

    def test_needs_login(self):
        self.assertEqual(self._get(None).status_code, 401)
