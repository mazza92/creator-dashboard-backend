"""Pitch drawer "Make it yours": a tone / opening for one pitch, same writer as Autopilot, nothing saved."""

from services import pitch_writer as pw


def test_style_override_is_a_copy_and_beats_a_learned_voice():
    notes = {"pitch_profile": {"tone": "warm", "voice": "sample", "style_rules": ["Short lines"]}, "prefs": {}}
    out = pw.notes_with_style(notes, tone="professional", angle="results_first")
    prof = pw.profile_from_notes(out)
    assert prof["tone"] == "professional" and prof["structure"] == "results_first" and prof["voice"] == "preset"
    assert notes["pitch_profile"]["tone"] == "warm"  # the saved voice is untouched


def test_unknown_choices_change_nothing():
    notes = {"pitch_profile": {"tone": "warm"}}
    assert pw.notes_with_style(notes, tone="shouty", angle="nope") is notes
    assert pw.profile_from_notes(pw.notes_with_style(notes, angle="fan_first"))["tone"] == "warm"


def test_options_list_every_tone_and_angle():
    opts = pw.style_options()
    assert [t["id"] for t in opts["tones"]] == list(pw.TONES)
    assert [a["id"] for a in opts["angles"]] == list(pw.STRUCTURES)
    assert all(a["label"] and a["emoji"] for a in opts["angles"])
