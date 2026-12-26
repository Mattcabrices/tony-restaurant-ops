"""Item tips and sales shares. Synthetic orders only."""
from datetime import date, datetime, timedelta, timezone

import pytest
pytest.importorskip('msal', reason='Operational Windows dependencies required.')

pytestmark = pytest.mark.usefixtures('sample_restaurant')

from app.order_lookup import OrderCache, OrderLookup
from app.providers import ProviderError
from app.reports import Reports
from app.toast_history import ToastHistory
from app.toast_query import ToastExplorer

NOW = datetime(2026, 11, 10, 16, tzinfo=timezone.utc)
DINE, TOGO, T12, T5 = (f'{i}{i}{i}{i}{i}{i}{i}{i}-1111-4111-8111-111111111111' for i in range(1, 5))
LABELS = {DINE: {'guid': DINE, 'name': 'Dine In', 'behavior': 'DINE_IN'}, TOGO: {'guid': TOGO, 'name': 'Take Out', 'behavior': 'TAKE_OUT'},
          T12: {'guid': T12, 'name': '12'}, T5: {'guid': T5, 'name': '5'}}


def line(guid, name, price, quantity=1, **extra):
    return {'guid': guid, 'displayName': name, 'quantity': quantity, 'price': price, 'preDiscountPrice': price, 'tax': 0, **extra}


def order(guid, day, hour, lines, tip=0, table=None, option=DINE, server='mor', guests=2, kind='CREDIT', **extra):
    amount = sum(x['price'] for x in lines)
    return {'guid': guid, 'businessDate': int(day.replace('-', '')), 'openedDate': f'{day}T{hour:02}:00:00-05:00', 'closedDate': f'{day}T{hour:02}:50:00-05:00',
            'diningOption': {'guid': option}, 'source': 'In Store', 'server': {'guid': server}, 'numberOfGuests': guests,
            **({'table': {'guid': table}} if table else {}),
            'checks': [{'guid': guid + 'c', 'amount': amount, 'totalAmount': amount, 'taxAmount': 0, 'selections': lines,
                        'payments': [{'guid': guid + 'p', 'type': kind, 'paymentStatus': 'CAPTURED', 'amount': amount, 'tipAmount': tip}]}], **extra}


DAYS = {
    '2026-11-04': [order('a', '2026-11-04', 12, [line('a1', '20 Wings', 30), line('a2', 'House Salad', 10)], tip=8, table=T12),
                   order('b', '2026-11-04', 18, [line('b1', '20 Wings', 60, 2)], tip=12, table=T5, server='sam')],
    '2026-11-05': [order('c', '2026-11-05', 19, [line('c1', 'House Salad', 100)], tip=0, option=TOGO, kind='CASH')],
}


class Toast:
    def __init__(self, days=DAYS, down=()):
        self.days, self.down, self.calls = days, down, []

    async def get(self, path, params=None, ttl=0):
        self.calls.append((path, (params or {}).get('businessDate')))
        if path.endswith('/employees'):
            return [{'guid': 'mor', 'firstName': 'Morgan', 'lastName': 'Synthetic'}, {'guid': 'sam', 'firstName': 'Sam', 'lastName': 'Synthetic'},
                    {'guid': 'sam2', 'firstName': 'Sam', 'lastName': 'Other'}]
        if path.endswith('/menus'):
            return {'menus': []}
        if path.startswith('/config/'):
            return LABELS[path.rsplit('/', 1)[1]]
        key = params['businessDate']
        day = f'{key[:4]}-{key[4:6]}-{key[6:]}'
        if day in self.down:
            raise ProviderError('down')
        return self.days.get(day, []) if params['page'] == 1 else []


@pytest.fixture
def reports(tmp_path):
    def make(toast=None):
        toast = toast or Toast()
        return Reports(ToastExplorer(toast, ToastHistory(tmp_path / 'history')), OrderLookup(toast, None, OrderCache(tmp_path / 'cache.sqlite3')))
    return make


def item(name, start='2026-11-04', end='2026-11-05'):
    return {'item': name, 'start': start, 'end': end}


def by(field, value='', start='2026-11-04', end='2026-11-05', low=0, high=24):
    return {'by': field, 'value': value, 'start': start, 'end': end, 'start_hour': low, 'end_hour': high}


async def test_tips_made_off_an_item_use_its_share_of_each_check(reports):
    wings = (await reports().item(item('20 wings'), now=NOW))['toast']
    assert wings['quantity'] == 3 and wings['sales'] == 90 and wings['percent_of_all_item_sales'] == 45
    assert wings['tips']['tips_from_this_item'] == 18  # 8 x 30/40, plus all 12.
    assert wings['tips']['whole_tips_on_checks_with_it'] == 20 and wings['tips']['exact']
    assert wings['tips']['percent_of_all_tips'] == 90 and wings['tips']['tip_per_unit'] == 6
    assert wings['tips']['tip_percent_on_checks_with_it'] == 20
    assert wings['tips']['tip_percent_on_other_checks'] is None  # Cash records no tip: unknown, not 0%.
    salad = (await reports().item(item('salads'), now=NOW))['toast']
    assert salad['tips']['tips_from_this_item'] == 2  # Items add up to every tip.


