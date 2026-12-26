"""Allowlisted nonpersonal relations. Raw Toast objects never reach the model."""
import re
import hashlib
from datetime import date
from decimal import Decimal, InvalidOperation
from .calculations import ET, parsed, still_ahead, check_metrics, money, reporting_week_start, labor_summary
from .pmix import product
from .whole_pizzas import EXCLUDED, PREFIX, load_mapping
from .pizza_splits import reconcile_pizza_splits
from .sales_breakdown import channel_of

def text(value):
    if not isinstance(value,str):return None
    return re.sub(r'[\x00-\x1f\x7f<>]',' ',value).strip()[:160] or None


def server_alias(reference):
    key=(reference or {}).get('guid')
    return 'Staff '+hashlib.sha256(key.encode()).hexdigest()[:16] if isinstance(key,str) and key else None

def numeric(value):
    if value is None or isinstance(value,bool):return None
    try:v=Decimal(str(value))
    except (InvalidOperation,ValueError,TypeError):return None
    return float(v) if v.is_finite() and abs(v)<=1e12 else None

def total(values):
    values=list(values)
    return None if any(v is None for v in values) else money(sum(Decimal(str(v)) for v in values))

def minutes(first,last):
    try:
        a,b=parsed(first),parsed(last)
        return round((b-a).total_seconds()/60,3) if a and b and b>=a else None
    except (ValueError,TypeError,OverflowError):return None

def daypart(hour):
    if hour is None:return None
    return 'lunch (before 4 PM)' if 4<=hour<16 else 'dinner (4-9 PM)' if 16<=hour<21 else 'late (9 PM on)'

def temporal(day,opened):
    try:dt=parsed(opened)
    except (ValueError,TypeError,OverflowError):dt=None
    local=dt.astimezone(ET) if dt else None;hour=local.hour if local else None
    return {'day':day.isoformat(),'weekday':day.strftime('%A'),
            'week':reporting_week_start(day,2).isoformat(),'hour':hour,'minute':local.minute if local else None,'daypart':daypart(hour)}

def channel(order,options):
    key=(order.get('diningOption') or {}).get('guid')
    if not key:return 'no dining option'
    value=channel_of(options.get(key) or {},order.get('source'))
    return None if value=='unknown' else value

def label(order,options,ref,absent):
    """An order without a table is known to have none; only an unreadable name is unknown."""
    key=(order.get(ref) or {}).get('guid')
    return text((options.get(key) or {}).get('name')) if key else absent

FAILED={'DENIED','VOIDED','CANCELLED','CANCELED','ERROR'}
def settled(payment):
    """Card tenders stay AUTHORIZED until the batch closes; gift cards always do. Both are real money."""
    status=payment.get('paymentStatus')
    return 'yes' if status in {'CAPTURED','AUTHORIZED'} else 'no' if status in FAILED else None

def net_tip(payment):
    refund=payment.get('refund') or {}
    tip,back=numeric(payment.get('tipAmount') or 0),numeric(refund.get('tipRefundAmount') or 0)
    return None if tip is None or back is None else round(tip-back,2)

def tip_facts(check,net):
    """Voluntary tips kept, mandatory gratuity, and the net sales a recorded tip could apply to."""
    if check.get('voided'):return {'tips':0.0,'gratuity':0.0,'tip_base':0.0}
    tips=paid=capable=Decimal(0);unknown=False;seen=set()
    for p in check.get('payments') or []:
        if p.get('guid') and p['guid'] in seen:continue
        seen.add(p.get('guid'))
        state=settled(p)
        if state=='no':continue
        tip,amount=net_tip(p),numeric(p.get('amount') or 0)
        if state is None and (tip or amount) or tip is None or amount is None:unknown=True;continue
        tips+=Decimal(str(tip));paid+=Decimal(str(amount))
        # Cash and app-paid orders record no tip here, so they cannot count against tip percent.
        if p.get('type') in {'CREDIT','GIFTCARD'}:capable+=Decimal(str(amount))
    charges=[numeric(c.get('chargeAmount')) for c in check.get('appliedServiceCharges') or [] if c.get('gratuity') is True]
    base=None if net is None else round(net*float(capable/paid),2) if paid>0 else 0.0
    return {'tips':None if unknown else float(tips),'gratuity':total(charges) if charges else 0.0,'tip_base':None if unknown else base}

