"""Ready-made answers to common sales questions, computed in code from the shared Toast rows.

"How many tips did we make off X?", "what percent of sales is table 12?", "when does Y sell?"
Read-only. Clover (before the configured Toast start) is always a separate section: its gross line sales and
Toast net sales are different measures and are never added together.
"""
import json
import calendar as months
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median

from .calculations import ET, business_day, closed_holiday, parsed, reporting_week_start
from .item_names import closest, matches, pizza_size
from .order_lookup import toast_start
from .pmix import product
from .providers import ProviderError
from .sales_breakdown import LABELS
from .toast_projection import daypart

LABELS = {**LABELS, 'marketplace_or_delivery': 'Delivery and delivery apps'}
MAX_DAYS = 400
OUTPUT_CHARS = 26000
WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
GROUPS = ('table', 'server', 'channel', 'daypart', 'hour', 'weekday', 'day', 'week', 'month', 'revenue_center')
ABSENT = {'table': 'No table', 'revenue_center': 'No revenue center', 'server': 'No server'}
TIP_NOTE = 'Tips are card and gift-card tips recorded in Toast, less refunded tips. Cash tips and tips paid inside DoorDash or Uber are not recorded, so real tips are higher.'
CLOVER_CHANNELS = {'dine in': 'dine_in', 'togo': 'regular_takeout', 'to go': 'regular_takeout', 'popmenu pickup': 'online_takeout',
                   'uber': 'marketplace_or_delivery', 'doordash': 'marketplace_or_delivery', 'grubhub': 'marketplace_or_delivery',
                   'popmenu delivery': 'marketplace_or_delivery', 'ezcater': 'ezcater'}

ITEM_REPORT = {'type': 'function', 'name': 'get_item_report', 'strict': True,
    'description': 'Everything about one menu item or kind of item over any dates: quantity, sales, share of item sales, orders, the tips made off it (its share of each tip by price, and all tips on checks that had it), tip percent with and without it, when and how it sells (daypart, channel, weekday, day or week) and what guests order with it. Use for "how many tips did we make off X", "what percent of sales is X", "what sells with X", "when do we sell the most X".',
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['item', 'start', 'end'],
        'properties': {'item': {'type': 'string', 'description': 'Menu words, e.g. large cheese, wings, 20 wings, house salad. Sizes and plurals are understood.'},
            'start': {'type': 'string', 'description': 'YYYY-MM-DD'}, 'end': {'type': 'string', 'description': 'YYYY-MM-DD inclusive'}}}}

SALES_BY = {'type': 'function', 'name': 'get_sales_by', 'strict': True,
    'description': 'Sales split by table, server, channel, daypart, hour, weekday, day, week, month or revenue_center over any dates: net sales, percent of all sales, percent of dine-in sales, orders, average order, guests, tips, tip percent, median minutes open. Use for "what percentage of sales belong to this table", "who sold the most", "which server gets the best tips", "busiest hour", "lunch versus dinner". value picks one table, person or group and says its rank.',
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['by', 'start', 'end', 'value', 'start_hour', 'end_hour'],
        'properties': {'by': {'type': 'string', 'enum': list(GROUPS)},
            'start': {'type': 'string', 'description': 'YYYY-MM-DD'}, 'end': {'type': 'string', 'description': 'YYYY-MM-DD inclusive'},
            'value': {'type': 'string', 'description': 'One table number, server first or full name, channel or other group; empty for all'},
            'start_hour': {'type': 'string', 'description': 'Local time the order was opened, as HH or HH:MM; 0 for all day; 4 PM is 16; 4:30 PM is 16:30'},
            'end_hour': {'type': 'string', 'description': 'Exclusive end time, HH or HH:MM; 24 for all day; a 7:24 PM clock-out is 19:24. After midnight is 25-28 (1 AM = 25)'}}}}


def clock_minutes(value, default):
    """'16', 16 or '19:24' as minutes after midnight."""
    text = str(default if value is None or value == '' else value).strip()
    match = re.fullmatch(r'(\d{1,2})(?::([0-5]\d))?', text)
    if not match:
        raise ValueError('Write times as HH or HH:MM on a 24-hour clock. 4 PM is 16; 7:24 PM is 19:24.')
    return int(match[1]) * 60 + int(match[2] or 0)


def cash(value):
    return None if value is None else round(float(value) + 0.0, 2)