async def test_item_that_did_not_sell_offers_similar_names_and_modifiers(reports):
    days = {'2026-11-04': [order('a', '2026-11-04', 12, [line('a1', 'House Salad', 10, modifiers=[{'guid': 'm', 'displayName': 'Add Shrimp', 'quantity': 1, 'price': 4}])])]}
    found = (await reports(Toast(days)).item(item('shrimp', end='2026-11-04'), now=NOW))['toast']
    assert found['matched'] is False and found['sold_as_a_modifier'] == {'times': 1, 'names': ['Add Shrimp'], 'on_items': ['House Salad']}
    found = (await reports(Toast(days)).item(item('garden salad', end='2026-11-04'), now=NOW))['toast']
    assert found['similar_names'] == ['House Salad'] and 'quantity' not in found


async def test_table_share_of_all_and_of_dine_in(reports):
    answer = (await reports().by(by('table', 'table 12'), now=NOW))['toast']
    assert answer['selected']['net_sales'] == 40 and answer['selected']['percent_of_all_sales'] == 20
    assert answer['selected']['percent_of_dine_in_sales'] == 40 and (answer['rank'], answer['ranked_out_of']) == (2, 2)
    assert answer['orders_without_one']['net_sales'] == 100
    everything = (await reports().by(by('table'), now=NOW))['toast']
    assert [g['table'] for g in everything['groups']] == ['5', '12'] and everything['total_net_sales'] == 200
    missing = (await reports().by(by('table', '99'), now=NOW))['toast']
    assert missing['matched'] is False and missing['choices'] == ['5', '12']


async def test_server_first_name_hours_and_tip_percent(reports):
    morgan = (await reports().by(by('server', 'morgan'), now=NOW))['toast']['selected']
    assert morgan['server'] == 'Morgan Synthetic' and morgan['tips'] == 8 and morgan['tip_percent'] == 20
    assert morgan['sales_per_guest'] == 35 and morgan['median_minutes_open'] == 50
    evening = (await reports().by(by('channel', low=16, high=21), now=NOW))['toast']
    assert evening['total_net_sales'] == 160 and {g['channel']: g['net_sales'] for g in evening['groups']} == {'Dine-in': 60, 'Regular takeout': 100}


async def test_failed_or_empty_day_is_named_and_never_called_complete(reports):
    answer = (await reports(Toast(down={'2026-11-05'})).by(by('day', end='2026-11-06'), now=NOW))['toast']
    assert not answer['coverage']['complete'] and answer['coverage']['missing_dates'] == ['2026-11-05', '2026-11-06']
    assert answer['covered_days'] == 1 and answer['total_net_sales'] == 100
    down = (await reports(Toast(down={'2026-11-05'})).item(item('wings', start='2026-11-05'), now=NOW))['toast']
    assert down['error'] and 'quantity' not in down


async def test_saved_days_are_not_read_again_and_agree_with_live(reports):
    first = await reports().item(item('20 wings'), now=NOW)
    toast = Toast()
    again = await reports(toast).item(item('20 wings'), now=NOW)
    assert not [c for c in toast.calls if c[0].endswith('ordersBulk')]
    assert first == again


async def test_clover_dates_are_separate_and_say_what_was_not_recorded(reports, tmp_path):
    old = {'pos': 'Clover', 'id': 'x', 'status': 'ok', 'opened': '2026-07-19 18:00', 'date': '2026-07-19', 'channel': 'Dine In',
           'checks': [{'items': [{'item': 'Lrg Cheese', 'qty': 1, 'price': 20, 'whole_pizza': 'Lrg'}, {'item': 'Coke', 'qty': 1, 'price': 3},
                                 {'item': 'Lrg Cheese', 'qty': 1, 'price': 20, 'voided': True}]}]}
    toast = Toast({'2026-07-20': [order('n', '2026-07-20', 18, [line('n1', 'Large Cheese', 25)], table=T5)]})
    report = reports(toast)
    report.lookup.cache.put('Clover', date(2026, 7, 19), [old])
    both = await report.item(item('large cheese', '2026-07-19', '2026-07-20'), now=NOW)
    assert both['clover']['quantity'] == 1 and both['clover']['gross_line_sales'] == 20 and 'sales' not in both['clover']
    assert both['toast']['quantity'] == 1 and both['toast']['sales'] == 25
    assert '2026-07-20' in both['clover']['tips']['error']
    split = await report.by(by('channel', start='2026-07-19', end='2026-07-20'), now=NOW)
    assert split['clover']['groups'][0]['gross_line_sales'] == 23 and split['toast']['total_net_sales'] == 25
    table = await report.by(by('table', start='2026-07-19', end='2026-07-19'), now=NOW)
    assert 'did not record the table' in table['clover']['error'] and 'toast' not in table


