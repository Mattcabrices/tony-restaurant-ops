"""Whole pizzas count on the day they are made. Synthetic orders only."""
from datetime import date, datetime, timedelta, timezone

import pytest
pytest.importorskip('msal', reason='Operational Windows dependencies required.')

from app.business_lookup import business_lookup
from app.calculations import ET, business_day
from app.pickup_day import LOOKBACK_DAYS, made_day, made_on, placed_days
from app.whole_pizzas import whole_pizza_summary

MAPPING = {'version': 'test-v1', 'items': {'large': {'name': 'Large Cheese', 'size': 'Lrg'}}, 'groups': {'lg': 'Lrg'}}
DAY = date(2026, 10, 30)
NOW = datetime(2026, 11, 2, 12, tzinfo=ET)


def order(guid, placed, pizzas, promised=None, **extra):
    line = {'guid': guid + '-line', 'displayName': 'Large Cheese', 'item': {'guid': 'large'}, 'itemGroup': {'guid': 'lg'}, 'quantity': pizzas}
    value = {'guid': guid, 'businessDate': int(placed.strftime('%Y%m%d')),
             'checks': [{'guid': guid + '-check', 'amount': 20, 'voided': False, 'selections': [line]}], **extra}
    if promised:
        value['promisedDate'] = promised
    return value


# Placed Tuesday for Friday evening; placed Friday for Sunday; an ordinary Friday order.
PREORDER = order('pre', DAY - timedelta(days=3), 2, '2026-10-30T22:00:00+00:00')
LATER = order('later', DAY, 5, '2026-11-01T18:00:00+00:00')
TODAY = order('normal', DAY, 1)
PLACED = {DAY - timedelta(days=3): [PREORDER], DAY: [LATER, TODAY]}


async def fetch(placed):
    return [dict(o) for o in PLACED.get(placed, [])]


def test_made_day_uses_promised_time_then_business_date():
    assert made_day(PREORDER, 4) == DAY
    assert made_day(TODAY, 4) == DAY
    # Before the 4 AM closeout still belongs to the previous business day.
    assert made_day(order('late', DAY, 1, '2026-10-31T07:30:00+00:00'), 4) == DAY
    assert made_day({'approvalStatus': 'FUTURE', 'openedDate': '2026-11-03T20:00:00+00:00'}, 4) == date(2026, 11, 3)
    assert made_day({'promisedDate': 'not a time', 'businessDate': 20261029}, 4) == date(2026, 10, 29)
    assert made_day({}, 4, DAY) == DAY and made_day({}, 4) is None


def test_placed_days_cover_lookback_and_started_next_day():
    days = placed_days(DAY, date(2026, 11, 2))
    assert days[0] == DAY - timedelta(days=LOOKBACK_DAYS) and days[-2:] == [DAY, DAY + timedelta(days=1)]
    assert placed_days(DAY, DAY)[-1] == DAY


@pytest.mark.asyncio
async def test_preorder_counts_on_pickup_day_only():
    made = await made_on(fetch, DAY, 4, NOW.date())
    assert sorted(o['guid'] for o in made) == ['normal', 'pre']
    sunday = await made_on(fetch, date(2026, 11, 1), 4, NOW.date())
    assert [o['guid'] for o in sunday] == ['later']
    assert await made_on(fetch, DAY - timedelta(days=3), 4, NOW.date()) == []


@pytest.mark.asyncio
async def test_same_order_from_two_reads_is_counted_once_and_undated_orders_stay_put():
    async def twice(placed):
        return [dict(PREORDER), {'checks': []}] if placed in (DAY - timedelta(days=3), DAY) else []
    made = await made_on(twice, DAY, 4, NOW.date())
    assert [o.get('guid') for o in made] == ['pre', None]


@pytest.mark.asyncio
async def test_pickup_summary_counts_preorders_and_flags_nothing():
    made = await made_on(fetch, DAY, 4, NOW.date())
    result = whole_pizza_summary(made, DAY, NOW, 4, mapping=MAPPING, pickup=True)
    assert result['quantity'] == 3 and result['issues'] == {}
    assert result['calculation_version'] == 'whole-pizza-v4-pickup-day'
    assert any('day they are made' in x for x in result['limitations'])
    # Handed every order anyway, the summary still skips ones made on another day.
    every = [PREORDER, LATER, TODAY]
    assert whole_pizza_summary(every, DAY, NOW, 4, mapping=MAPPING, pickup=True)['quantity'] == 3
    old = whole_pizza_summary([LATER, TODAY], DAY, NOW, 4, mapping=MAPPING)
    assert old['quantity'] == 6 and old['calculation_version'] == 'whole-pizza-v3-check-family'