def percent(part, whole):
    return round(100 * part / whole, 1) if whole and part is not None else None


APPS = {'delivery', 'marketplace_takeout', 'ezcater'}
SYSTEM_SERVER = re.compile(r'\b(default|online ordering|kiosk|system|api)\b', re.I)


def tips_of(rows):
    """(tips, tip percent, orders whose tip is not recorded). A delivery-app order showing $0 is unknown, not a guest who left nothing."""
    unknown = [r for r in rows if r.get('tips') is None or r.get('tip_base') is None or (not r['tips'] and r.get('channel') in APPS)]
    skip = {id(r) for r in unknown}
    known = [r for r in rows if id(r) not in skip]
    base = sum(r['tip_base'] for r in known)
    tips = sum(r['tips'] for r in known)
    return cash(tips) if known else None, percent(tips, base) if base >= 20 else None, len(unknown)


def add(rows, field):
    """(total or None when any row is unknown, total of the known rows)."""
    known = [r[field] for r in rows if r.get(field) is not None]
    return (sum(known) if len(known) == len(rows) else None), sum(known)


def split_dates(start, end, now, closeout):
    """((clover first, last) or None, (toast first, last) or None)."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    today = business_day(now, closeout)
    if first > last or (last - first).days >= MAX_DAYS:
        raise ValueError(f'Use 1-{MAX_DAYS} days, start before end.')
    if first > today:
        raise ValueError('These are actual sales, so dates cannot be in the future. Use get_booked_orders for bookings.')
    last = min(last, today)
    start_day = toast_start()
    old = (first, min(last, start_day - timedelta(days=1))) if first < start_day else None
    new = (max(first, start_day), last) if last >= start_day else None
    return old, new


def coverage(facts, first, last, today):
    """The few facts about completeness an answer needs."""
    missing = facts['missing']
    out = {'start': first.isoformat(), 'end': last.isoformat(), 'days': (last - first).days + 1,
           'complete': not missing and not facts['error'], 'missing_days': len(missing), 'missing_dates': missing[:40]}
    if facts['closed']:
        out['closed_holidays'] = facts['closed']
    if last == today:
        out['today_is_partial'] = True
    if facts.get('early'):
        out['saved_before_final_tips'] = facts['early'][:20]
        out['note'] = 'Those days were saved soon after closing and not read again, so later tip or refund changes may be missing.'
    if missing:
        out['say'] = 'Figures cover only the days that were read. Name the missing dates; do not present these as full-period totals.'
    return out


def fit(result):
    """Drop the least useful detail first, never cut a record in half."""
    def large():
        return len(json.dumps(result, default=str)) > OUTPUT_CHARS
    for section in [s for s in result.values() if isinstance(s, dict)]:
        for key in ('by_day', 'by_week', 'groups', 'often_ordered_with', 'names'):
            rows = section.get(key)
            before = len(rows) if isinstance(rows, list) else 0
            dated = before and any(k in rows[0] for k in ('day', 'week', 'month'))
            while before and len(rows) > 5 and large():
                rows.pop(0 if dated else -1)  # Of dates, the newest matter most.
            if before and len(rows) != before:
                section[key + '_omitted'] = section.get(key + '_omitted', 0) + before - len(rows)
                if dated:
                    section[key + '_omitted_are'] = 'the earliest dates'
    return result


def finished_days(days, today):
    """Days to average over: today is still filling up, unless it is all there is."""
    return [d for d in days if d != today] or list(days)


def period_days(field, key):
    """Open days in the week or month a row stands for."""
    first = date.fromisoformat(key if field == 'week' else key + '-01')
    length = 7 if field == 'week' else months.monthrange(first.year, first.month)[1]
    return {d.isoformat() for d in (first + timedelta(days=i) for i in range(length)) if not closed_holiday(d)}


def calendar(rows, field, days, today=None):
    """Per weekday, day or week. Averages use the finished days actually covered."""
    out = []
    full = finished_days(days, today)
    if field == 'weekday':
        seen = Counter(date.fromisoformat(d).strftime('%A') for d in full)
        for name in WEEKDAYS:
            mine = [r for r in rows if r['weekday'] == name and r['day'] in full]
            if seen[name]:
                quantity, sales = add(mine, 'quantity')[1], add(mine, 'price')[1]
                out.append({'weekday': name, 'days': seen[name], 'quantity': round(quantity, 2), 'per_day': round(quantity / seen[name], 1), 'sales': cash(sales)})
        return out
    groups = defaultdict(list)
    for r in rows:
        groups[r['day'] if field == 'day' else reporting_week_start(date.fromisoformat(r['day']), 2).isoformat()].append(r)
    out = [{field: k, 'quantity': round(add(v, 'quantity')[1], 2), 'sales': cash(add(v, 'price')[1])} for k, v in sorted(groups.items())]
    for row in out if field == 'week' else ():
        whole = period_days('week', row['week'])
        if whole - set(d for d in days if d != today):
            row['partial_week_days'] = len(whole & set(days))
    return out


def together(rows, chosen, total_orders):
    """Other items on the same orders, with how much more often than usual."""
    baskets, picked = defaultdict(set), set()
    for r in rows:
        if r in chosen:
            continue
        baskets[r['item']].add(r['order_key'])
    for r in chosen.values:
        picked.add(r['order_key'])
    out = []
    for name, orders in baskets.items():
        both = len(orders & picked)
        if name and both >= 3:
            usual = len(orders) / total_orders
            out.append({'item': name, 'orders_with_both': both, 'percent_of_these_orders': percent(both, len(picked)),
                        'times_usual': round(both / len(picked) / usual, 1)})
    return sorted(out, key=lambda r: (-r['orders_with_both'], r['item']))[:12]


class Chosen:
    """Rows by identity: two identical lines are still two lines."""
    def __init__(self, values):
        self.values, self.ids = values, {id(v) for v in values}

    def __contains__(self, row):
        return id(row) in self.ids


def item_section(rows, query, days, sales_label, today=None):
    """Shared by Toast and Clover rows: quantity, sales, share, timing, companions."""
    chosen = Chosen([r for r in rows if r['item'] and matches(query, r['item'], r.get('menu_group') or '', r.get('item_kind') == 'whole_pizza' or r.get('item_kind') in (None, 'other') and bool(pizza_size(r['item'])))])
    if not chosen.values:
        top = Counter()
        for r in rows:
            top[r['item'] or '(unnamed)'] += r['quantity'] or 0
        return chosen, {'matched': False, 'similar_names': closest(query, [name for name, _ in top.most_common()]),
                        'say': 'No item sold in these dates matched those words. Try a similar name before saying none sold.'}
    quantity, seen_quantity = add(chosen.values, 'quantity')
    sales, seen_sales = add(chosen.values, 'price')
    everything = add(rows, 'price')[1]
    orders = {r['order_key'] for r in chosen.values}
    all_orders = {r['order_key'] for r in rows}
    full = set(finished_days(days, today))
    names = defaultdict(list)
    for r in chosen.values:
        names[(r['item'], r.get('menu_group'))].append(r)
    out = {'matched': True, 'quantity': None if quantity is None else round(quantity, 2),
           sales_label: cash(sales), 'percent_of_all_item_sales': percent(seen_sales, everything),
           'orders_with_it': len(orders), 'percent_of_orders': percent(len(orders), len(all_orders)),
           'average_per_finished_day': round(add([r for r in chosen.values if r['day'] in full], 'quantity')[1] / len(full), 1) if full else None,
           'names': sorted(({'item': k[0], **({'menu_group': k[1]} if k[1] else {}), 'quantity': round(add(v, 'quantity')[1], 2), 'sales': cash(add(v, 'price')[1])}
                            for k, v in names.items()), key=lambda r: (-r['quantity'], r['item']))[:25],
           'names_counted': len(names)}
    sizes = [(product(r['item']), r['quantity']) for r in chosen.values]
    if any(kind for (kind, _), _ in sizes):
        out['wing_or_finger_pieces'] = round(sum(q * size for (_, size), q in sizes if size and q is not None))
        unsized = sum(1 for (kind, size), q in sizes if kind and (not size or q is None))
        if unsized:
            out['lines_with_unknown_piece_count'] = unsized
        out['quantity_means'] = 'orders of wings/fingers as rung in; pieces are separate'
    if any(r.get('item_kind') == 'whole_pizza' for r in chosen.values):
        out['pizza_note'] = 'Pizzas here count on the day ordered. For pizzas made on a day (preorders on their pickup day) use get_operator_sales whole_pizzas; the two can differ.'
    if quantity is None:
        out.update(quantity_of_known_lines=round(seen_quantity, 2), lines_with_unknown_quantity=sum(r['quantity'] is None for r in chosen.values),
                   say='Some lines were split across checks and could not be counted exactly; give the known quantity as approximate.')
    if sales is None:
        out['sales_of_known_lines'] = cash(seen_sales)
    for field, key in (('daypart', 'by_daypart'), ('channel', 'by_channel')):
        parts = defaultdict(list)
        for r in chosen.values:
            parts[r.get(field) or 'unknown'].append(r)
        out[key] = sorted(({field: LABELS.get(k, k), 'quantity': round(add(v, 'quantity')[1], 2), 'sales': cash(add(v, 'price')[1]),
                            'percent_of_quantity': percent(add(v, 'quantity')[1], seen_quantity)} for k, v in parts.items()), key=lambda r: -r['quantity'])
    if len(days) > 6:
        out['by_weekday'] = calendar(chosen.values, 'weekday', days, today)
    if len(days) > 1:
        out['by_day' if len(days) <= 31 else 'by_week'] = calendar(chosen.values, 'day' if len(days) <= 31 else 'week', days, today)
    out['often_ordered_with'] = together(rows, chosen, len(all_orders))
    return chosen, out


def tip_section(chosen, checks, rows):
    """An item's own share of tips, and every tip on the checks it was on. Kept apart so neither is misread."""
    keys = {k for r in chosen.values for k in (r['check_key'], *(r.get('split_checks') or '').split())}
    mine, rest = [c for c in checks if c['check_key'] in keys], [c for c in checks if c['check_key'] not in keys]
    share, seen_share = add(chosen.values, 'allocated_tip')
    all_tips = add(checks, 'tips')[1]
    quantity = add(chosen.values, 'quantity')[1]
    loose = all_tips - add(rows, 'allocated_tip')[1]
    return {'tips_from_this_item': cash(seen_share), 'exact': share is not None,
            'percent_of_all_tips': percent(seen_share, all_tips), 'tip_per_unit': cash(seen_share / quantity) if quantity else None,
            'whole_tips_on_checks_with_it': cash(add(mine, 'tips')[1]), 'checks_with_it': len(mine), 'all_tips_in_period': cash(all_tips),
            **({'tips_not_tied_to_any_item': cash(loose)} if loose >= 1 else {}),
            'tip_percent_on_checks_with_it': tips_of(mine)[1], 'tip_percent_on_other_checks': tips_of(rest)[1],
            'how': 'tips_from_this_item shares each check\'s tip across its items by price. A few tips sit on checks with no menu item (tips_not_tied_to_any_item) and belong to no item. whole_tips_on_checks_with_it is the full tip on those checks, which also paid for everything else on them. Lead with the first and give the second as context.',
            'note': TIP_NOTE}


