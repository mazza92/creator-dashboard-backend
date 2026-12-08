"""Thanos signals are computed once for every server (thanos_signal_snapshot), not once per serverless instance."""

import os
import unittest
from unittest import mock

import psycopg2

from services.thanos import signals as S

SCHEMA = "thanos_snap_t"
DDL = f"""
DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
CREATE SCHEMA {SCHEMA};
SET search_path TO {SCHEMA};
CREATE TABLE pr_brands (id SERIAL PRIMARY KEY, category TEXT);
CREATE TABLE creators (id SERIAL PRIMARY KEY, creator_followers INTEGER, followers_count INTEGER, approval_status TEXT);
CREATE TABLE polly_timeline_events (creator_id INTEGER, brand_id INTEGER, event_type TEXT, occurred_at TIMESTAMPTZ);
CREATE TABLE creator_pipeline (creator_id INTEGER, brand_id INTEGER, pitched_at TIMESTAMPTZ, send_confirmed BOOLEAN,
                               stage TEXT, updated_at TIMESTAMPTZ, replied_at TIMESTAMPTZ, created_at TIMESTAMPTZ);
CREATE TABLE brand_pr_applications (creator_id INTEGER, brand_id INTEGER, status TEXT);
INSERT INTO pr_brands (category) VALUES ('skincare');
INSERT INTO creators (creator_followers, approval_status) VALUES (3000, 'approved');
INSERT INTO polly_timeline_events VALUES (1, 1, 'pitch_sent', NOW());
"""


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                            options=f"-c search_path={SCHEMA}")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        try:
            boot = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                                    user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None)
        except Exception as err:
            raise unittest.SkipTest(f"no db: {err}")
        boot.autocommit = True
        boot.cursor().execute(DDL)
        boot.close()

    def tearDown(self):
        c = _conn()
        c.autocommit = True
        c.cursor().execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.close()

    def test_computed_once_then_shared_until_stale(self):
        rows = S.shared_rows(connect=_conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(S.build(rows).for_brand(1).sends, 1)
        c = _conn()
        cur = c.cursor()
        cur.execute("INSERT INTO polly_timeline_events VALUES (1, 1, 'brand_replied_interested', NOW())")
        c.commit()
        self.assertEqual(S.build(S.shared_rows(connect=_conn)).for_brand(1).positive, 0)  # fresh snapshot reused
        cur.execute("UPDATE thanos_signal_snapshot SET computed_at = NOW() - INTERVAL '10 minutes'")
        c.commit()
        self.assertEqual(S.build(S.shared_rows(connect=_conn)).for_brand(1).positive, 1)  # stale: recomputed
        c.close()

    def test_a_refresh_in_progress_serves_the_stale_copy(self):
        S.shared_rows(connect=_conn)
        holder = _conn()
        hc = holder.cursor()
        hc.execute("UPDATE thanos_signal_snapshot SET computed_at = NOW() - INTERVAL '10 minutes'")
        holder.commit()
        hc.execute("SELECT pg_advisory_xact_lock(hashtext('thanos_signal_snapshot'))")  # another server refreshing
        rows = S.shared_rows(connect=_conn)
        self.assertEqual(S.build(rows).for_brand(1).sends, 1)
        holder.rollback()
        holder.close()

    def test_load_falls_back_to_the_callers_connection(self):
        S.invalidate()
        with mock.patch.object(S, "_shared_enabled", return_value=True), \
             mock.patch.object(S, "shared_rows", return_value=None):
            c = _conn()
            self.assertEqual(S.load(c, force=True).for_brand(1).sends, 1)
            c.close()
        S.invalidate()


if __name__ == "__main__":
    unittest.main()
