""""Generate to the end" for company information A.

The same 10-minute rounds as a manual run; the next round is queued as soon as the
previous one is saved, only while the person keeps the preparation screen open.
Every round is published like a manual one, so the A on screen is the A a draft uses.
"""
import os
from datetime import datetime

VIEWER_SECONDS=120.   # the screen polls every 3s; browsers slow timers in hidden tabs to ~1/min


def max_rounds():return int(os.getenv('COMPANY_INFORMATION_MAX_ROUNDS','8'))


def unchecked_count(requirements):
    """Requirements a round's time limit left unchecked; the next round continues them."""
    return sum(1 for r in requirements or [] if r.get('status')=='budget_exhausted')


def next_round(auto,requirements,at,*,failed=False):
    """(start another round?, reason) for a finished round of "generate to the end"."""
    if not auto or not auto.get('enabled'):return False,auto.get('stopped','user') if auto else 'off'
    if failed:return False,'failed'
    left=unchecked_count(requirements)
    if left==0:return False,'complete'
    seen=auto.get('seen_at')
    if not seen or (at-datetime.fromisoformat(seen)).total_seconds()>VIEWER_SECONDS:return False,'viewer_left'
    if auto.get('round',1)>=max_rounds():return False,'round_limit'
    if auto.get('unchecked') is not None and left>=auto['unchecked']:return False,'no_progress'
    return True,'continue'
