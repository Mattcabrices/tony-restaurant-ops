"""Conservative, non-mutating reconciliation of explicitly linked pizza selections."""
from collections import defaultdict
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP


def active(value):
    return not any(value.get(key) for key in ('voided','deleted','deferred'))


def decimal(value):
    result=Decimal(str(value))
    if not result.is_finite() or result<0:raise ValueError('Invalid nonnegative amount')
    return result


def extras(line):
    return sum((decimal(m.get('preDiscountPrice')) for m in line.get('modifiers') or [] if active(m)),Decimal(0))


def reconcile_pizza_splits(order,mapping):
    """Only complete, identity/price/check-linked groups become integer units.

    Unknown or incomplete groups are left untouched for the caller to flag.
    No API writes, source mutations, guessing, or grouping by menu name alone.
    """
    checks={};records={};duplicate=False
    for check in order.get('checks') or []:
        # Never silently discard a voided split branch while proving a group.
        if any((line.get('item') or {}).get('guid') in mapping['items'] and line.get('splitOrigin')
               and (not active(check) or not active(line)) for line in check.get('selections') or []):
            return order,{'groups':0,'source_lines':0,'whole_pizzas':0}
        if not active(check):continue
        cid=check.get('guid')
        if cid in checks:duplicate=True
        if cid:checks[cid]=check
        for line in check.get('selections') or []:
            if not active(line) or line.get('selectionType') not in (None,'NONE'):continue
            if (line.get('item') or {}).get('guid') not in mapping['items']:continue
            sid=line.get('guid')
            if not sid:continue
            if sid in records:duplicate=True
            records[sid]=(check,line)
    if duplicate:return order,{'groups':0,'source_lines':0,'whole_pizzas':0}
    def root(sid):
        seen=set()
        while sid in records:
            if sid in seen:return None
            seen.add(sid)
            parent=(records[sid][1].get('splitOrigin') or {}).get('guid')
            if not parent:return sid
            sid=parent
        return None
    # Voided parents are kept here: splitting a check can leave an empty voided original.
    parents={c.get('guid'):(c.get('splitOrigin') or {}).get('guid') for c in order.get('checks') or []}
    def family(cid):
        seen=set()
        while parents.get(cid):
            if cid in seen:return None
            seen.add(cid);cid=parents[cid]
        return cid
    groups=defaultdict(set)
    for sid,(_,line) in records.items():
        if not line.get('splitOrigin'):continue
        origin=root(sid)
        if origin:groups[origin].update((origin,sid))
    # Include all descendants, including intermediate split generations.
    for origin in groups:
        groups[origin].update(sid for sid in records if root(sid)==origin)
    replacements={};removed=set();counts={'groups':0,'source_lines':0,'whole_pizzas':0}
    for origin,ids in groups.items():
        if len(ids)<2:continue
        root_check,original=records[origin];root_cid=root_check.get('guid')
        if not root_cid:continue
        item_id=(original.get('item') or {}).get('guid')
        try:
            rows=[records[sid] for sid in ids]
            if any((line.get('item') or {}).get('guid')!=item_id for _,line in rows):continue
            if any(line.get('displayName')!=original.get('displayName') for _,line in rows):continue
            size=mapping['items'][item_id]['size']
            if any(mapping['groups'].get((line.get('itemGroup') or {}).get('guid'),size)!=size for _,line in rows):continue
            # An excluded/voided child may mean the quantity is no longer whole.
            # All accepted live branches must stay within the same check family.
            # Siblings split from one shared parent check are the same family.
            home=family(root_cid)
            if not home or any(family(check.get('guid'))!=home for check,_ in rows):continue
            quantities=[decimal(line.get('quantity')) for _,line in rows]
            if any(q<=0 for q in quantities):continue
            total=sum(quantities,Decimal(0));whole=total.to_integral_value(rounding=ROUND_HALF_UP)
            if whole<1 or abs(total-whole)>Decimal('0.000001'):continue
            unit=decimal(original.get('receiptLinePrice'))
            if any(decimal(line.get('receiptLinePrice'))!=unit for _,line in rows):continue
            # Toast's line price includes its extras; the pizza itself must explain the rest.
            bases=[decimal(line.get('preDiscountPrice'))-extras(line) for _,line in rows]
            gross=sum(bases,Decimal(0))
            if abs(gross-unit*whole)>Decimal('0.01'):continue
            # Check each allocation as well, allowing a cent of currency rounding.
            if any(abs(base-unit*q)>Decimal('0.01') for base,q in zip(bases,quantities)):continue
        except (ValueError,TypeError,AttributeError,InvalidOperation):continue
        lines=[line for _,line in rows]
        # The merged line carries every share's money, or item sales lose the other checks' part.
        shares={key:float(sum((Decimal(str(line[key])) for line in lines),Decimal(0))) for key in ('price','preDiscountPrice','tax')
                if all(line.get(key) is not None for line in lines)}
        replacement=dict(original,quantity=int(whole),splitOrigin=None,**shares,_sources=lines,
                         _checks=sorted({check.get('guid') for check,_ in rows if check.get('guid')}))
        replacements[origin]=replacement;removed.update(ids-{origin})
        counts['groups']+=1;counts['source_lines']+=len(ids);counts['whole_pizzas']+=int(whole)
    if not replacements:return order,counts
    revised=dict(order);revised['checks']=[]
    for check in order.get('checks') or []:
        revised_check=dict(check)
        revised_check['selections']=[replacements.get(line.get('guid'),line)
            for line in check.get('selections') or [] if line.get('guid') not in removed]
        revised['checks'].append(revised_check)
    return revised,counts
