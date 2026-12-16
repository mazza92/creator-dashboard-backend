from services.new_matches_emails import email_context, render, KIND, KIND_MONTH


def _picks():
    return [{'brand_id': 1, 'brand_name': 'Glow & Co', 'logo': None, 'initials': 'GC', 'color': '#1f2937'},
            {'brand_id': 2, 'brand_name': 'Beta', 'logo': None, 'initials': 'BE', 'color': '#b4436c'}]


def test_first_email_is_new_matches_not_credits():
    ctx = email_context('Ana', _picks(), 'beauty and skincare', monthly=False)
    assert ctx['subject'] == 'New brand matches for you, Ana'
    assert 'free pitch' not in ctx['subject'].lower()
    assert '/creator/dashboard/matches?' in ctx['action_url']
    html = render('a@example.com', ctx)
    assert 'New brand matches for you' in html and 'Glow &amp; Co' in html
    assert 'Polly' not in html
    assert 'Start my free week' in html


def test_second_email_leads_with_a_brand():
    ctx = email_context('Ana', _picks(), '', monthly=False, second=True)
    assert ctx['subject'] == 'Glow & Co and 1 more brand match you'


def test_monthly_says_pitches_are_back_in_the_body():
    ctx = email_context('', _picks(), 'fitness', monthly=True)
    assert ctx['subject'] == 'New brand matches for you this month'
    assert 'free pitches are back' in ctx['intro']
    assert KIND_MONTH in ctx['autopilot']['url']


def test_policy_retires_old_kinds_and_keeps_new_ones_free_only():
    from services.email_policy import decide, RETIRED, FREE_ONLY
    for k in ('polly_intro', 'first_pitch', 'month_report'):
        assert k in RETIRED
        assert decide(None, 1, k, False) == (False, 'retired')
    assert KIND in FREE_ONLY and KIND_MONTH in FREE_ONLY
    assert decide(None, 1, KIND, True) == (False, 'free_only')


def test_second_email_waits_five_days_after_the_first(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services import new_matches_emails as nm

    now = datetime(2026, 12, 17, 16, tzinfo=timezone.utc)
    rows = [{'creator_id': 1, 'creator_niches': [], 'approved_at': now - timedelta(days=12), 'sent_n': 1,
             'last_sent': now - timedelta(days=1)},
            {'creator_id': 2, 'creator_niches': [], 'approved_at': now - timedelta(days=12), 'sent_n': 1,
             'last_sent': now - timedelta(days=6)},
            {'creator_id': 3, 'creator_niches': [], 'approved_at': now - timedelta(days=3), 'sent_n': 0,
             'last_sent': None}]

    class Cur:
        def execute(self, *a): pass
        def fetchall(self): return rows

    class PA:
        @staticmethod
        def utc_now(): return now
        @staticmethod
        def _cursor(conn): return Cur()

    sent = []
    monkeypatch.setattr(nm, '_pa', lambda: PA)
    monkeypatch.setattr(nm, '_send', lambda conn, cid, kind, ref, *a: sent.append((cid, ref)) or {'creator_id': cid})
    nm.email_new_matches(None, now=now)
    assert sent == [(2, 2), (3, 1)]
