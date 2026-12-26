"""the restaurant top-level wing and chicken-finger product mix."""
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from datetime import datetime

from .calculations import still_ahead
from .item_names import pizza_size


# Explicit owner-confirmed pieces only. Empty until locally configured.
from .restaurant_profile import profile
PIECES_PER_PORTION = profile()['pieces_per_portion']
PIECE_PATTERN = re.compile(r'\b(\d{1,3})\s*(?:pc|pcs|piece|pieces|ct|count)?\s*(?:catering\s+)?(?:chicken\s+)?(wings?|fingers?)\b', re.I)
TRAILING_PIECES = re.compile(r'^\s*(wings?|fingers?)\s+(\d{1,3})\s*$', re.I)  # "Wings 30"


def product(name):
    lowered = name.casefold().strip()
    if pizza_size(name) or re.search(r'\bpizza\b', lowered):
        return None, None  # A Buffalo Chicken Finger pizza is a pizza, not a finger order.
    if re.search(r'\bwing(?:s)?\b', lowered) and not re.search(r'\b(sauce|dip|dressing)\b', lowered):
        category = 'wings'
    elif re.search(r'\bfinger(?:s)?\b', lowered):
        category = 'fingers'
    else:
        return None, None
    trailing = TRAILING_PIECES.match(name)
    if trailing:
        return category, int(trailing.group(2))
    match = PIECE_PATTERN.search(name)
    size = int(match.group(1)) if match and ((category == 'wings' and match.group(2).lower().startswith('wing')) or
                                               (category == 'fingers' and match.group(2).lower().startswith('finger'))) else PIECES_PER_PORTION.get(lowered)
    return category, size


def order_day(order, now):
    try:
        return datetime.strptime(str(order.get('businessDate')), '%Y%m%d').date()
    except ValueError:
        return now.date()  # Unknown day: treat as open, so a preorder is not counted early.


def number(value):
    return int(value) if value == value.to_integral_value() else float(value)


def proven_splits(order):
    """Selection IDs whose linked shares of one wing/finger line add up to whole portions.

    A line split across checks is complete when its original and every share are on this order.
    Anything unproven keeps withholding the exact total.
    """
    lines = {}
    for check in order.get('checks') or []:
        for line in check.get('selections') or []:
            if line.get('guid') and not any(line.get(k) for k in ('voided', 'deleted', 'deferred')) and not check.get('voided') and not check.get('deleted'):
                lines[line['guid']] = line

    def root(key):
        seen = set()
        while key in lines and key not in seen:
            seen.add(key)
            parent = (lines[key].get('splitOrigin') or {}).get('guid')
            if not parent:
                return key
            key = parent
        return None
    families = defaultdict(list)
    for key in lines:
        families[root(key)].append(key)
    proven = set()
    for origin, keys in families.items():
        if origin is None or len(keys) < 2 or len({lines[k].get('displayName') for k in keys}) > 1:
            continue
        try:
            whole = sum(Decimal(str(lines[k]['quantity'])) for k in keys)
        except (KeyError, TypeError, InvalidOperation):
            continue
        if whole >= 1 and abs(whole - whole.to_integral_value()) <= Decimal('0.000001'):
            proven.update(keys)
    return proven


def product_mix(orders, group_names, now):
    items = defaultdict(lambda: {'portions': Decimal('0'), 'known_pieces': Decimal('0'), 'pieces_per_portion': None})
    order_ids = {'wings': set(), 'fingers': set()}
    seen_orders, seen_selections = set(), set()
    duplicates = splits = unknown_groups = 0
    for index, order in enumerate(orders):
        order_id = order.get('guid') or f'unguided:{index}'
        if order.get('guid') in seen_orders and order.get('guid') is not None:
            continue
        seen_orders.add(order.get('guid'))
        if order.get('deleted') or order.get('voided') or order.get('excessFood') or still_ahead(order, order_day(order, now), now):
            continue
        whole_splits = proven_splits(order)
        for check in order.get('checks') or []:
            if check.get('deleted') or check.get('voided'):
                continue
            for selection in check.get('selections') or []:
                if (selection.get('deleted') or selection.get('voided') or selection.get('deferred') or
                        selection.get('selectionType') not in (None, 'NONE')):
                    continue
                selection_id = selection.get('guid')
                if selection_id and selection_id in seen_selections:
                    duplicates += 1
                    continue
                if selection_id:
                    seen_selections.add(selection_id)
                name = selection.get('displayName') or ''
                category, size = product(name)
                if not category:
                    continue
                if selection.get('splitOrigin') and selection_id not in whole_splits:
                    splits += 1
                group = group_names.get((selection.get('itemGroup') or {}).get('guid'))
                if not group:
                    unknown_groups += 1
                    group = 'Unclassified'
                try:
                    quantity = Decimal(str(selection['quantity']))
                except (KeyError, TypeError, InvalidOperation):
                    raise ValueError('Wing or finger selection has no valid quantity.') from None
                if not quantity.is_finite() or quantity < 0:
                    raise ValueError('Wing or finger selection has no valid quantity.')
                key = (category, name, group)
                items[key]['portions'] += quantity
                items[key]['pieces_per_portion'] = size
                if size is not None:
                    items[key]['known_pieces'] += quantity * size
                order_ids[category].add(order_id)
    exact = not (duplicates or splits or unknown_groups)
    result = {}
    for category in ('wings', 'fingers'):
        rows = []
        for (kind, name, group), data in items.items():
            if kind == category:
                rows.append({'name': name, 'menu_group': group, 'portions': number(data['portions']),
                             'pieces_per_portion': data['pieces_per_portion'],
                             'known_pieces': number(data['known_pieces'])})
        rows.sort(key=lambda row: (-row['portions'], row['name'].casefold()))
        portions = sum((items[(category, row['name'], row['menu_group'])]['portions'] for row in rows), Decimal('0'))
        known = sum((items[(category, row['name'], row['menu_group'])]['known_pieces'] for row in rows), Decimal('0'))
        unknown = sum((items[(category, row['name'], row['menu_group'])]['portions'] for row in rows
                       if row['pieces_per_portion'] is None), Decimal('0'))
        result[category] = {'portion_orders': number(portions) if exact else None,
                            'observed_portion_orders': number(portions), 'guest_orders': len(order_ids[category]),
                            'total_pieces': number(known) if exact and not unknown else None,
                            'known_pieces': number(known), 'unknown_size_portions': number(unknown),
                            'items': rows}
    return {'exact': exact, 'categories': result, 'orders_scanned': len(orders),
            'duplicate_selection_lines': duplicates, 'split_selection_lines': splits,
            'unclassified_matching_lines': unknown_groups,
            'limitations': ['Counts use top-level Toast menu selections only; modifiers and catering-package contents are excluded.',
                            'A named portion (for example, 10 Wings) contributes its Toast quantity in portions and quantity times 10 in pieces.',
                            'Refunded units are not subtracted because refund amounts do not establish refunded item quantities.',
                            'Unknown sizes withhold an exact total-pieces count; duplicate, split, or unclassified matching selections withhold exact counts.']}
