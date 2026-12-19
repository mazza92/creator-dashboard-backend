from services.brand_autopublish import atlas_ready, identity_problems
from services.brand_identity import mismatch_reason, name_matches_site


def test_wrong_names_from_intake_are_caught():
    for name, site, desc in [
        ("SHEIN", "https://masonhome.in/", "Mason Home is a luxury home decor brand"),
        ("A Place for Mom", "https://www.respectedroots.com/pages/x", "Black-owned beard care brand"),
        ("Alibaba.com", "https://drinkvisp.com/p", "Visp makes the Elixir Mixer"),
        ("DERM Skincare", "https://herocosmetics.us/", "Hero Cosmetics makes acne kits, dermatologist made"),
        ("HGG Socials", "https://purdyandfigg.com", "Purdy & Figg make natural cleaning products"),
        ("Lucky Color Inc", "https://www.trestique.com", "Simplify Your Makeup with Trestique."),
    ]:
        assert not name_matches_site(name, site, desc), name


def test_real_names_pass():
    for name, site, desc in [
        ("Nkm Naturkosmetik München", "https://nkm-atelier.de", ""),
        ("MUA Makeup Academy - FB Beauty LTD", "https://muastore.co.uk", ""),
        ("Röösli Produkte AG", "https://roeoesli-produkte.ch", ""),
        ("& Other Stories", "https://www.stories.com", ""),
        ("Glow Recipe (US)", "https://glowrecipe.com", ""),
        ("e.l.f. Cosmetics", "https://elfcosmetics.com", ""),
        ("Bring Your Own Skin", "https://www.byoskincare.com", ""),
        ("Shades By Shan", "https://sbscosmetics.com", ""),
        ("Some Brand", None, "anything"),
    ]:
        assert name_matches_site(name, site, desc), name


def test_contact_inbox_domain_counts_as_a_match():
    assert name_matches_site("Visp", "https://alibaba.com/x", "", "hello@drinkvisp.com")


def test_autopublish_holds_mismatched_drafts():
    brand = {"brand_name": "SHEIN", "website": "https://masonhome.in", "description": "Mason Home makes decor"}
    assert identity_problems(brand) == [mismatch_reason(brand)]
    assert "masonhome.in" in identity_problems(brand)[0]
    ok = {"brand_name": "Mason Home", "website": "https://masonhome.in", "description": "Mason Home makes decor"}
    assert identity_problems(ok) == []
    assert any(m.startswith("name:") for m in atlas_ready({**brand, "contact_email": "hi@masonhome.in"},
                                                          {"level": "pitchable"}))