def countable(line):
    return active(line) and not line.get('deferred') and line.get('selectionType') in (None,'NONE')

def tip_shares(order):
    """{id(line): its share of its own check's tips, by line price}. Shares add up to the check's tips."""
    shares={}
    for check in order.get('checks') or []:
        if not active(check):continue
        lines=[s for s in check.get('selections') or [] if countable(s)]
        tips=tip_facts(check,0)['tips'];prices=[max(0,numeric(s.get('price')) or 0) for s in lines]
        whole=sum(prices)
        for line,price in zip(lines,prices):
            # A fully comped check still has a real tip: share it evenly.
            shares[id(line)]=None if tips is None else tips*(price/whole if whole else 1/len(lines))
    return shares

def metrics(check):
    try:return tuple(float(x) for x in check_metrics(check))
    except (ValueError,TypeError,KeyError,InvalidOperation):return None,None,None

def active(value):return not (value.get('deleted') or value.get('voided'))

def check_row(check,base,index):
    net,discounts,refunds=metrics(check)
    return {**base,'check_key':check.get('guid') or base['order_key']+':c'+str(index),
            'check_number':str(check.get('displayNumber')) if re.fullmatch(r'\d{1,12}',str(check.get('displayNumber',''))) else None,
            'payment_status':text(check.get('paymentStatus')),
            'state':'voided' if check.get('voided') or base['state']=='voided' else 'active',
            'net_sales':net,'discounts':discounts,'refunds':refunds,'tax':numeric(check.get('taxAmount')),
            'check_total':numeric(check.get('totalAmount')),**tip_facts(check,net),
            'duration_minutes':minutes(check.get('openedDate'),check.get('closedDate'))}