class Reports:
    def __init__(self, explorer, lookup):
        self.explorer, self.lookup = explorer, lookup

    async def clover_rows(self, first, last, today):
        """(line rows, covered days, missing days) from the locally saved Clover orders."""
        async with self.lookup.lock:
            orders, missing, _ = await self.lookup.load(first, last, today, 60)
        rows = []
        for o in orders:
            if o['status'] != 'ok':
                continue
            opened = datetime.strptime(o['opened'], '%Y-%m-%d %H:%M')
            day = date.fromisoformat(o['date'])
            for line in o['checks'][0]['items']:
                if not line.get('voided'):
                    rows.append({'item': line['item'], 'menu_group': None, 'quantity': line['qty'], 'price': line['price'],
                                 'item_kind': 'whole_pizza' if line.get('whole_pizza') else None, 'order_key': o['id'], 'day': o['date'],
                                 'weekday': day.strftime('%A'), 'week': reporting_week_start(day, 2).isoformat(), 'month': o['date'][:7],
                                 'hour': opened.hour, 'minute': opened.minute, 'daypart': daypart(opened.hour) or 'late (9 PM on)',
                                 'channel': CLOVER_CHANNELS.get(str(o['channel'] or '').casefold(), 'other_takeout')})
        closed = {d for d in missing if closed_holiday(date.fromisoformat(d))}
        gaps = sorted(set(missing) - closed)
        days = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
        return rows, [d for d in days if d not in gaps and d not in closed], gaps

    async def clover_section(self, first, last, today):
        rows, days, gaps = await self.clover_rows(first, last, today)
        base = {'pos': 'Clover', 'measure': 'gross line sales (before discounts, refunded lines left out; not comparable with Toast net sales)',
                'coverage': {'start': first.isoformat(), 'end': last.isoformat(), 'complete': not gaps, 'missing_days': len(gaps), 'missing_dates': gaps[:40]}}
        return rows, days, base

    async def item(self, args, closeout=4, now=None):
        now = now or datetime.now(timezone.utc)
        today = business_day(now, closeout)
        query = str(args.get('item') or '').strip()[:100]
        if not query:
            raise ValueError('Name a menu item.')
        old, new = split_dates(args['start'], args['end'], now, closeout)
        result = {'item': query}
        if new:
            fields = ['day', 'weekday', 'daypart', 'channel', 'item', 'menu_group', 'item_kind', 'quantity', 'price', 'allocated_tip', 'order_key', 'check_key', 'split_checks']
            rows, source = await self.explorer.rows('items', *new, fields, closeout, now)
            section = {'pos': 'Toast', 'coverage': coverage(source, *new, today)}
            if source['error']:
                section['error'] = source['error']
            else:
                days = source['covered']
                chosen, facts = item_section(rows, query, days, 'sales', today.isoformat())
                section.update(facts)
                if chosen.values:
                    checks, other = await self.explorer.rows('checks', *new, ['day', 'channel', 'check_key', 'tips', 'tip_base'], closeout, now)
                    if other['covered'] == days:
                        section['tips'] = tip_section(chosen, checks, rows)
                    else:
                        section['tips'] = {'error': 'Tips could not be read for the same days. Ask again for tips.'}
                else:
                    mods, _ = await self.explorer.rows('modifiers', *new, ['item', 'quantity', 'parent_item'], closeout, now)
                    mods = [m for m in mods if m['item'] and matches(query, m['item'])]
                    if mods:
                        section['sold_as_a_modifier'] = {'times': len(mods), 'names': [n for n, _ in Counter(m['item'] for m in mods).most_common(8)],
                                                         'on_items': [n for n, _ in Counter(m['parent_item'] for m in mods).most_common(8)]}
                section['notes'] = ['Sales are item prices after discounts, before tax. Items count on the day ordered. Items inside packages and modifiers are not counted.',
                                    'times_usual compares with how often that item is on any order: 1.0 is ordinary, 2.0 is twice as often. It is not proof one item causes the other.']
            result['toast'] = section
        if old:
            rows, days, section = await self.clover_section(*old, today)
            section.update(item_section(rows, query, days, 'gross_line_sales')[1])
            section['tips'] = {'error': f'Clover tips are not saved locally, so tips by item start {toast_start()}.'}
            result['clover'] = section
        return fit(result)

    async def by(self, args, closeout=4, now=None):
        now = now or datetime.now(timezone.utc)
        today = business_day(now, closeout)
        by, value = args['by'], str(args.get('value') or '').strip()[:100]
        low, high = clock_minutes(args.get('start_hour'), 0), clock_minutes(args.get('end_hour'), 24)
        all_day = (low, high) == (0, 24 * 60)
        if by not in GROUPS:
            raise ValueError('Group by one of: ' + ', '.join(GROUPS))
        if not 0 <= low < high <= 28 * 60:
            raise ValueError('Use hours 0-28 with start before end. 4 PM is 16; 1 AM at the end of the night is 25.')
        old, new = split_dates(args['start'], args['end'], now, closeout)

        def inside(row):
            if all_day:
                return True
            hour = row['hour']
            if hour is None:
                return False
            return low <= (hour + 24 if hour < closeout and high > 24 * 60 else hour) * 60 + (row.get('minute') or 0) < high
        result = {'by': by, 'hours': 'all day' if all_day else f'{low // 60}:{low % 60:02} to {high // 60}:{high % 60:02}, by the time the order was opened'}
        if new:
            field = 'day' if by == 'month' else by
            fields = list(dict.fromkeys([field, 'day', 'hour', 'minute', 'channel', 'net_sales', 'tips', 'tip_base', 'guest_count', 'duration_minutes', 'order_key']))
            rows, source = await self.explorer.rows('orders', *new, fields, closeout, now)
            section = {'pos': 'Toast', 'measure': 'net sales (after discounts and refunds, before tax and tips)', 'coverage': coverage(source, *new, today)}
            if source['error']:
                section['error'] = source['error']
            else:
                days = source['covered']
                rows = [{**r, 'month': r['day'][:7]} for r in rows]
                if by == 'server':
                    for r in rows:
                        r['server'] = source['names'].get(r['server'], r['server']) or 'No server'
                section.update(self.groups([r for r in rows if inside(r)], by, value, days, today=today.isoformat()))
                if not all_day:
                    self.all_hours(section, rows, 'net_sales')
                section['notes'] = [TIP_NOTE, 'Guest counts are often left at 1, so sales per guest is only as good as what staff entered. Median minutes covers orders open 5 to 360 minutes.']
            result['toast'] = section
        if old:
            rows, days, section = await self.clover_section(*old, today)
            if by in ('table', 'server', 'revenue_center'):
                section['error'] = f'Clover did not record the {by.replace("_", " ")}, so this starts {toast_start()}.'
            else:
                orders = {}
                for r in rows:
                    o = orders.setdefault(r['order_key'], {**r, 'net_sales': 0})
                    o['net_sales'] += r['price']
                section.update(self.groups([r for r in orders.values() if inside(r)], by, value, days, 'gross_line_sales'))
                if not all_day:
                    self.all_hours(section, orders.values(), 'gross_line_sales')
            result['clover'] = section
        return fit(result)

    @staticmethod
    def all_hours(section, rows, label):
        """With an hour window, percentages are of that window; give the whole-day share beside it."""
        whole = add(rows, 'net_sales')[1]
        section['all_hours_' + label] = cash(whole)
        for row in [*section.get('groups', []), *([section['selected']] if section.get('selected') else [])]:
            row['percent_of_all_hours_sales'] = percent(row[label], whole)
        section['say'] = ' '.join(v for v in (section.get('say') if section.get('matched') is False else '',
            'Only the chosen hours are counted: percent_of_all_sales means of sales in those hours, percent_of_all_hours_sales means of the whole days.') if v)

    @staticmethod
    def groups(rows, by, value, days, label='net_sales', today=None):
        full = set(finished_days(days, today))
        total, seen_total = add(rows, 'net_sales')
        dine = [r for r in rows if r['channel'] == 'dine_in']
        dine_total = add(dine, 'net_sales')[1]
        split = defaultdict(list)
        for r in rows:
            split[r.get(by)].append(r)

        def describe(key, members):
            exact, sales = add(members, 'net_sales')
            guests = [r['guest_count'] for r in members if r.get('guest_count')]
            minutes = [r['duration_minutes'] for r in members if r.get('duration_minutes') is not None and 5 <= r['duration_minutes'] <= 360]
            open_days = len({r['day'] for r in members})
            row = {by: LABELS.get(key, key) if key is not None else 'Unknown (name could not be read)', label: cash(sales), 'percent_of_all_sales': percent(sales, seen_total),
                   'orders': len(members), 'average_order': cash(sales / len(members))}
            if exact is None:
                row['orders_with_unknown_sales'] = sum(r['net_sales'] is None for r in members)
            if by in ('table', 'server', 'revenue_center'):
                row['percent_of_dine_in_sales'] = percent(add([r for r in members if r['channel'] == 'dine_in'], 'net_sales')[1], dine_total)
            if by not in ('day', 'week', 'month'):
                row['days_with_orders'] = open_days
                counted = {d for d in full if by != 'weekday' or date.fromisoformat(d).strftime('%A') == key}
                if counted:
                    row['sales_per_day'] = cash(add([r for r in members if r['day'] in counted], 'net_sales')[1] / len(counted))
            if by in ('week', 'month') and key is not None:
                whole = period_days(by, key)
                row['days_covered'] = len(whole & set(days))
                if whole - (set(days) - {today}):
                    row['partial'] = True
            if label == 'net_sales':
                row['tips'], row['tip_percent'], unrecorded = tips_of(members)
                if unrecorded:
                    row['orders_with_no_tip_record'] = unrecorded
                if guests:
                    row['guests'] = int(sum(guests))
                    ones = percent(sum(g == 1 for g in guests), len(guests))
                    row['percent_of_orders_entered_as_1_guest'] = ones
                    if ones < 60:  # Otherwise nobody entered guests and the figure would be fiction.
                        row['sales_per_guest'] = cash(sales / sum(guests))
                if minutes and by in ('table', 'server', 'revenue_center', 'daypart', 'channel'):
                    row['median_minutes_open'] = round(median(minutes))
            return row
        out = {'total_' + label: cash(total), 'total_orders': len(rows), 'dine_in_' + label: cash(dine_total), 'covered_days': len(days)}
        if total is None:
            out['total_of_known_orders'] = cash(seen_total)
        described = {key: describe(key, members) for key, members in split.items()}
        real = {k: v for k, v in described.items() if k is not None and k != ABSENT.get(by)}
        if by == 'server':
            system = [k for k in real if SYSTEM_SERVER.search(k)]
            if system:
                out['online_or_system_orders'] = [real.pop(k) for k in system]
        if by in ABSENT and ABSENT[by] in described:
            out['orders_without_one'] = {**described[ABSENT[by]], 'note': f'Orders with no {by.replace("_", " ")} recorded, such as takeout and delivery.'}
        if None in described:
            out['unknown'] = described[None]
        ordered = by in ('hour', 'weekday', 'day', 'week', 'month', 'daypart')
        ranked = sorted(real, key=lambda k: -(real[k][label] or 0))
        if value:
            found = Reports.pick(value, by, real)
            if len(found) != 1:
                if found and len(found) <= 5:
                    out['matches'] = [real[k] for k in sorted(found, key=ranked.index)]
                out.update(matched=False, choices=[str(real[k][by]) for k in (found or ranked)][:60],
                           say=('More than one matches: give each one by full name from matches, or ask which one.' if found else f'No {by.replace("_", " ")} with that name had sales in these dates. Here are the ones that did.'))
                return out
            key = found[0]
            out.update(matched=True, selected=real[key], rank=ranked.index(key) + 1, ranked_out_of=len(ranked),
                       say='percent_of_all_sales is its share of every sale in these dates; percent_of_dine_in_sales leaves out takeout and delivery.' if by in ('table', 'server', 'revenue_center') else '')
            mine = split[key]
            for field, name in (('daypart', 'selected_by_daypart'), ('weekday', 'selected_by_weekday')):
                if field == by or by in ('hour', 'day', 'week', 'month') or (by, field) == ('weekday', 'daypart'):
                    continue
                parts = defaultdict(list)
                for r in mine:
                    parts[daypart(r['hour']) or 'late (9 PM on)' if field == 'daypart' else date.fromisoformat(r['day']).strftime('%A')].append(r)
                out[name] = [{field: k, label: cash(add(v, 'net_sales')[1]), 'orders': len(v)}
                             for k, v in sorted(parts.items(), key=lambda x: WEEKDAYS.index(x[0]) if field == 'weekday' else -len(x[1]))]
            return out
        if by == 'weekday':
            keys = [d for d in WEEKDAYS if d in real]
        elif by == 'hour':
            keys = sorted(real, key=lambda h: h + 24 if h < 4 else h)
        elif by == 'daypart':
            keys = ranked
        else:
            keys = sorted(real) if ordered else ranked
        dated = by in ('day', 'week', 'month')
        out['groups'] = [real[k] for k in (keys[-80:] if dated else keys[:80])]
        if len(keys) > 80:
            out['groups_omitted'] = len(keys) - 80
            if dated:
                out['groups_omitted_are'] = f'the earliest dates, {keys[0]} to {keys[-81]}; highest and lowest still count them'
        # A half-covered week or an unfinished today is neither the best nor the worst.
        fair = [k for k in ranked if not real[k].get('partial') and not (by == 'day' and k == today)]
        if ordered and fair:
            out['highest'], out['lowest'] = {**real[fair[0]]}, {**real[fair[-1]]}
            if len(fair) != len(ranked):
                out['highest_and_lowest_leave_out'] = [str(k) for k in ranked if k not in fair]
        return out

    @staticmethod
    def pick(value, by, real):
        """Keys meant by "12", "table 12", "Morgan", "dine in", "lunch"."""
        def plain(text):
            return re.findall(r'[a-z0-9]+', str(text).casefold())
        wanted = [w for w in plain(value) if w not in ('table', 'the', 'server') or len(plain(value)) == 1]

        def bare(words):
            joined = ''.join(w for w in words if w not in ('table', 'seat'))
            return re.sub(r'^t(?=\d)', '', joined).lstrip('0') or joined
        if by == 'hour':
            clock = re.fullmatch(r'\s*(\d{1,2})(?::\d\d)?\s*([ap])?\.?(?:m\.?)?\s*', value.casefold())
            hour = int(clock[1]) if clock else None
            if clock and clock[2]:
                hour = hour % 12 + (12 if clock[2] == 'p' else 0)
            return [k for k in real if k == hour]
        if by == 'weekday':
            return [k for k in real if len(value) > 2 and (k.casefold().startswith(value.casefold()) or value.casefold().rstrip('s') == k.casefold())]
        if by == 'month' and re.match(r'[a-z]{3}', value.casefold()):
            number = next((i for i in range(1, 13) if months.month_name[i].casefold().startswith(wanted[0][:3])), None)
            return [k for k in real if number and int(k[5:]) == number and (len(wanted) < 2 or wanted[-1] == k[:4])]
        same = [k for k in real if plain(real[k][by]) == wanted or plain(k) == wanted]
        if not same and by == 'table':
            same = [k for k in real if bare(plain(k)) == bare(wanted)]
        if not same and by != 'table':
            same = [k for k in real if wanted and all(any(h == w or (len(w) > 3 and h.startswith(w)) for h in plain(real[k][by]) + plain(k)) for w in wanted)]
        return same


