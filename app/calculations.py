"""Decimal arithmetic and timezone-aware, documented Toast reporting definitions."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from .restaurant_profile import profile

ET = ZoneInfo('America/New_York')
ZERO = Decimal('0')


def dec(value):
    return Decimal(str(value)) if value is not None else ZERO


def money(value):
    return float(dec(value).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))


def parsed(value):
    if not value:
        return None
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Timestamp requires a timezone')
    return result


def business_day(now, closeout=4):
    local = now.astimezone(ET)
    return local.date() - timedelta(days=int(local.hour < closeout))


def bounds(day, closeout=4):
    return (datetime.combine(day, time(closeout), ET), datetime.combine(day + timedelta(days=1), time(closeout), ET))


def reporting_week_start(day, start_weekday):
    """Return the first business date of the configured seven-day week."""
    return day - timedelta(days=(day.weekday() - start_weekday) % 7)


def percent(numerator, denominator):
    return money(dec(numerator) / dec(denominator) * 100) if dec(denominator) > 0 else None


def change(current, previous):
    return percent(dec(current) - dec(previous), previous)


def check_metrics(check):
    if check.get('voided') or check.get('deleted'):
        return ZERO, ZERO, ZERO
    if check.get('amount') is None:
        raise ValueError('Active check has no amount; sales cannot be calculated reliably.')
    total = dec(check['amount'])
    discount = sum((dec(d.get('discountAmount')) for d in check.get('appliedDiscounts', []) if not d.get('voided')), ZERO)
    for s in check.get('selections', []):
        if s.get('voided') or s.get('deleted'):
            continue
        if s.get('deferred') or s.get('selectionType') == 'HOUSE_ACCOUNT_PAY_BALANCE':
            total -= dec(s.get('price'))
        discount += sum((dec(d.get('discountAmount')) for d in s.get('appliedDiscounts', []) if not d.get('voided')), ZERO)
    for s in check.get('appliedServiceCharges', []):
        if s.get('serviceChargeCategory') == 'FUNDRAISING_CAMPAIGN':
            total -= dec(s.get('chargeAmount'))
    refund = sum((dec((p.get('refund') or {}).get('refundAmount')) for p in check.get('payments', [])), ZERO)
    return total - refund, discount, refund


def still_ahead(order, day, now, closeout=4):
    """True for a preorder that does not count yet.

    Sales count on the business day ordered. Only the open day keeps a preorder aside
    as upcoming; once that day has closed it is a sale of that day, as in Toast's reports.
    Every dollar and item total must use this one rule, or tools disagree about a closed day.
    """
    if day < business_day(now, closeout):
        return False
    promised = parsed(order.get('promisedDate') or order.get('estimatedFulfillmentDate'))
    return bool(order.get('approvalStatus') == 'FUTURE' or (promised and promised > now))


def easter_sunday(year):
    """Anonymous Gregorian computus."""
    a, b, c = year % 19, year // 100, year % 100
    d = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    e = (32 + 2 * (b % 4) + 2 * (c // 4) - d - c % 4) % 7
    m = (a + 11 * d + 22 * e) // 451
    month, rest = divmod(d + e - 7 * m + 114, 31)
    return date(year, month, rest + 1)


def closed_holiday(day):
    """True on a holiday the owner listed in closed_holidays, e.g. ["Thanksgiving", "Christmas Day", "Easter"].

    Used only to read an *empty* day as closed. A day with orders is never treated as closed,
    and with nothing configured no holiday is assumed.
    """
    closed = {name.casefold() for name in profile()['closed_holidays']}
    return bool(closed) and any(when == day and name.casefold() in closed for name, when in named_holidays(day.year).items())


def sales_summary(orders, day, now, closeout=4):
    total = discount = refunds = ZERO
    count = checks = voids = 0
    hourly = [ZERO] * 24
    upcoming = []
    seen = set()
    # Sales count on the business day ordered. Once that day has closed, a preorder
    # whose pickup is still ahead is a sale of that day, as in Toast's reports;
    # only the open day keeps it aside as upcoming.
    closed = day < business_day(now, closeout)
    for order in orders:
        key = order.get('guid')
        if key and key in seen:
            continue
        seen.add(key)
        if order.get('deleted') or order.get('excessFood'):
            continue
        if order.get('voided'):
            voids += 1
            continue
        promised = parsed(order.get('promisedDate') or order.get('estimatedFulfillmentDate'))
        metrics = [check_metrics(c) for c in order.get('checks', [])]
        value = sum((m[0] for m in metrics), ZERO)
        if (promised and promised > now) or order.get('approvalStatus') == 'FUTURE':
            upcoming.append({'id': key, 'when': promised.isoformat() if promised else None, 'amount': money(value), 'source': 'Toast'})
            if not closed:
                continue
        active = [c for c in order.get('checks', []) if not c.get('voided') and not c.get('deleted')]
        if not active:
            continue
        count += 1
        checks += len(active)
        voids += sum(bool(c.get('voided')) for c in order.get('checks', []))
        total += value
        discount += sum((m[1] for m in metrics), ZERO)
        refunds += sum((m[2] for m in metrics), ZERO)
        opened = parsed(order.get('openedDate'))
        # Hour order begins at closeout, so after-midnight sales remain at the end.
        if opened:
            hourly[(opened.astimezone(ET).hour - closeout) % 24] += value
    return {'date': day.isoformat(), 'net_sales': money(total), 'orders': count, 'checks': checks,
            'average_check': money(total / checks) if checks else None,
            'discounts': money(discount), 'refunds': money(refunds), 'voids': voids,
            'hourly': [money(v) for v in hourly], 'hour_labels': [f'{(closeout+h)%24:02}:00' for h in range(24)],
            'upcoming': upcoming}


def labor_summary(entries, employees, now, sales, overtime_multiplier=None):
    names = {e['guid']: e.get('firstName', 'Employee') for e in employees if e.get('guid')}
    hours = cost = ZERO
    complete = True
    hours_complete = True
    clocked = []
    by_employee = {}
    for e in entries:
        if e.get('deleted'):
            continue
        guid = (e.get('employeeReference') or {}).get('guid', 'unknown')
        regular, overtime = e.get('regularHours'), e.get('overtimeHours')
        if e.get('outDate'):
            if regular is None or overtime is None:
                complete = False
                hours_complete = False
                continue
            worked = dec(regular) + dec(overtime)
            payable = dec(regular)
            if dec(overtime):
                if overtime_multiplier is None:
                    complete = False
                else:
                    payable += dec(overtime) * dec(overtime_multiplier)
        else:
            start = parsed(e.get('inDate'))
            if not start or start > now:
                complete = False
                hours_complete = False
                continue
            worked = dec((now.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds()) / 3600
            for b in e.get('breaks', []):
                if b.get('paid') is False and b.get('inDate'):
                    b_end = min(parsed(b.get('outDate')) or now, now)
                    worked -= max(ZERO, dec((b_end.astimezone(timezone.utc) - parsed(b['inDate']).astimezone(timezone.utc)).total_seconds()) / 3600)
            worked = max(ZERO, worked)
            payable = worked
            # Running shifts can cross overtime tiers; only provide an estimate.
            clocked.append({'employee_id': guid, 'employee': names.get(guid, 'Employee ' + guid[:8]), 'since': e['inDate'], 'hours': money(worked)})
        hours += worked
        by_employee[guid] = by_employee.get(guid, ZERO) + worked
        if e.get('hourlyWage') is None:
            complete = False
        else:
            cost += payable * dec(e['hourlyWage'])
    return {'hours': money(hours), 'cost': money(cost) if complete else None,
            'percentage': percent(cost, sales) if complete else None, 'clocked_in': clocked,
            'estimated': bool(clocked), 'complete': complete, 'hours_complete': hours_complete,
            'employee_hours': {k: money(v) for k, v in by_employee.items()}}


def named_holidays(year):
    """{name: date} for days that change a restaurant's sales. Closed days come from closed_holiday."""
    def nth(month, weekday, n):
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    memorial = date(year, 5, 31) - timedelta(days=date(year, 5, 31).weekday())
    thanksgiving = nth(11, 3, 4)
    easter = easter_sunday(year)
    return {"New Year's Day": date(year, 1, 1), 'Super Bowl Sunday': nth(2, 6, 2), "Valentine's Day": date(year, 2, 14), 'Easter': easter,
            "Mother's Day": nth(5, 6, 2), 'Memorial Day': memorial, "Father's Day": nth(6, 6, 3), 'Independence Day': date(year, 7, 4),
            'Labor Day': nth(9, 0, 1), 'Halloween': date(year, 10, 31), 'Thanksgiving Eve': thanksgiving - timedelta(days=1), 'Thanksgiving': thanksgiving,
            'Black Friday': thanksgiving + timedelta(days=1), 'Christmas Eve': date(year, 12, 24), 'Christmas Day': date(year, 12, 25),
            'Day after Christmas': date(year, 12, 26), "New Year's Eve": date(year, 12, 31)}