def order_relations(orders,day,now,dataset,options=None,names=None,mapping=None,state='active',closeout=4):
    """Yield one row per selected grain; parent monetary values never fan out."""
    options,names=options or {},names or {}
    if mapping is None:
        try:mapping,_=load_mapping()
        except (ValueError,OSError):mapping={'items':{},'groups':{}}
    seen_orders=set();seen_rows=set()
    for oi,original in enumerate(orders):
        if original.get('deleted') or original.get('excessFood'):continue
        if original.get('businessDate') and str(original['businessDate'])!=day.strftime('%Y%m%d'):
            raise ValueError('Unexpected order business date.')
        if still_ahead(original,day,now,closeout):continue
        order_key=original.get('guid') or day.isoformat()+':o'+str(oi)
        if order_key in seen_orders:continue
        seen_orders.add(order_key)
        order=original;shares=tip_shares(original) if dataset=='items' else {}
        if dataset=='items':order,_=reconcile_pizza_splits(original,mapping)
        base={**temporal(day,order.get('openedDate')),'order_key':order_key,
              'order_number':str(order.get('displayNumber')) if re.fullmatch(r'\d{1,12}',str(order.get('displayNumber',''))) else None,
              'order_source':text(order.get('source')),'channel':channel(order,options),
              'server':server_alias(order.get('server')),
              'table':label(order,options,'table','No table'),'revenue_center':label(order,options,'revenueCenter','No revenue center'),
              'dining_option':label(order,options,'diningOption','No dining option'),
              'state':'voided' if order.get('voided') else 'active'}
        checks=[];seen_checks=set()
        for ci,c in enumerate(order.get('checks') or []):
            if c.get('deleted'):continue
            key=c.get('guid') or str(ci)
            if key in seen_checks:continue
            seen_checks.add(key);checks.append((ci,c))
        if dataset=='orders':
            if not checks or state!='all' and base['state']!=state:continue
            rows=[check_row(c,base,i) for i,c in checks if active(c)]
            if not rows and base['state']=='active':continue
            yield {**base,**{field:total(r[field] for r in rows) for field in ('net_sales','discounts','refunds','tax','check_total','tips','gratuity','tip_base')},
                   'guest_count':numeric(order.get('numberOfGuests')),'checks':len(rows),
                   'duration_minutes':minutes(order.get('openedDate'),order.get('closedDate'))}
            continue
        for ci,check in checks:
            cb=check_row(check,base,ci)
            parent_void=cb['state']=='voided'
            if dataset=='checks':
                if state=='all' or cb['state']==state:yield cb
                continue
            # Child amounts are never silently turned into check sales.
            if parent_void and state=='active':continue
            if dataset=='payments':
                if parent_void:continue
                for pi,p in enumerate(check.get('payments') or []):
                    key=p.get('guid') or cb['check_key']+':p'+str(pi)
                    if ('payment',key) in seen_rows:continue
                    seen_rows.add(('payment',key))
                    refund=p.get('refund') or {}
                    yield {**cb,'payment_key':key,'payment_type':text(p.get('type')),'card_type':text(p.get('cardType')),
                           'status':text(p.get('paymentStatus')),'refund_status':text(p.get('refundStatus')),
                           'settled':settled(p),'tip_net':net_tip(p),
                           'amount':numeric(p.get('amount')),'tip':numeric(p.get('tipAmount')),
                           'refund':numeric(refund.get('refundAmount')) if refund else 0,
                           'refund_tip':numeric(refund.get('tipRefundAmount')) if refund else 0}
                continue
            if dataset=='service_charges':
                if parent_void:continue
                for charge in check.get('appliedServiceCharges') or []:
                    yield {**cb,'charge':text(charge.get('name')),'category':text(charge.get('serviceChargeCategory')),
                           'gratuity':str(charge.get('gratuity')).lower() if type(charge.get('gratuity')) is bool else None,
                           'amount':numeric(charge.get('chargeAmount'))}
                continue
            if dataset=='discounts':
                for d in check.get('appliedDiscounts') or []:
                    ds='voided' if parent_void or d.get('voided') else 'active'
                    if state=='all' or ds==state:
                        yield {**cb,'state':ds,'discount':text(d.get('name')),'level':'check','item':None,'amount':numeric(d.get('discountAmount'))}
            for si,s in enumerate(check.get('selections') or []):
                if s.get('deleted') or s.get('deferred') or s.get('selectionType') not in (None,'NONE'):continue
                key=s.get('guid') or cb['check_key']+':s'+str(si)
                if ('selection',key) in seen_rows:continue
                seen_rows.add(('selection',key))
                ss='voided' if parent_void or s.get('voided') else 'active'
                sb={**cb,'state':ss,'selection_key':key}
                if dataset=='discounts':
                    for d in s.get('appliedDiscounts') or []:
                        ds='voided' if ss=='voided' or d.get('voided') else 'active'
                        if state=='all' or ds==state:
                            yield {**sb,'state':ds,'discount':text(d.get('name')),'level':'item','item':text(s.get('displayName')),'amount':numeric(d.get('discountAmount'))}
                    continue
                if state!='all' and ss!=state:continue
                if dataset=='items':
                    name=text(s.get('displayName'));group=names.get((s.get('itemGroup') or {}).get('guid'))
                    identity=mapping.get('items',{}).get((s.get('item') or {}).get('guid'))
                    kind,size=product(name or '')
                    group_size=mapping.get('groups',{}).get((s.get('itemGroup') or {}).get('guid'))
                    prefix=PREFIX.get((name or '').split()[0].casefold()) if name else None
                    valid_identity=identity and identity.get('size')==prefix and (not group_size or group_size==prefix)
                    pizza_size=identity.get('size') if valid_identity and not EXCLUDED.search((name or '')+' '+(group or '')) else None
                    suspected=bool(identity or re.search(r'\bpizza\b',name or '',re.I) or
                        (s.get('itemGroup') or {}).get('guid') in mapping.get('groups',{})) and not EXCLUDED.search((name or '')+' '+(group or ''))
                    quantity=numeric(s.get('quantity'))
                    if s.get('splitOrigin'):quantity=None
                    if quantity is not None and quantity<0:quantity=None
                    parts=[shares.get(id(line)) for line in s.get('_sources') or [s]] if ss=='active' else [0.0]
                    yield {**sb,'item':name,'menu_group':text(group),
                           'split_checks':' '.join(s.get('_checks') or []) or None,  # Every check a split pizza was paid on.
                           'allocated_tip':None if None in parts else round(sum(parts),4),
                           'sales_category':text(names.get((s.get('salesCategory') or {}).get('guid'))),
                           'item_kind':'whole_pizza' if pizza_size else kind or (None if suspected else 'other'),
                           'pizza_size':pizza_size or (None if suspected else 'Not a pizza'),'quantity':quantity,
                           'known_pieces':quantity*size if kind and size is not None and quantity is not None else None,
                           'price':numeric(s.get('price')),'pre_discount_price':numeric(s.get('preDiscountPrice')),'tax':numeric(s.get('tax'))}
                if dataset=='modifiers':
                    def visit(mods,depth):
                        if depth>12:raise ValueError('Modifier depth exceeds limit.')
                        for mi,m in enumerate(mods or []):
                            if m.get('deleted') or m.get('deferred'):continue
                            ms='voided' if ss=='voided' or m.get('voided') else 'active'
                            if state=='all' or ms==state:
                                yield {**sb,'state':ms,'selection_key':m.get('guid') or key+':m'+str(depth)+':'+str(mi),
                                       'item':text(m.get('displayName') or names.get((m.get('item') or {}).get('guid'))),
                                       'parent_item':text(s.get('displayName')),'depth':depth,
                                       'option_group':text(names.get((m.get('optionGroup') or {}).get('guid'))),
                                       'quantity':None if s.get('splitOrigin') else numeric(m.get('quantity')),'price':numeric(m.get('price'))}
                            yield from visit(m.get('modifiers'),depth+1)
                    yield from visit(s.get('modifiers'),1)

