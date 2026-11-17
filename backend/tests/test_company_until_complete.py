"""'Generate to the end': when a finished round starts the next one."""
import unittest
from datetime import datetime, timedelta, timezone

from app.services.company_information import rounds as svc

AT = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


def reqs(unchecked, checked=2):
    return [{'status': 'budget_exhausted'}] * unchecked + [{'status': 'supported'}] * checked


def auto(**kw):
    return {'enabled': True, 'round': 1, 'seen_at': AT.isoformat(), 'unchecked': None, **kw}


class NextRoundTests(unittest.TestCase):
    def test_continues_while_viewed_and_progressing(self):
        self.assertEqual(svc.next_round(auto(), reqs(70), AT), (True, 'continue'))
        self.assertEqual(svc.next_round(auto(round=2, unchecked=70), reqs(40), AT), (True, 'continue'))

    def test_stops_when_everything_is_checked(self):
        self.assertEqual(svc.next_round(auto(), reqs(0), AT), (False, 'complete'))

    def test_stops_when_screen_was_closed(self):
        late = AT + timedelta(seconds=svc.VIEWER_SECONDS + 1)
        self.assertEqual(svc.next_round(auto(), reqs(5), late), (False, 'viewer_left'))
        self.assertEqual(svc.next_round(auto(seen_at=None), reqs(5), AT), (False, 'viewer_left'))

    def test_stops_without_progress(self):
        self.assertEqual(svc.next_round(auto(round=2, unchecked=40), reqs(40), AT), (False, 'no_progress'))

    def test_round_limit(self):
        self.assertEqual(svc.next_round(auto(round=svc.max_rounds()), reqs(5), AT), (False, 'round_limit'))

    def test_failed_or_stopped_round_never_continues(self):
        self.assertEqual(svc.next_round(auto(), reqs(5), AT, failed=True), (False, 'failed'))
        self.assertEqual(svc.next_round(auto(enabled=False, stopped='user'), reqs(5), AT), (False, 'user'))
        self.assertEqual(svc.next_round(None, reqs(5), AT), (False, 'off'))

    def test_unchecked_counts_only_time_limited_items(self):
        rows = [{'status': s} for s in ('budget_exhausted', 'missing_evidence', 'partial', 'budget_exhausted')]
        self.assertEqual(svc.unchecked_count(rows), 2)
