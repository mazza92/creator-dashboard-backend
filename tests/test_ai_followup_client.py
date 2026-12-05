"""Follow-ups are written with the same Gemini client as pitches, and fall back to the template on an empty answer."""
from unittest import mock

import pr_crm_routes as pr

BRAND = {"id": 7, "brand_name": "Rhode", "hero_product": "Peptide Lip Treatment"}
CREATOR = {"id": 1, "first_name": "Maya", "creator_followers": 4200, "kit_published": False}


def test_followup_uses_the_pitch_writer_client():
    with mock.patch("services.pitch_writer.gemini_json",
                    return_value={"subject": "Circling back on Rhode", "body": "Hi Rhode team, one more idea.\\nMaya"}) as g:
        out = pr.generate_ai_followup(BRAND, CREATOR, None, 7)
    g.assert_called_once()
    assert out["subject"] == "Circling back on Rhode" and out["source"] == "gemini_followup"


def test_empty_answer_falls_back_to_the_template():
    with mock.patch("services.pitch_writer.gemini_json", return_value={}), \
            mock.patch.object(pr, "generate_followup_pitch_template", return_value={"subject": "t", "body": "b"}) as tpl:
        assert pr.generate_ai_followup(BRAND, CREATOR, None, 7) == {"subject": "t", "body": "b"}
    tpl.assert_called_once()
