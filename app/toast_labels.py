"""Names for Toast configuration references: dining options, tables, revenue centers.

Names are remembered with the saved history, so a day collected without a label lookup
(or while the label endpoint is down) still records its table and channel.
"""
import re

from .providers import ProviderError

UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
REFERENCES = (('diningOption', 'diningOptions'), ('table', 'tables'), ('revenueCenter', 'revenueCenters'))
MAX_NEW_LABELS = 90


def references(orders, kinds=None):
    """{guid: config path} used by these orders."""
    found = {}
    for ref, path in REFERENCES:
        if kinds is None or ref in kinds:
            for order in orders:
                key = (order.get(ref) or {}).get('guid')
                if key:
                    found[key] = path
    return found


async def resolve_labels(get, orders, known, kinds=None, limit=MAX_NEW_LABELS):
    """Fetch only names not already known. Returns how many stay unresolved.

    A failure is never remembered: the next read tries again.
    """
    unresolved = fetched = 0
    for key, path in sorted(references(orders, kinds).items()):
        if known.get(key):
            continue
        if not isinstance(key, str) or not UUID.fullmatch(key) or fetched >= limit:
            unresolved += 1
            continue
        fetched += 1
        try:
            option = await get('/config/v2/' + path + '/' + key, ttl=3600)
        except ProviderError as error:
            option = {'guid': key} if 'HTTP 404' in str(error) else None  # Deleted in Toast: it will never have a name.
        if isinstance(option, dict) and option.get('guid') == key:
            known[key] = {k: option.get(k) for k in ('guid', 'name', 'behavior')}
        else:
            unresolved += 1
    return unresolved


def names_pending(orders, known):
    """True when a real Toast name is still unread, so the day should not be saved for good yet."""
    return any(isinstance(key, str) and UUID.fullmatch(key) and not known.get(key) for key in references(orders))
