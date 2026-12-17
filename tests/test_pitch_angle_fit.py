"""Dec 2026 send audit: a travel creator pitched a laundry hamper as 'travel preparation content ... corner makeover',
and a food creator's pitch said 'As a food content creator ...' right before 'I'm a food creator.'."""
from services import pitch_writer as pw


def _facts(**kw):
    base = {"brand": "Hoomier", "product": "Margot Rolling Laundry Hamper", "product_verified": True,
            "category": "home", "niche": "travel", "structure": "fan_first", "ideas": pw.DEFAULT_IDEAS}
    base.update(kw)
    return base


def test_niche_fit():
    assert pw.niche_fits("home", "home & lifestyle")
    assert pw.niche_fits("skincare", "beauty")          # related lane
    assert not pw.niche_fits("home", "travel")
    assert not pw.niche_fits("beauty", "food")
    assert pw.niche_fits("", "travel") and pw.niche_fits("home", "")


def test_off_niche_brand_gets_a_plain_product_idea():
    facts = pw.build_facts({"body": "Hi x team,\n\nNo fee. Just product + shipping.\n\nWorth a try?\nSoha",
                            "niche": "travel"},
                           brand={"brand_name": "Hoomier", "category": "home", "id": 1},
                           profile={"tone": "brief"}, first_name="Soha", seed="1")
    assert facts["niche_fits"] is False
    assert all(i in pw.DEFAULT_IDEAS for i in facts["ideas"])
    assert "corner makeover" not in " ".join(facts["ideas"])


def test_in_niche_brand_keeps_signature_ideas():
    facts = pw.build_facts({"body": "Hi x team,\n\nNo fee.\n\nWorth a try?\nAnn", "niche": "home"},
                           brand={"brand_name": "Hoomier", "category": "home", "id": 1},
                           profile={"tone": "brief"}, first_name="Ann", seed="1")
    assert facts["niche_fits"] is True
    assert set(facts["ideas"]) <= set(pw.IDEA_BANK["home"])


def test_fallback_never_claims_fit_outside_the_niche():
    out = pw.fallback_opener(_facts(niche_fits=False))
    assert "fits right into" not in out
    assert "Margot Rolling Laundry Hamper" in out


def test_self_intro_is_flagged_and_stripped():
    op = "As a food content creator, I want to feature your Protein Bars in a 'what I eat in a day' video."
    assert any("introduce" in i for i in pw.opener_issues(op, _facts(product="Protein Bars")))
    assert pw.strip_self_intro(op).startswith("I want to feature your Protein Bars")
    assert not pw.SELF_INTRO.search("A 'what I eat in a day' video with your Protein Bars as the snack.")
