"""Whole pizzas count on the business day they are made, not the day they were ordered.

The rule: a preorder placed Monday for Friday counts on Friday.
Toast has no "made" time, so the promised (or estimated fulfillment) time decides the day;
an order without one counts on its Toast business date. Sales still follow Toast's
business date, so a day's pizzas and sales can come from different orders.
"""
from datetime import datetime, timedelta

from .calculations import ET, business_day, parsed

# Preorders placed further ahead than this are not found.
LOOKBACK_DAYS = 14


def made_day(order, closeout, fallback=None):
    stamp = order.get('promisedDate') or order.get('estimatedFulfillmentDate')
    if not stamp and order.get('approvalStatus') == 'FUTURE':
        stamp = order.get('openedDate')
    if stamp:
        try:
            return business_day(parsed(stamp), closeout)
        except (ValueError, TypeError, AttributeError):
            pass
    value = str(order.get('businessDate') or '')
    if len(value) == 8 and value.isdigit():
        try:
            return datetime.strptime(value, '%Y%m%d').date()
        except ValueError:
            pass
    return fallback


def made_hour(order):
    """Local hour the order was due (promised or estimated time), else the hour it was opened."""
    for field in ('promisedDate', 'estimatedFulfillmentDate', 'openedDate'):
        try:
            stamp = parsed(order.get(field))
        except (ValueError, TypeError, AttributeError):
            continue
        if stamp:
            return stamp.astimezone(ET).hour
    return None


def placed_days(day, today):
    """Business dates whose orders can be made on `day`: the lookback, the day, and the next day if it has started."""
    days = [day - timedelta(days=n) for n in range(LOOKBACK_DAYS, -1, -1)]
    return days + [day + timedelta(days=1)] if day < today else days


async def made_on(fetch, day, closeout, today):
    """Orders made on `day`. `fetch(business_date)` returns the orders placed on that date."""
    found, seen = [], set()
    for placed in placed_days(day, today):
        for order in await fetch(placed):
            if not isinstance(order, dict):
                continue
            guid = order.get('guid')
            if guid and guid in seen:
                continue
            if guid:
                seen.add(guid)
            if made_day(order, closeout, placed) == day:
                found.append(order)
    return found


LIMITATION = (f'Whole pizzas count on the day they are made: the promised pickup or delivery day. Preorders placed up to '
              f'{LOOKBACK_DAYS} days earlier are included; sales still count on the day ordered.')