class Toast:
    def __init__(self):
        self.calls = []

    async def get(self, path, params=None, **kwargs):
        if path.startswith('/menus/'):
            return {'menus': [{'guid': 'lg', 'name': 'Large Pizzas'}]}
        self.calls.append(params['businessDate'])
        return await fetch(datetime.strptime(params['businessDate'], '%Y%m%d').date())


@pytest.mark.asyncio
async def test_live_lookup_counts_pizzas_by_pickup_day_and_sales_by_order_day(db, monkeypatch):
    monkeypatch.setattr('app.whole_pizzas.load_mapping', lambda: (MAPPING, 'abc'))
    toast = Toast()
    pizzas = await business_lookup(db, toast, None, 'whole_pizzas', DAY.isoformat(), DAY.isoformat(), dimension='Lrg', now=NOW)
    assert pizzas['sources'][1]['full_period_total'] == 3
    # Each business date is read once, the day itself included.
    assert len(toast.calls) == len(set(toast.calls)) == LOOKBACK_DAYS + 2
    orders = await business_lookup(db, Toast(), None, 'orders', DAY.isoformat(), DAY.isoformat(), now=NOW)
    assert orders['sources'][1]['full_period_total'] == 2


@pytest.mark.asyncio
async def test_nightly_collection_saves_pickup_day_count(tmp_path, monkeypatch):
    from app.corner.collect import collect_toast
    from app.corner.item_quality import latest_counts
    from app.corner.store import CornerStore
    monkeypatch.setattr('app.whole_pizzas.load_mapping', lambda: (MAPPING, 'abc'))
    day = business_day(datetime.now(timezone.utc), 4) - timedelta(days=2)
    stamp = datetime.combine(day, datetime.min.time(), ET).replace(hour=18).isoformat()
    placed = {day - timedelta(days=2): [order('pre', day - timedelta(days=2), 4, stamp)], day: [order('normal', day, 1)]}
    reads = []

    class Source:
        def __init__(self, *args, **kwargs):
            pass

        def config(self):
            return {'restaurant_guid': 'synthetic'}

        async def get(self, path, *args, **kwargs):
            if path.startswith('/restaurants/'):
                return {'general': {'closeoutHour': 4}}
            return {} if path.startswith('/menus/') else []

        async def orders(self, requested):
            reads.append(requested)
            return [dict(o) for o in placed.get(requested, [])]

    monkeypatch.setattr('app.corner.collect.Toast', Source)
    store = CornerStore(tmp_path / 'corner')
    await collect_toast(store, object(), day.isoformat(), day.isoformat())
    row = latest_counts(store)[0]
    assert row['day'] == day.isoformat() and row['quantity'] == 5 and row['calculation_version'] == 'whole-pizza-v4-pickup-day'
    assert len(reads) == len(set(reads))


@pytest.mark.asyncio
async def test_shifts_follow_the_due_time_and_add_up_to_the_day():
    # Entered at noon for 6 PM: the night shift makes it.
    entered_early = order('early', DAY, 4, '2026-10-30T22:00:00+00:00', openedDate='2026-10-30T16:00:00+00:00')
    lunch = order('lunch', DAY, 1, openedDate='2026-10-30T16:00:00+00:00')
    after_midnight = order('late', DAY, 1, openedDate='2026-10-31T04:30:00+00:00')
    result = whole_pizza_summary([PREORDER, LATER, TODAY, entered_early, lunch, after_midnight], DAY, NOW, 4, mapping=MAPPING, pickup=True)
    assert {k: v['Lrg'] for k, v in result['by_shift'].items()} == {'morning (before 4 PM)': 1, 'night (4 PM to close)': 7, 'time unknown': 1}
    assert sum(v['all'] for v in result['by_shift'].values()) == result['quantity'] == 9
