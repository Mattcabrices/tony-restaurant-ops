"""Rebuild Tony's saved Toast history, one day at a time. Reads Toast; writes only the local history file.

    python -m scripts.collect_toast_history --check            what is missing, no Toast requests
    python -m scripts.collect_toast_history                    collect every missing day since Toast began
    python -m scripts.collect_toast_history --into FOLDER      trial run into another folder

Safe to stop and run again: finished days are skipped. Prints dates and counts only.
"""
import argparse
import asyncio
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.calculations import bounds, business_day, closed_holiday
from app.order_lookup import toast_start
from app.providers import ProviderError, Toast
from app.storage import Vault
from app.toast_history import ToastHistory
from app.toast_query import SETTLE
from app.item_sales import menu_names
from app.toast_labels import names_pending, resolve_labels


def missing_days(history, first, last, closeout):
    """Days not saved, or saved before their tips and edits had settled. Newest first."""
    _, saved = history.read('orders', first, last, closeout, ['day'])
    done = {r['day'] for r in saved if (r['confirmed'] or closed_holiday(date.fromisoformat(r['day'])))
            and datetime.fromisoformat(r['observed_at']) >= bounds(date.fromisoformat(r['day']), closeout)[1] + SETTLE}
    days = [last - timedelta(days=i) for i in range((last - first).days + 1)]
    return [d for d in days if d.isoformat() not in done]


async def collect(toast, history, days, closeout, say=print):
    """Returns the days that could not be saved. One bad day never stops the rest."""
    names, labels, failed = menu_names(await toast.get('/menus/v2/menus', ttl=3600)), history.labels(), []
    for day in days:
        try:
            orders = await toast.orders(day)
            if not orders and not closed_holiday(day):
                say(day, 'Toast returned no orders; left as missing')
                failed.append(day)
                continue
            await resolve_labels(toast.get, orders, labels)
            if names_pending(orders, labels):
                raise ProviderError('table or channel names could not be read; run again later')
            saved = history.capture(orders, day, datetime.now(timezone.utc), closeout, labels, names)
            say(day, saved['rows'], 'rows')
        except (ProviderError, ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error) as error:
            say(day, 'failed:', str(error)[:120])
            failed.append(day)
            if any(code in str(error) for code in ('HTTP 401', 'HTTP 403')):
                break
        for key in [k for k in toast.cache if 'ordersBulk' in str(k)]:
            del toast.cache[key]
    return failed


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--data', type=Path, default=Path(__file__).resolve().parent.parent / 'data')
    parser.add_argument('--into', type=Path)
    parser.add_argument('--start', type=date.fromisoformat, default=toast_start())
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if args.start == date.min:
        raise SystemExit('Set toast_start_date in data/restaurant.json, or pass --start YYYY-MM-DD.')
    if not (args.data / 'operations.sqlite3').exists():
        raise SystemExit('No Tony data folder at ' + str(args.data))
    vault = Vault.__new__(Vault)  # Read the credential only: no folder or permission changes.
    vault.directory, vault.path, vault.lock = args.data, args.data / 'secrets.dpapi', threading.RLock()
    closeout = 4
    last = args.end or business_day(datetime.now(timezone.utc), closeout) - timedelta(days=1)
    history = ToastHistory(args.into or args.data / 'toast_history')
    days = missing_days(history, max(args.start, toast_start()), last, closeout)
    print(len(days), 'day(s) to collect', f'({days[-1]} to {days[0]})' if days else '')
    if days and not args.check:
        failed = asyncio.run(collect(Toast(vault), history, days, closeout))
        print('Done.', len(days) - len(failed), 'saved;', len(failed), 'not saved', ' '.join(map(str, failed)))


if __name__ == '__main__':
    main()
