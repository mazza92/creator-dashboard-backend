"""Dec 2026 matching audit: a "lifestyle" mom of 3 got 129 of 175 pitches sent to makeup and skincare brands."""
from unittest.mock import MagicMock, patch

from services.thanos import niches as N

MARY = ("I am a Stay-at-home mom to 3 littles ones who loves to create realistic content on what it's like juggling "
        "the house, my interior design job, UGC and content creation! We keep it real and have fun!")


def test_bio_reads_motherhood_and_home():
    assert N.bio_niches(MARY)[:2] == ["baby", "home"]
    assert "beauty" not in N.bio_niches(MARY)


def test_vague_picks_get_bio_niches_but_concrete_picks_are_kept():
    assert N.inferred_interests(["lifestyle"], {}, MARY) == ["baby", "home", "lifestyle"]
    assert N.inferred_interests(["fitness"], {}, MARY) == ["fitness"]
    assert N.inferred_interests([], {"raw_bio": "Recipes and meal prep for busy weeks"}, "") == ["food"]


def test_lifestyle_and_parenting_never_pull_beauty():
    for picks in (["lifestyle"], ["baby"], ["lifestyle", "home"], N.inferred_interests(["lifestyle"], {}, MARY)):
        pool = set(N._build_for_you_category_pool(None, picks))
        assert not pool & N.BEAUTY_FAMILY, (picks, pool)


def test_beauty_signal():
    assert N.beauty_signal(["skincare"])
    assert N.beauty_signal(["lifestyle"], {"primary_niche": "beauty"})
    assert N.beauty_signal(["lifestyle"], {}, "GRWM, makeup and skincare routines")
    assert not N.beauty_signal(["lifestyle"], {}, MARY)
    assert not N.beauty_signal(["travel"], {}, "Travel creator chasing natural beauty spots")
    # A scraped secondary topic alone isn't enough: they picked activewear/lifestyle/fashion.
    assert not N.beauty_signal(["activewear", "lifestyle", "fashion"],
                               {"primary_niche": "lifestyle", "secondary_niches": ["beauty", "home"]}, "")


def _hold_for(row):
    from services import polly_autopilot as pa
    cur = MagicMock()
    cur.fetchone.return_value = row
    with patch.object(pa, "_cursor", return_value=cur):
        return pa._off_niche_hold(MagicMock(), {"brand_id": 5, "creator_id": 9})


def _row(**kw):
    base = {"category": "skincare", "creator_niches": ["lifestyle"], "bio": MARY, "primary_niche": None,
            "secondary_niches": [], "raw_bio": None, "content_themes": [], "targeted": False, "saved": False}
    base.update(kw)
    return base


def test_send_guard_holds_beauty_for_non_beauty_creators_only():
    assert _hold_for(_row()) == "off_niche:skincare"
    assert _hold_for(_row(category="home")) is None
    assert _hold_for(_row(creator_niches=["beauty"])) is None
    assert _hold_for(_row(primary_niche="makeup")) is None
    # The creator picked or saved the brand themselves: their call.
    assert _hold_for(_row(targeted=True)) is None
    assert _hold_for(_row(saved=True)) is None
