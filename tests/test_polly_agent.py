"""Polly's deal-agent home (services.polly_agent): every line backed by data."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import psycopg2

from services import polly_agent as A

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
SCHEMA = "polly_agent_t"


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                            options=f"-c search_path={SCHEMA}")


class NeedsTests(unittest.TestCase):
    KIT = {"items": [{"type": "kit_view", "brand_id": 5, "brand_name": "Glow Lab", "text": "opened your media kit 2 times"}]}

    def test_kit_open_is_never_a_reply_and_follow_up_waits_until_due(self):
        early = {"5": NOW + timedelta(days=2)}
        needs = A._needs({}, self.KIT, 0, NOW, early)
        self.assertEqual(needs[0]["title"], "Glow Lab opened your kit twice")
        labels = [a["label"] for a in needs[0]["actions"]]
        self.assertNotIn("They contacted me", labels)  # Dec 2026: never ask whether a brand replied
        self.assertTrue(labels[0].startswith("Follow-up opens"))
        self.assertTrue(needs[0]["actions"][0]["disabled"])
        due = A._needs({}, self.KIT, 0, NOW, {})
        self.assertEqual(due[0]["actions"][0]["label"], "Help me follow up")
        self.assertEqual(due[0]["actions"][0]["chip"]["id"], "draft_followup")

    def test_replies_then_waiting_pitches_then_kit_opens_at_most_three(self):
        tracker = {"columns": [{"cards": [{"brand_id": 9, "brand_name": "Lumi", "next": {
            "label": "Answer with your rate", "your_move": True, "action": "answer"}}]}]}
        kits = {"items": self.KIT["items"] + [dict(self.KIT["items"][0], brand_id=6, brand_name="B6"),
                                              dict(self.KIT["items"][0], brand_id=7, brand_name="B7")]}
        needs = A._needs(tracker, kits, 3, NOW, {})
        self.assertEqual([n["kind"] for n in needs], ["reply", "drafts", "kit_view"])
        self.assertEqual(needs[1]["title"], "3 pitches waiting for you")


class TodayTests(unittest.TestCase):
    def test_positive_signals_first_routine_collapsed(self):
        activity = {"items": [
            {"type": "kit_view", "brand_name": "Glow Lab", "text": "opened your media kit", "at": NOW.isoformat()},
            {"type": "sent", "brand_name": "9 pitches sent", "text": "A, B, C", "at": NOW.isoformat()},
            {"type": "followup_sent", "brand_name": "Fable", "text": "I followed up (day 4), same thread",
             "at": NOW.isoformat()},
        ], "counts": {"sent": 9, "followups": 1}}
        out = A._today(activity, NOW)
        self.assertEqual([h["brand"] for h in out["highlights"]], ["Glow Lab"])
        self.assertEqual(len(out["routine"]), 2)
        self.assertEqual(out["routine_summary"], "I sent 9 pitches and 1 follow-up from your Gmail")


class HelpersTests(unittest.TestCase):
    def test_initials_and_when(self):
        self.assertEqual(A.initials("Beauty Bay"), "BB")
        self.assertEqual(A.initials("Gymshark"), "GY")
        self.assertEqual(A._when(NOW + timedelta(hours=2), NOW), "Today 14:00")
        self.assertEqual(A._when(NOW + timedelta(days=1), NOW), "Tomorrow")

    def test_sending_plan_comes_from_autopilot_settings(self):
        from services import polly_autopilot as ap
        plan = A._plan_per_day()
        self.assertEqual(plan["per_day"], ap.sends_per_day(ap.effective_target(None), ap.parse_send_days(None)))
        self.assertEqual(plan["warmup"], ap.WARMUP_PER_DAY)


class EvidenceDb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            boot = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"),
                                    dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"),
                                    password=os.getenv("DB_PASSWORD") or None)
        except Exception as err:
            raise unittest.SkipTest(f"no db: {err}")
        boot.autocommit = True
        boot.cursor().execute(f"""
            DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};
            CREATE TABLE creators (id int PRIMARY KEY, followers_count int, social_follower_count int);
            CREATE TABLE pr_brands (id int PRIMARY KEY, brand_name text, category text, contact_email text,
                email_status text, gifting_confirmed_at timestamptz);
            CREATE TABLE polly_timeline_events (id serial PRIMARY KEY, creator_id int, brand_id int,
                event_type text, occurred_at timestamptz);
        """)
        boot.close()

    @classmethod
    def tearDownClass(cls):
        c = _conn()
        c.autocommit = True
        c.cursor().execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.close()

    def setUp(self):
        self.conn = _conn()
        cur = self.conn.cursor()
        cur.execute("DELETE FROM creators; DELETE FROM pr_brands; DELETE FROM polly_timeline_events")
        cur.execute("INSERT INTO creators VALUES (1, 5000, 0), (2, 6000, 0), (3, 400000, 0), (4, 7000, 0)")
        cur.execute("""INSERT INTO pr_brands VALUES
            (10, 'Similar', 'beauty', 'creators@similar.co', 'valid', NULL),
            (11, 'Gifter', 'fitness', 'marketing@gifter.co', 'unverified', %s),
            (12, 'Looker', 'beauty', 'info@looker.co', 'valid', NULL),
            (13, 'Quiet', 'beauty', 'pr@quiet.co', 'valid', NULL),
            (14, 'OldGifter', 'beauty', NULL, NULL, %s)""", (NOW - timedelta(days=10), NOW - timedelta(days=90)))
        ev = [(1, 10, "brand_replied_interested", 3), (2, 10, "brand_replied_question", 5),
              (3, 13, "brand_replied_interested", 2),                                 # one reply only: hidden
              (1, 12, "portfolio_viewed", 2), (2, 12, "portfolio_viewed", 4), (4, 12, "portfolio_viewed", 40)]
        for cid, bid, kind, days in ev:
            cur.execute("INSERT INTO polly_timeline_events (creator_id, brand_id, event_type, occurred_at) "
                        "VALUES (%s, %s, %s, %s)", (cid, bid, kind, NOW - timedelta(days=days)))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_evidence_only_with_two_events_inside_its_window(self):
        out = A.evidence(self.conn, [10, 11, 12, 13, 14], "micro", NOW)
        self.assertEqual(out[10]["why"], "Works with creators like you (active in the last 30 days)")
        self.assertEqual(out[10]["who"], "Creator team inbox · verified")
        self.assertEqual(out[11]["why"], "Confirmed gifting to fitness creators in the last 60 days")
        self.assertEqual(out[11]["who"], "Marketing inbox")                       # not verified: no badge
        self.assertEqual(out[12]["why"], "Opened the kits of 2 creators in the last 30 days")  # 40-day open excluded
        self.assertIsNone(out[13]["why"])                                         # one reply is not evidence
        self.assertIsNone(out[14]["why"])                                         # gifting 90 days ago: too old

    def test_rows_fall_back_to_an_honest_line(self):
        ev = A.evidence(self.conn, [13], "micro", NOW)
        rows = A._brand_rows([{"id": 13, "name": "Quiet"}], ev, NOW)
        self.assertFalse(rows[0]["evidence"])
        self.assertEqual(rows[0]["why"], "Fits your niche, and their inbox checks out")


class AgentHomeShapeTests(unittest.TestCase):
    def test_before_activation(self):
        cards = [{"id": i, "name": f"B{i}"} for i in range(1, 15)]
        plan = {"amount_cents": 100000, "label": "$1,000", "per_week": 87, "per_day": 18, "cap_per_day": 8,
                "covered_per_week": 40}
        with mock.patch("services.thanos.rank", return_value=mock.Mock(brands=cards)) as rank, \
                mock.patch.object(A, "goal_plan", return_value=plan), \
                mock.patch.object(A, "proof", return_value=["9 of your 14 brands: a direct line to their team"]), \
                mock.patch.object(A, "evidence", return_value={}), \
                mock.patch.object(A, "_rows", return_value=[{"f": 8000}]):
            out = A.agent_home(mock.MagicMock(), 7, {"creator_niches": ["fitness", "wellness"]}, is_pro=False, now=NOW)
        self.assertEqual(rank.call_args.kwargs["n"], 40)                 # lined up for the goal's week (capped)
        self.assertEqual(out["state"], "ready")
        self.assertEqual(out["headline"], "Let Polly find your next brand deal")
        self.assertTrue(out["matched"].startswith("14 brands lined up for your first week"))
        # Dec 2026: the same numbers as the goal they set at onboarding, and what Autopilot really sends.
        self.assertIn("Your $1,000 goal needs about 87 pitches a week", out["sub"])
        self.assertIn("up to 8 a day from your Gmail", out["sub"])
        self.assertEqual(out["note"], "8 a day covers 40 a week. Switch to 20 a day in Autopilot settings for your full goal.")
        self.assertEqual(out["funnel"][1], {"value": 87, "label": "a week for your goal"})
        self.assertEqual(out["proof"], ["9 of your 14 brands: a direct line to their team"])
        self.assertEqual(out["cta"]["chip"]["action"], "unlock_pro")
        self.assertEqual((len(out["next"]), out["next_more"]), (3, 11))

    def test_after_activation_headline_from_kit_opens(self):
        week = {"items": [{"type": "kit_view", "brand_id": 5, "brand_name": "Glow Lab",
                           "text": "opened your media kit 2 times", "at": NOW.isoformat()},
                          {"type": "kit_view", "brand_id": 6, "brand_name": "Pixi", "text": "opened your media kit",
                           "at": NOW.isoformat()}], "counts": {"sent": 38, "kit_views": 2}}
        with mock.patch("services.creator_tracker.build_tracker", return_value={"funnel": {"negotiating": 1}}), \
                mock.patch("services.polly_activity.collect", return_value=week), \
                mock.patch("services.polly_tracker.early_followup_brands", return_value={}), \
                mock.patch("services.polly_autopilot.settings", return_value={"enabled": True}), \
                mock.patch.object(A, "_rows", return_value=[]), \
                mock.patch.object(A, "goal_plan", return_value={"label": "$1,000"}), \
                mock.patch.object(A, "proof", return_value=[]), \
                mock.patch.object(A, "evidence", return_value={}):
            out = A.agent_home(mock.MagicMock(), 7, {}, is_pro=True, now=NOW)
        self.assertEqual(out["state"], "working")
        self.assertEqual(out["headline"], "2 brands opened your kit this week. Glow Lab looked more than once.")
        self.assertEqual(out["goal"]["current"], "negotiation")
        self.assertEqual(out["goal"]["goal"], "Your goal: $1,000 a month, starting with a first paid collab")
        self.assertEqual([s["label"] for s in out["goal"]["stages"]],
                         ["Discover", "Pitch", "In talks", "Negotiation", "Won"])
        self.assertEqual(out["needs"][0]["actions"][0]["label"], "Help me follow up")
        self.assertNotIn("replied", [f["label"] for f in out["funnel"]])


class GoalPlanTests(unittest.TestCase):
    def test_same_math_as_the_welcome_flow_and_what_autopilot_sends(self):
        with mock.patch("services.creator_tracker.get_goal", return_value={"amount_cents": 100000}), \
                mock.patch("services.creator_tracker.own_rates", return_value={"reply_rate": 0.08, "deal_rate": 0.35}), \
                mock.patch.object(A, "_rows", return_value=[]):
            plan = A.goal_plan(mock.MagicMock(), 7)
        # WelcomeFlow.outreachPlan(100000, 100, 0.08, 0.35): 10 deals, 358 pitches, 83 a week
        self.assertEqual((plan["per_week"], plan["label"]), (83, "$1,000"))
        self.assertEqual(plan["cap_per_day"], 8)                          # standard volume: 150 a month
        self.assertLess(plan["covered_per_week"], plan["per_week"])

    def test_a_volume_picked_by_hand_wins(self):
        with mock.patch("services.creator_tracker.get_goal", return_value={"amount_cents": 100000}), \
                mock.patch("services.creator_tracker.own_rates", return_value={"reply_rate": 0.08, "deal_rate": 0.35}), \
                mock.patch.object(A, "_rows", return_value=[{"monthly_target": 400}]):
            plan = A.goal_plan(mock.MagicMock(), 7)
        self.assertEqual(plan["cap_per_day"], 20)

    def test_no_goal(self):
        with mock.patch("services.creator_tracker.get_goal", return_value=None), \
                mock.patch("services.creator_tracker.own_rates", return_value={"reply_rate": 0.08, "deal_rate": 0.35}):
            self.assertIsNone(A.goal_plan(mock.MagicMock(), 7))


class ProofTests(unittest.TestCase):
    def test_only_real_counts(self):
        ev = {1: {"who": "Creator team inbox · verified", "why": "Replied to 2 creators"},
              2: {"who": "Marketing inbox", "why": "Confirmed gifting"},
              3: {"who": "General inbox", "why": None}}
        A._RATE_CACHE.clear()
        with mock.patch.object(A, "_rows", return_value=[{"sent": 1200, "opened": 200}]):
            out = A.proof(mock.MagicMock(), [1, 2, 3], ev)
        self.assertEqual(out, ["2 of your 3 brands: a direct line to their creator, marketing or PR team (1 verified)",
                               "2 of them worked with, gifted or looked at creators like you recently",
                               "1 in 6 brands Polly pitched in the last 60 days opened the creator's kit"])

    def test_small_samples_say_nothing(self):
        A._RATE_CACHE.clear()
        with mock.patch.object(A, "_rows", return_value=[{"sent": 100, "opened": 30}]):
            self.assertEqual(A.proof(mock.MagicMock(), [3], {3: {"who": "General inbox"}}), [])
