"""One reading of menu item names, shared by every count, search and ranking."""
import re

PROMO = re.compile(r'^(?:halloween|dollar|special|fathers day|v day)\s+', re.I)
NOT_PIZZA = re.compile(r'\b(package|packages|tray|trays|platter|fries|calzone|calzones|slice|slices|catering|burger|sticks|topping|toppings|sauce|salad|sub|sandwich|soup|drink|soda|pasta|wrap)\b', re.I)
SIZES = {'large': 'Lrg', 'lrg': 'Lrg', 'medium': 'Med', 'med': 'Med', 'mini': 'Mini', 'gf': 'GF'}
SAME = {'lrg': 'large', 'med': 'medium', 'ult': 'ultimate', 'pie': 'pizza', 'pies': 'pizza', 'gluten': 'gf', 'coke': 'coke', 'cokes': 'coke'}
EMPTY = {'free', 'the', 'a', 'of', 'and', 'our', 'order', 'orders', 'item', 'items', 'whole'}


def pizza_size(name):
    """Lrg/Med/Mini/GF for a whole pizza, else None. Slices, calzones, packages and trays never count."""
    if NOT_PIZZA.search(name):
        return None
    words = PROMO.sub('', name.strip()).casefold().split()
    size = SIZES.get(words[0]) if words else None
    return 'GF' if size and 'gf' in words[:2] else size


def tokens(text):
    """Comparable words: sizes spelled one way, plurals dropped."""
    found = set()
    for word in re.findall(r'[a-z0-9]+', str(text or '').casefold().replace("'", '')):
        word = SAME.get(word, word)
        if len(word) > 3 and word.endswith('s') and not word.endswith('ss'):
            word = {'calzones': 'calzone', 'pizzas': 'pizza'}.get(word, word[:-1])
        found.add(word)
    return found - EMPTY


def matches(query, name, group='', whole_pizza=False):
    """Every word asked for is in the item's name (or its menu group). 'pizza' also means a sized pizza."""
    wanted = tokens(query)
    have = tokens(name) | tokens(group)
    if whole_pizza or (not group and pizza_size(name)):  # With a menu group, the group says what it is.
        have.add('pizza')
    if 'beer' in wanted and 'root' in have and 'root' not in wanted:
        return False  # Root beer is not beer.
    return bool(wanted) and wanted <= have


def closest(query, names, limit=12):
    """Names sharing a word with the query, best first: offered when nothing matched, never counted."""
    wanted = tokens(query) - {'large', 'medium', 'mini', 'gf'} or tokens(query)
    scored = []
    for name in dict.fromkeys(names):
        have = tokens(name)
        score = sum(any(w == h or (len(w) > 3 and len(h) > 3 and (h.startswith(w[:4]) or w in h)) for h in have) for w in wanted)
        if score:
            scored.append((-score, len(name), name))
    return [name for _, _, name in sorted(scored)[:limit]]