async def test_future_and_oversized_ranges_are_refused(reports):
    with pytest.raises(ValueError):
        await reports().item(item('wings', '2026-12-01', '2026-12-02'), now=NOW)
    with pytest.raises(ValueError):
        await reports().by(by('day', start='2024-01-01'), now=NOW)
    today = (await reports().by(by('day', start='2026-11-04', end='2026-11-30'), now=NOW))['toast']
    assert today['coverage']['end'] == '2026-11-10' and today['coverage']['today_is_partial']


async def test_split_line_with_unknown_quantity_is_reported_as_approximate(reports):
    days = {'2026-11-04': [order('a', '2026-11-04', 12, [line('a1', '20 Wings', 30), line('a2', '20 Wings', 15, .5, splitOrigin={'guid': 'gone'})])]}
    found = (await reports(Toast(days)).item(item('wings', end='2026-11-04'), now=NOW))['toast']
    assert found['quantity'] is None and found['quantity_of_known_lines'] == 1 and found['sales'] == 45


# --- December 24, 2026 independent review
async def test_early_copy_is_reread_kept_when_toast_is_empty_and_flagged_when_unread(reports, tmp_path):
    history = ToastHistory(tmp_path / 'history')
    day = date(2026, 11, 4)
    soon = datetime(2026, 11, 5, 10, tzinfo=timezone.utc)
    history.capture([{**DAYS['2026-11-04'][0]}], day, soon, 4, LABELS, {})
    later = datetime(2026, 12, 20, 16, tzinfo=timezone.utc)
    fresh = (await reports().by(by('day', end='2026-11-04'), now=later))['toast']
    assert fresh['total_orders'] == 2 and 'saved_before_final_tips' not in fresh['coverage']
    history.capture([{**DAYS['2026-11-04'][0]}], day, soon, 4, LABELS, {})
    for toast in (Toast(days={}), Toast(down=('2026-11-04',))):
        kept = (await reports(toast).by(by('day', end='2026-11-04'), now=later))['toast']
        assert kept['total_orders'] == 1 and kept['coverage']['complete'] and kept['coverage']['saved_before_final_tips'] == ['2026-11-04']
    assert history.read('orders', day, day, 4)[1][0]['confirmed'] == 1
    assert history.capture([], day, later, 4, LABELS, {})['changed'] is False


@pytest.mark.parametrize('broken', ['/menus', '/config'])
async def test_a_day_is_not_saved_while_names_cannot_be_read(reports, tmp_path, broken):
    class Partly(Toast):
        async def get(self, path, params=None, ttl=0):
            if path.startswith(broken):
                raise ProviderError('HTTP 503')
            return await super().get(path, params, ttl)
    await reports(Partly()).by(by('table'), now=NOW)
    assert ToastHistory(tmp_path / 'history').read('orders', date(2026, 11, 4), date(2026, 11, 5), 4)[1] == []
    assert (await reports().by(by('table', '12'), now=NOW))['toast']['matched']


async def test_deleted_table_does_not_block_saving_forever():
    from app.toast_labels import names_pending, resolve_labels

    async def gone(path, ttl=0):
        raise ProviderError('Toast unavailable (HTTP 404).')
    known, orders = {}, [{'table': {'guid': T12}}]
    await resolve_labels(gone, orders, known)
    assert not names_pending(orders, known) and names_pending(orders, {})


async def test_hour_window_shares_name_their_base(reports):
    evening = (await reports().by(by('table', '5', low=16, high=21), now=NOW))['toast']
    assert evening['selected']['percent_of_all_sales'] == 37.5 and evening['selected']['percent_of_all_hours_sales'] == 30.0
    assert evening['all_hours_net_sales'] == 200 and 'in those hours' in evening['say']


