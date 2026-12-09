"""In-app Directory (rank=ugc): brands running UGC ads lead; open gift lists no longer head the results."""
from unittest.mock import patch

import public_routes as pr


class _Stop(Exception):
    pass


def _order_by(query_string, with_params=False):
    seen = []

    class Cur:
        def execute(self, q, p=None):
            if 'FROM pr_brands b' in q and 'ORDER BY' in q:
                seen.append((q, p))
                raise _Stop()

        def fetchall(self):
            return []

        def fetchone(self):
            return None

        def close(self):
            pass

    class Conn:
        def cursor(self, **_):
            return Cur()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    import app as m
    with patch.object(pr, 'get_db_connection', return_value=Conn()), \
         patch('services.roster_demand.ensure_campaign_spotlight_column', lambda *a: None), \
         patch.object(pr, 'reply_evidence', return_value=({}, {'replies': [], 'cold': []}), create=True):
        m.app.test_client().get('/api/public/brands?limit=5' + query_string)
    assert seen, 'brands query not run'
    if with_params:
        return seen[0]
    return seen[0][0].rsplit('ORDER BY', 1)[1]


def test_rank_ugc_leads_with_ugc_ads_not_gift_lists():
    order = _order_by('&rank=ugc')
    assert order.strip().startswith("(b.source = 'meta_ads_library') DESC")
    assert 'spotlighted' not in order and 'is_open' not in order


def test_default_order_unchanged_for_public_site():
    order = _order_by('')
    assert order.strip().startswith('COALESCE(roster_demand.spotlighted, 0) DESC')


def test_ids_filter_limits_to_saved_brands():
    q, params = _order_by('&rank=ugc&ids=12,7,x,30', with_params=True)
    assert 'b.id = ANY(%s)' in q
    assert [12, 7, 30] in params