def time_relations(entries,day,now,jobs,closeout,overtime_multiplier):
    seen=set()
    for i,e in enumerate(entries):
        if e.get('deleted'):continue
        key=e.get('guid') or day.isoformat()+':e'+str(i)
        if key in seen:continue
        seen.add(key)
        result=labor_summary([e],[],now,0,overtime_multiplier)
        yield {**temporal(day,e.get('inDate')),'entry_key':key,
               'employee_key':(e.get('employeeReference') or {}).get('guid'),
               'job':text(jobs.get((e.get('jobReference') or {}).get('guid'))),
               'status':'closed' if e.get('outDate') else 'clocked_in',
               'regular_hours':numeric(e.get('regularHours')),'overtime_hours':numeric(e.get('overtimeHours')),
               'hours':result['hours'] if result['hours_complete'] else None,'cost':result['cost']}

def menu_relations(menus):
    def groups(groups,menu):
        for g in groups or []:
            for item in g.get('menuItems') or []:
                yield {'menu':text(menu),'menu_group':text(g.get('name')),'item':text(item.get('name')),
                       'base_price':numeric(item.get('price')),'item_key':item.get('guid')}
            yield from groups_walk(g.get('menuGroups'),menu)
    groups_walk=groups
    for menu in menus.get('menus') or []:yield from groups_walk(menu.get('menuGroups'),menu.get('name'))

def payment_relation(p,day,basis):
    """Payment-event grain, intentionally independent of fulfillment date."""
    refund=p.get('refund') or {};void=p.get('voidInfo') or {}
    stamp=p.get('paidDate') if basis=='paid' else refund.get('refundDate') if basis=='refund' else void.get('voidDate')
    expected=p.get('paidBusinessDate') if basis=='paid' else refund.get('refundBusinessDate') if basis=='refund' else void.get('voidBusinessDate')
    if str(expected)!=day.strftime('%Y%m%d'):raise ValueError('Payment event business date differs.')
    return {**temporal(day,stamp),'order_key':p.get('orderGuid'),'check_key':p.get('checkGuid'),
            'payment_key':p.get('guid'),'state':'voided' if basis=='void' else 'active',
            'payment_type':text(p.get('type')),'card_type':text(p.get('cardType')),
            'status':text(p.get('paymentStatus')),'refund_status':text(p.get('refundStatus')),
            'settled':settled(p),'tip_net':net_tip(p),
            'amount':numeric(p.get('amount')),'tip':numeric(p.get('tipAmount')),
            'refund':numeric(refund.get('refundAmount')) if refund else 0,
            'refund_tip':numeric(refund.get('tipRefundAmount')) if refund else 0}