async def test_partial_periods_and_today_are_not_best_worst_or_averaged(reports):
    days = {f'2026-11-{d:02}': [order(f'o{d}', f'2026-11-{d:02}', 12, [line(f'l{d}', '20 Wings', 100, 10)])] for d in range(4, 11)}
    now = datetime(2026, 11, 11, 12, tzinfo=timezone.utc)  # Wednesday morning, nothing sold yet.
    days['2026-11-11'] = [order('t', '2026-11-11', 6, [line('t1', '20 Wings', 10)])]
    report = reports(Toast(days=days))
    wings = (await report.item(item('wings', end='2026-11-11'), now=now))['toast']
    assert wings['average_per_finished_day'] == 10
    assert next(r for r in wings['by_weekday'] if r['weekday'] == 'Wednesday')['per_day'] == 10
    weeks = (await report.by(by('week', end='2026-11-11'), now=now))['toast']
    assert weeks['lowest']['week'] == '2026-11-04' and weeks['highest_and_lowest_leave_out'] == ['2026-11-11'] and weeks['groups'][1]['partial']
    daily = (await report.by(by('day', end='2026-11-11'), now=now))['toast']
    assert daily['lowest']['day'] != '2026-11-11'
    hour = (await report.by(by('hour', '12 PM', end='2026-11-10'), now=now))['toast']
    month = (await report.by(by('month', 'November', end='2026-11-10'), now=now))['toast']
    friday = (await report.by(by('weekday', 'fridays', end='2026-11-10'), now=now))['toast']
    assert hour['matched'] and month['selected']['days_covered'] == 7 and friday['selected']['weekday'] == 'Friday'


def test_long_daily_lists_keep_the_newest_days():
    rows = [{'day': (date(2026, 7, 20) + timedelta(days=i)).isoformat(), 'net_sales': 1.0, 'channel': 'dine_in', 'order_key': str(i)} for i in range(100)]
    out = Reports.groups(rows, 'day', '', [r['day'] for r in rows], 'gross_line_sales')
    assert out['groups'][-1]['day'] == '2026-10-27' and out['groups_omitted'] == 20 and 'earliest' in out['groups_omitted_are']


async def test_tips_on_checks_without_items_are_named(reports):
    days = {'2026-11-04': [order('a', '2026-11-04', 12, [line('a1', '20 Wings', 30)], tip=8), order('x', '2026-11-04', 13, [], tip=50)]}
    tips = (await reports(Toast(days=days)).item(item('wings', end='2026-11-04'), now=NOW))['toast']['tips']
    assert tips['tips_from_this_item'] == 8 and tips['all_tips_in_period'] == 58 and tips['tips_not_tied_to_any_item'] == 50


def test_a_split_pizza_counts_every_check_it_was_paid_on():
    from app.reports import Chosen, tip_section
    from app.toast_query import parents_of
    pizza = {'check_key': 'c1', 'split_checks': 'c1 c2', 'allocated_tip': 5.0, 'quantity': 1}
    checks = [{'check_key': k, 'tips': t, 'tip_base': 10, 'channel': 'dine_in'} for k, t in (('c1', 2.0), ('c2', 3.0), ('c3', 1.0))]
    tips = tip_section(Chosen([pizza]), checks, [pizza, {'allocated_tip': 1.0}])
    assert tips['checks_with_it'] == 2 and tips['whole_tips_on_checks_with_it'] == 5 and parents_of(pizza, 'check_key') == {'c1', 'c2'}


async def test_one_person_with_two_records_can_be_excluded(reports):
    from app.toast_query import resolve_servers
    from app.toast_query_contracts import ToastQuery
    query = ToastQuery.model_validate({'dataset': 'orders', 'start': '2026-11-04', 'end': '2026-11-04', 'measures': [{'op': 'count', 'field': '*'}],
                                       'filters': [{'field': 'server', 'op': 'ne', 'value': 'Ann Lee'}]})
    resolve_servers(query, {'Staff 1': 'Ann Lee', 'Staff 2': 'Ann Lee', 'Staff 3': 'Bo Ray'})
    assert query.filters[0].op == 'not_in' and set(query.filters[0].value) == {'Staff 1', 'Staff 2'}


def test_beer_is_not_root_beer():
    from app.item_names import matches
    assert not matches('beer', 'Barqs Root Beer', 'Soda') and matches('root beer', 'Barqs Root Beer', 'Soda') and matches('beer', 'Miller Lite', 'Draft Beer')


async def test_hours_accept_minutes(reports):
    def at(day, clock, guid, price):
        return order(guid, day, 18, [line(guid + '1', 'House Salad', price)], openedDate=f'{day}T{clock}:00-05:00')
    days = {'2026-11-04': [at('2026-11-04', '16:10', 'a', 1), at('2026-11-04', '19:23', 'b', 10), at('2026-11-04', '19:24', 'c', 100)]}

    async def total(low, high):
        return (await reports(Toast(days)).by(by('channel', end='2026-11-04', low=low, high=high), now=NOW))['toast']['total_net_sales']
    assert await total('16', '19:24') == 11 and await total('16:11', '20') == 110 and await total(16, 21) == 111 and await total('0', '24') == 111
    for low, high in (('7 PM', '24'), ('16', '19:75'), ('20', '16'), ('0', '28:01')):
        with pytest.raises(ValueError):
            await total(low, high)