CLOCKED_IN = {'type': 'function', 'name': 'get_clocked_in', 'strict': True,
    'description': 'Who is clocked in on Toast right now, or who worked on a date: name, job, clock-in and clock-out time, hours. Staff who punch only in another timeclock system do not appear.',
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['date'],
        'properties': {'date': {'type': 'string', 'description': 'YYYY-MM-DD, or empty for right now'}}}}


async def clocked_in(toast, day_text, closeout=4, now=None):
    now = now or datetime.now(timezone.utc)
    today = business_day(now, closeout)
    day = date.fromisoformat(day_text) if day_text else today
    if day > today:
        raise ValueError('Toast has no schedule, so future dates cannot be answered.')
    entries = await toast.get('/labor/v1/timeEntries', {'businessDate': day.strftime('%Y%m%d')}, ttl=60)
    if not isinstance(entries, list):
        raise ProviderError('Toast time entries could not be read.')
    problems = []

    async def names(path, make):
        try:
            return {r['guid']: make(r) for r in await toast.get(path, ttl=600) if isinstance(r, dict) and r.get('guid')}
        except (ProviderError, TypeError):
            problems.append('Toast did not return names, so some are missing.')
            return {}
    people = await names('/labor/v1/employees', lambda r: ' '.join(str(x) for x in (r.get('chosenName') or r.get('firstName'), r.get('lastName')) if x))
    jobs = await names('/labor/v1/jobs', lambda r: r.get('title'))

    def clock(stamp):
        when = parsed(stamp) if stamp else None
        return when.astimezone(ET).strftime('%I:%M %p').lstrip('0') if when else None
    shifts, workers = [], set()
    for e in entries:
        if not isinstance(e, dict) or e.get('deleted'):
            continue
        workers.add((e.get('employeeReference') or {}).get('guid') or e.get('guid'))
        started, ended = (parsed(e[k]) if e.get(k) else None for k in ('inDate', 'outDate'))
        shifts.append({'name': people.get((e.get('employeeReference') or {}).get('guid')) or 'Unknown name', 'job': jobs.get((e.get('jobReference') or {}).get('guid')),
                       'in': clock(e.get('inDate')), 'out': clock(e.get('outDate')),
                       'hours': round(((ended or now) - started).total_seconds() / 3600, 1) if started and (ended or day == today) else None,
                       **({'no_clock_out': True} if not ended and day < today else {})})
    shifts.sort(key=lambda s: (s['out'] is not None, s['name']))
    on = [s for s in shifts if s['out'] is None] if day == today else []
    result = {'source': 'Toast time clock', 'date': day.isoformat(), 'as_of': now.astimezone(ET).strftime('%Y-%m-%d %I:%M %p'), 'people_worked': len(workers),
              'shifts': shifts[:80], 'problems': problems,
              'notes': ['Staff who clock in only in another timeclock system are not here, so this is not everyone. Hours include breaks.']}
    if day == today:
        result['clocked_in_now'] = len(on)
        result['clocked_in_names'] = [s['name'] for s in on]
    return result
