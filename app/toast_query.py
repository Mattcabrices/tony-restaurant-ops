"""Bounded Toast research queries over explicit, source-attributed projections."""
import asyncio
from collections import Counter,defaultdict
from datetime import date,datetime,timedelta,timezone
from decimal import Decimal
import json
import sqlite3
import re
import statistics
import time
import uuid
from itertools import islice
from .calculations import bounds,business_day,closed_holiday,money
from .providers import ProviderError
from .item_sales import menu_names
from .storage import utcnow
from .toast_labels import names_pending,resolve_labels
from .toast_query_contracts import ToastQuery,FIELDS,MAX_PAGES,MAX_REQUESTS,capabilities
from .toast_projection import order_relations,time_relations,menu_relations,payment_relation,text,numeric,server_alias

UUID=re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
SNAPSHOTS={'menu','jobs','inventory'}
MONEY_FIELDS={'net_sales','discounts','refunds','tax','check_total','price','pre_discount_price',
              'amount','tip','refund','refund_tip','cost','base_price','tips','gratuity','tip_base','tip_net','allocated_tip'}
SETTLE=timedelta(hours=48) # Card tips and edits are still moving just after a day closes.
DEFINITIONS={
 'orders':'One order per business date. Net sales sum active checks using existing discount/refund/deferred/fundraising rules.',
 'checks':'One check. Net sales is check.amount less recorded payment refundAmount and existing exclusions. Tax is separate. tips are voluntary tips kept; cash tips are not recorded in Toast.',
 'items':'Top-level selections, with verified linked pizza splits reconciled. Quantity is ordered units, not line count or ingredient use. Unknown split quantities are null. allocated_tip is the item\'s price share of its check\'s tips.',
 'modifiers':'Nested modifier selections, separate from top-level items. Recorded quantity is counted once, never multiplied by parent quantity. Not inventory use.',
 'payments':'Payment records, not net sales. amount excludes voluntary tip; tip is separate. Refunds and refunded tips are separate. Use settled=yes for real money: CAPTURED plus AUTHORIZED (cards awaiting the nightly batch, and gift cards). DENIED/VOIDED/CANCELLED/ERROR are settled=no. tip_net is tip less refunded tip.',
 'discounts':'Check-level plus item-level discount records. Amount is the recorded discountAmount, not a separate sales measure.',
 'service_charges':'Applied check service charges. Gratuity flag distinguishes mandatory gratuity from other charges, not voluntary payment tips.',
 'time_entries':'Toast recorded time entries by clock-in business date; shifts recorded only in another timeclock system are absent. Running hours are estimates. Unknown payroll values are null; cost is not reconciled payroll.',
 'menu':'Current catalog placements and configured base prices. count is menu placements; count_distinct item_key is unique item identities. Advanced/time/size pricing and activation may differ. Not stock or allergen safety.',
 'jobs':'Current nondeleted Toast job configuration. A configured role is not proof of staff currently scheduled.',
 'inventory':'Current Toast OUT_OF_STOCK/QUANTITY records only. IN_STOCK items are omitted by this endpoint. Null quantity is not zero. Not recipes, purchasing, COGS or R365 inventory accounting.',
}

class QueryProblem(ValueError):
    """A question the caller can fix, such as an ambiguous name. Its text is safe to show."""
    def __init__(self,code,message,candidates=()):
        super().__init__(message);self.code=code;self.candidates=list(candidates)

def resolve_servers(query,names):
    """Turn first or full names in server filters into aliases. Returns who was matched."""
    matched={}
    def find(value):
        if value.startswith('Staff '):return [value]
        wanted=value.casefold().split()
        same=[a for a,n in names.items() if n.casefold().split()==wanted]
        # Whole words only: "Ann" must not match Joanna.
        same=same or [a for a,n in names.items() if wanted and all(w in n.casefold().split() for w in wanted)]
        people=sorted({names[a] for a in same})
        if not same:raise QueryProblem('server_not_found','No Toast employee is named '+value+'. Group by server to see names, or use get_toast_staff.')
        if len({p.casefold() for p in people})>1:
            raise QueryProblem('server_ambiguous','More than one employee matches '+value+': '+', '.join(people[:12])+'. Ask which one, or use the full name.',people[:12])
        # One person can have two Toast records after being rehired.
        matched[value]=people[0];return same
    for f in query.filters:
        if f.field!='server' or f.op=='is_null':continue
        found=[a for value in (f.value if isinstance(f.value,list) else [f.value]) for a in find(value)]
        if f.op=='ne':
            f.op,f.value='not_in',found
        else:f.op,f.value='in',found
    return matched

def bounded(iterator,limit=100000):
    rows=list(islice(iterator,limit+1))
    if len(rows)>limit:raise ProviderError('Projection row limit reached.')
    return rows

class Budget:
    def __init__(self,toast):self.toast=toast;self.requests=0;self.pages=0
    async def get(self,path,params=None,ttl=120):
        if self.requests>=MAX_REQUESTS:raise ProviderError('Toast query request budget reached.')
        self.requests+=1
        return await self.toast.get(path,params,ttl=ttl)
    async def orders(self,day):
        rows=[]
        for page in range(1,61):
            if self.pages>=MAX_PAGES:raise ProviderError('Toast query page budget reached.')
            self.pages+=1
            batch=await self.get('/orders/v2/ordersBulk',{'businessDate':day.strftime('%Y%m%d'),'page':page,'pageSize':100})
            if not isinstance(batch,list) or len(batch)>100 or any(not isinstance(x,dict) for x in batch):
                raise ProviderError('Invalid Toast orders response.')
            rows.extend(batch)
            if len(batch)<100:return rows
        raise ProviderError('Incomplete Toast day withheld.')

def match(row,f):
    v=row.get(f.field)
    if f.op=='is_null':return (v is None)==f.value
    if v is None:return None
    a=v.casefold() if isinstance(v,str) else v
    b=f.value.casefold() if isinstance(f.value,str) else f.value
    if f.op=='eq':return a==b
    if f.op=='ne':return a!=b
    if f.op=='contains':return b in a
    if f.op=='in':return a in [x.casefold() if isinstance(x,str) else x for x in b]
    if f.op=='not_in':return a not in [x.casefold() if isinstance(x,str) else x for x in b]
    if f.op=='gte':return a>=b
    if f.op=='lte':return a<=b
    return False

def measure(rows,m,uncertain=False):
    if m.field=='*':v=len(rows);missing=0
    elif m.op=='ratio':
        # From sums, never an average of row ratios. Rows missing either side are left out of both.
        pairs=[(r.get(m.field),r.get(m.per)) for r in rows];known=[(Decimal(str(a)),Decimal(str(b))) for a,b in pairs if a is not None and b is not None]
        missing=len(pairs)-len(known);below=sum((b for _,b in known),Decimal(0))
        v=round(float(sum((a for a,_ in known),Decimal(0))/below),4) if below>0 else None
    else:
        values=[r.get(m.field) for r in rows];missing=sum(v is None for v in values)
        known=[v for v in values if v is not None]
        if m.op=='count':v=len(known)
        elif m.op=='count_distinct':v=len(set(known))
        elif m.op=='sum':v=float(sum((Decimal(str(v)) for v in known),Decimal(0)))
        elif m.op=='avg':v=float(sum((Decimal(str(v)) for v in known),Decimal(0))/len(known)) if known else None
        elif m.op=='median':v=statistics.median(known) if known else None
        elif m.op=='min':v=min(known) if known else None
        else:v=max(known) if known else None
        if isinstance(v,float):v=money(v) if m.field in MONEY_FIELDS and m.op not in {'count','count_distinct'} else round(v,4)
    return {'value':None if missing or uncertain else v,'observed':v,'missing':missing}

def aggregate(rows,query,coverage_complete=True):
    selected=[];unknown=0
    for row in rows:
        tests=[match(row,f) for f in query.filters]
        if query.has:tests.append(row.get('_has_match'))
        if False in tests:continue
        if None in tests:unknown+=1;continue
        selected.append(row)
    groups=defaultdict(list)
    for row in selected:groups[tuple(row.get(f) for f in query.group_by)].append(row)
    if not groups and not query.group_by:groups[()]=[]
    uncertain=not coverage_complete or bool(unknown)
    totals={m.name:measure(selected,m,uncertain) for m in query.measures}
    result=[]
    for key,values in groups.items():
        dims=dict(zip(query.group_by,key))
        ms={m.name:measure(values,m,uncertain) for m in query.measures}
        result.append({'dimensions':dims,'measures':ms})
    sort=query.order_by or query.measures[0].name
    def sortkey(row):
        value=row['dimensions'].get(sort) if sort in query.group_by else row['measures'][sort]['observed']
        return (value is not None,value if value is not None else '')
    result.sort(key=sortkey,reverse=query.descending)
    for row in result:
        for name,m in row['measures'].items():
            denominator=totals[name]['value']
            # Shares of additive measures only; avg/min/max percentages are meaningless.
            additive=name.startswith(('sum:','count:'))
            m['share_percent']=money(100*m['value']/denominator) if additive and denominator and m['value'] is not None else None
            observed=totals[name]['observed']
            if additive and m['share_percent'] is None and observed and m['observed'] is not None:
                m['observed_share_percent']=money(100*m['observed']/observed)
    if query.filters or query.has:
        # "What percent of sales is table 12" written as a filter must not read as 100%.
        everything={m.name:measure(rows,m)['observed'] for m in query.measures if m.op in {'sum','count'}}
        for block in [totals]+[row['measures'] for row in result]:
            for name,whole in everything.items():
                if whole and block[name]['observed'] is not None:block[name]['share_of_all_percent']=money(100*block[name]['observed']/whole)
    missing_groups=sum(any(r.get(f) is None for f in query.group_by) for r in selected)
    exact=not uncertain and not missing_groups and all(x['missing']==0 for x in totals.values())
    return {'rows':result[:query.limit],'total_groups':len(result),'results_truncated':len(result)>query.limit,
            'totals':totals,'matched_rows':len(selected),'unknown_filter_rows':unknown,
            'missing_group_rows':missing_groups,'exact':exact}

def parents_of(row,key):
    """A pizza split over several checks belongs to each of them."""
    return {row[key],*(row.get('split_checks') or '').split()} if key=='check_key' else {row[key]}

def apply_contains(parents,orders,query,day,now,options,names,closeout=4):
    key='order_key' if query.dataset=='orders' else 'check_key'
    indices={};used=len(parents)
    for condition in query.has:
        if condition.dataset not in indices:
            values=bounded(order_relations(orders,day,now,condition.dataset,options,names,state=query.state,closeout=closeout),100000-used)
            used+=len(values)
            groups=defaultdict(list)
            for row in values:
                for parent in parents_of(row,key):groups[parent].append(row)
            indices[condition.dataset]=groups
    return apply_contains_indices(parents,query,indices)


def apply_contains_indices(parents,query,indices):
    key='order_key' if query.dataset=='orders' else 'check_key'
    for row in parents:
        states=[]
        for condition in query.has:
            outcomes=[]
            for child in indices[condition.dataset].get(row[key],[]):
                tests=[match(child,f) for f in condition.filters]
                outcomes.append(False if False in tests else None if None in tests else True)
            value=True if True in outcomes else None if None in outcomes else False
            if condition.mode=='not_exists':value=None if value is None else not value
            states.append(value)
        row['_has_match']=False if False in states else None if None in states else True
    return parents

class ToastExplorer:
    def __init__(self,toast,history=None):self.toast=toast;self.history=history;self.active=0;self.ledger=None

    async def _saved(self,query,closeout,wanted=None):
        """(matching-state rows, day metadata) from protected history; no Toast request."""
        if not self.history:return [],[]
        children={c.dataset for c in query.has}
        key='order_key' if query.dataset=='orders' else 'check_key'
        def needed(dataset,fields):return {'day','state',key,*fields,*(['split_checks'] if dataset=='items' else [])}
        base=needed(query.dataset,[*query.group_by,*(f.field for f in query.filters),*(m.field for m in query.measures),*(m.per for m in query.measures if m.per)])
        rows,metadata=await asyncio.to_thread(self.history.read,query.dataset,query.start,query.end,closeout,base)
        if query.state!='all':rows=[r for r in rows if r.get('state')==query.state]
        indices={}
        for dataset in children:
            fields=needed(dataset,[f.field for c in query.has if c.dataset==dataset for f in c.filters])
            values,child_metadata=await asyncio.to_thread(self.history.read,dataset,query.start,query.end,closeout,fields)
            # A concurrent replacement must not join different snapshots.
            if child_metadata!=metadata:raise ValueError('History changed during the query; retry.')
            groups=defaultdict(list)
            for row in values:
                if query.state=='all' or row.get('state')==query.state:
                    for parent in parents_of(row,key):groups[parent].append(row)
            indices[dataset]=groups
        if query.has:apply_contains_indices(rows,query,indices)
        return rows,metadata

    @staticmethod
    def _day_status(metadata,closeout):
        """Which saved days are whole. A day saved while still open is not."""
        complete={};closed=[];empty=[];partial=[]
        for r in metadata:
            day=date.fromisoformat(r['day']);seen=datetime.fromisoformat(r['observed_at'])
            if seen<bounds(day,closeout)[1]:partial.append(r['day'])
            elif r['confirmed']:complete[r['day']]=seen
            elif closed_holiday(day):complete[r['day']]=seen;closed.append(r['day'])
            else:empty.append(r['day'])
        return complete,closed,empty,partial

    async def _names(self,get,needed=True):
        """{alias: name} from Toast's employee list, for resolving and labelling servers."""
        employees=await get('/labor/v1/employees',ttl=300)
        if not isinstance(employees,list) or len(employees)>10000:raise ValueError('Invalid directory.')
        names={}
        for employee in employees:
            if not isinstance(employee,dict):raise ValueError('Invalid directory record.')
            alias=server_alias(employee)
            label=' '.join(x for x in (text(employee.get('chosenName') or employee.get('firstName')),text(employee.get('lastName'))) if x)
            if alias and label:names[alias]=label
        return names

    @staticmethod
    def _owner_names(rows,names):
        used=sorted({r.get('server') for r in rows}-{None})
        return {'kind':'toast_server_labels','rows':[{'alias':a,'name':names[a]} for a in used if a in names][:100]}

    async def _history(self,query,closeout,today,names):
        """Saved records only; source freshness is explicit."""
        rows,metadata=await self._saved(query,closeout)
        dates=[(query.start+timedelta(days=i)).isoformat() for i in range((query.end-query.start).days+1)]
        whole,closed,empty,partial=self._day_status(metadata,closeout)
        complete=[d for d in dates if d in whole];missing=[d for d in dates if d not in whole]
        rows=[r for r in rows if r['day'] in whole or r['day'] in partial]
        result=aggregate(rows,query,not missing)
        if names:result['_owner_only']=self._owner_names(rows,names)
        result.update(available=bool(metadata),schema_version='toast.query.v1',dataset=query.dataset,
            source='Protected Toast projection history',start=query.start.isoformat(),end=query.end.isoformat(),
            fresh_at=min((r['observed_at'] for r in metadata),default=None),
            newest_observation=max((r['observed_at'] for r in metadata),default=None),
            business_cutoff_hour=closeout,definition=DEFINITIONS[query.dataset],
            coverage={'complete_dates':complete,'missing_dates':missing,'unconfirmed_empty_dates':empty,'closed_holidays':closed,'partly_saved_dates':partial,
                'requests':0,'order_pages':0,'projected_rows':len(rows),'current_day_partial':query.end==today},
            limitations=['Saved revised records as of the stated observation times; later changes are unknown until reread.',
                'Missing dates and unknown fields withhold exact totals; narrow the query if its row bound is exceeded.',
                'Historical configuration labels reflect the catalog at collection time, not necessarily at time of sale.',
                'No guest contacts, wages, profit or complete labor is inferred.'])
        self._shorten(result)
        return result

    @staticmethod
    def _shorten(result):
        for field in ('complete_dates','missing_dates','unconfirmed_empty_dates','saved_dates'):
            if field not in result['coverage']:continue
            result['coverage'][field+'_count']=len(result['coverage'][field])
            if len(result['coverage'][field])>200:
                result['coverage'][field]=result['coverage'][field][:200]
                result['coverage']['date_lists_truncated']=True
        while len(json.dumps(result))>28000 and result['rows']:
            result['rows'].pop();result['results_truncated']=True

    async def rows(self,dataset,start,end,fields,closeout=4,now=None):
        """(rows with these fields, facts) for a fixed report; the same reads and rules as query().

        facts: covered (whole open days), missing, closed, names, and any error, never shortened.
        """
        collected={}
        value={'dataset':dataset,'start':str(start),'end':str(end),'measures':[{'op':'count','field':'*'}]}
        result=await self.query(value,closeout,now=now,collect=collected,extra=fields)
        facts={'covered':[],'missing':[],'closed':[],'names':{},**collected}
        facts['error']=result.get('error') or (None if facts['covered'] or facts['closed'] else 'Toast could not be read for these dates.')
        return facts.pop('rows',[]),facts

    async def query(self,value,closeout=4,overtime_multiplier=None,now=None,collect=None,extra=()):
        if isinstance(value,str):
            if len(value)>12000:raise ValueError('Query too large.')
            query=ToastQuery.model_validate_json(value)
        else:query=ToastQuery.model_validate(value)
        now=now or datetime.now(timezone.utc);today=business_day(now,closeout)
        if query.end and query.end>today:raise ValueError('Use booked orders or forecasts for future dates.')
        identity=uuid.uuid4().hex;started=time.monotonic()
        if self.ledger:self.ledger.start(identity,'toast:'+query.dataset)
        if self.active>=3:
            if self.ledger:self.ledger.finish(identity,'busy',0,'toast_query_busy')
            return {'available':False,'request_id':identity,'error_code':'toast_query_busy','reason':'Three Toast queries are active; retry shortly.'}
        self.active+=1
        budget=Budget(self.toast);rows=[];completed=[];failed=[];issues=[];empty_dates=[];owner_names={};closed=[];saved_dates=[];saved=[];unsettled=set();problem=None;matched={}
        needed=set(query.group_by)|{m.field for m in query.measures}|{f.field for f in query.filters}|set(extra)
        combine=query.source=='auto' and self.history is not None and query.dataset not in SNAPSHOTS|{'time_entries'} and query.time_basis=='order'
        try:
            async with asyncio.timeout(120):
                if 'server' in needed:
                    names_wanted=any(f.field=='server' and f.op!='is_null' and any(not str(v).startswith('Staff ') for v in (f.value if isinstance(f.value,list) else [f.value])) for f in query.filters)
                    try:owner_names=await self._names(budget.get if query.source!='history' else self.toast.get)
                    except (ProviderError,ValueError,AttributeError):
                        if names_wanted:raise QueryProblem('server_names_unavailable','Toast did not return its employee list, so a server name cannot be looked up right now.') from None
                        issues.append('Staff names unavailable; server pseudonyms remain usable.')
                    matched=resolve_servers(query,owner_names)
                if query.source=='history':
                    result=await self._history(query,closeout,today,owner_names)
                    if matched:result['matched_servers']=matched
                    elapsed=int((time.monotonic()-started)*1000)
                    result.update(request_id=identity,elapsed_ms=elapsed)
                    if self.ledger:self.ledger.finish(identity,'complete' if result['exact'] else 'partial',elapsed)
                    return result
                names={};options=await asyncio.to_thread(self.history.labels) if self.history else {};jobs={}
                if combine:
                    saved,metadata=await self._saved(query if not extra else query.model_copy(update={'group_by':list(dict.fromkeys([*query.group_by,*extra]))}),closeout)
                    whole,closed,_,_=self._day_status(metadata,closeout)
                    # Reread days whose tips and edits may still have been moving when they were saved.
                    usable={d for d,seen in whole.items() if seen>=bounds(date.fromisoformat(d),closeout)[1]+SETTLE}
                    unsettled=set(whole)-usable
                    span=[(query.start+timedelta(days=i)).isoformat() for i in range((query.end-query.start).days+1)]
                    toread=[d for d in span if d not in usable]
                    if len(toread)>31:
                        # Unsaved days first; an early copy of a day is better than no copy.
                        toread=sorted(sorted(toread,key=lambda d:(d not in unsettled,d))[-31:])
                        if any(d not in usable and d not in unsettled and d not in toread for d in span):
                            issues.append('More than 31 dates are not saved yet; the newest 31 of them were read and the rest are listed as missing.')
                    rows=[r for r in saved if r['day'] in usable]
                    completed=sorted(usable);saved_dates=sorted(usable);closed=[d for d in closed if d in usable]
                    live_days=set(toread)
                else:live_days=None
                fetch=live_days is None or bool(live_days)
                if fetch and (self.history or query.dataset in {'items','modifiers','menu','inventory'} or query.has):
                    try:
                        menus=await budget.get('/menus/v2/menus',ttl=3600)
                        if not isinstance(menus,dict):raise ValueError('Malformed menu.')
                        names=menu_names(menus)
                    except (ProviderError,ValueError,TypeError):
                        menus=None;issues.append('Current menu labels could not be resolved; relevant fields remain unknown.')
                if query.dataset=='menu':
                    if not menus:raise ProviderError('Current menu unavailable.')
                    rows=bounded(menu_relations(menus))
                elif query.dataset=='jobs':
                    values=await budget.get('/labor/v1/jobs',ttl=300)
                    if not isinstance(values,list) or len(values)>100000:raise ProviderError('Invalid jobs response.')
                    rows=[{'job':text(j.get('title')),'tipped':str(j.get('tipped')).lower() if type(j.get('tipped')) is bool else None,
                           'wage_frequency':text(j.get('wageFrequency')),'job_key':j.get('guid')} for j in values if not j.get('deleted')]
                elif query.dataset=='inventory':
                    values=await budget.get('/stock/v1/inventory')
                    if isinstance(values,dict):values=values.get('items')
                    if not isinstance(values,list) or len(values)>100000:raise ProviderError('Invalid stock response.')
                    rows=[{'item':text(names.get(v.get('guid') or (v.get('menuItem') or {}).get('guid'))),
                           'item_key':v.get('guid'),'status':text(v.get('status')),'quantity':numeric(v.get('quantity'))} for v in values]
                else:
                    if query.dataset=='time_entries' and 'job' in needed:
                        try:
                            values=await budget.get('/labor/v1/jobs',ttl=300)
                            jobs={j['guid']:j.get('title') for j in values if isinstance(j,dict) and j.get('guid')}
                        except (ProviderError,ValueError,TypeError):issues.append('Job labels unavailable; unresolved roles are unknown.')
                    # Newest first, so a time or page limit costs the oldest days, never today.
                    day=query.end
                    while day>=query.start:
                        if live_days is not None and day.isoformat() not in live_days:
                            day-=timedelta(days=1);continue
                        try:
                            if query.dataset=='payments' and query.time_basis!='order':
                                ids=await budget.get('/orders/v2/payments',{query.time_basis+'BusinessDate':day.strftime('%Y%m%d')})
                                if not isinstance(ids,list) or len(ids)>100000 or any(not isinstance(k,str) or not UUID.fullmatch(k) for k in ids):raise ProviderError('Invalid payment identifiers.')
                                # Bulk-read caches most payment objects; only hydrate remaining GUIDs.
                                cached={}
                                try:
                                    orders=await budget.orders(day)
                                    cached={p.get('guid'):p for o in orders for c in o.get('checks') or [] for p in c.get('payments') or []}
                                except ProviderError:pass
                                projected=[]
                                for payment_id in dict.fromkeys(ids):
                                    payment=cached.get(payment_id)
                                    if payment is None:payment=await budget.get('/orders/v2/payments/'+payment_id)
                                    if not isinstance(payment,dict) or payment.get('guid')!=payment_id:raise ProviderError('Invalid payment record.')
                                    projected.append(payment_relation(payment,day,query.time_basis))
                            elif query.dataset=='time_entries':
                                values=await budget.get('/labor/v1/timeEntries',{'businessDate':day.strftime('%Y%m%d')})
                                if not isinstance(values,list) or any(not isinstance(v,dict) for v in values):raise ProviderError('Invalid time entries.')
                                projected=bounded(time_relations(values,day,now,jobs,closeout,overtime_multiplier),100000)
                            else:
                                orders=await budget.orders(day)
                                if not orders and day<today and closed_holiday(day):closed.append(day.isoformat())
                                elif not orders and day<today:
                                    empty_dates.append(day.isoformat())
                                    issues.append('An empty historical order response does not establish a zero-sales day or vendor retention coverage.')
                                kinds={ref for ref,fields in (('diningOption',{'channel','dining_option'}),('table',{'table'}),('revenueCenter',{'revenue_center'})) if self.history or fields&needed}
                                # Keep request room for the remaining order pages.
                                if kinds and await resolve_labels(budget.get,orders,options,kinds,limit=max(0,min(90,MAX_REQUESTS-MAX_PAGES-budget.requests+budget.pages))):
                                    issues.append('Some configuration labels unavailable; affected fields are unknown.')
                                projected=bounded(order_relations(orders,day,now,query.dataset,options,names,state=query.state,closeout=closeout),100000)
                                if query.has:projected=apply_contains(projected,orders,query,day,now,options,names,closeout)
                                # Never save a day whose names could not be read: it would stay nameless.
                                if self.history and menus is not None and not names_pending(orders,options):
                                    try:await asyncio.to_thread(self.history.capture,orders,day,now,closeout,options,names)
                                    except (OSError,ValueError,sqlite3.Error):issues.append('Local history update unavailable; live answer remains usable.')
                            if len(rows)+len(projected)>600000:raise ProviderError('Projection row limit reached.')
                            rows.extend(projected);completed.append(day.isoformat())
                        except (ProviderError,ValueError,TypeError,KeyError,AttributeError,OverflowError) as error:
                            failed.append(day.isoformat());issues.append('A requested business date could not be read completely; that date is withheld.')
                            # A single bad date must not erase later available dates. Stop on
                            # exhausted budgets or explicit account denial, not ordinary gaps.
                            if budget.requests>=MAX_REQUESTS or budget.pages>=MAX_PAGES or any(code in str(error) for code in ('HTTP 401','HTTP 403')):break
                        day-=timedelta(days=1)
        except asyncio.CancelledError:
            if self.ledger:self.ledger.finish(identity,'interrupted',int((time.monotonic()-started)*1000),'request_cancelled')
            raise
        except QueryProblem as error:problem=error
        except (ProviderError,ValueError,TypeError,KeyError,AttributeError,OverflowError,TimeoutError,sqlite3.Error,OSError):
            issues.append('Toast source read was unavailable or exceeded its bounded budget; no missing values were invented.')
        finally:self.active-=1
        if problem:
            if self.ledger:self.ledger.finish(identity,'unavailable',int((time.monotonic()-started)*1000),problem.code)
            return {'available':False,'exact':False,'request_id':identity,'error_code':problem.code,'error':str(problem),'candidates':problem.candidates,'rows':[],'totals':{}}
        # When a reread failed, was skipped or came back empty, the earlier whole copy still stands.
        early=sorted(d for d in unsettled if d not in completed or d in empty_dates)
        if early:
            rows.extend(r for r in saved if r['day'] in early)
            completed=sorted({*completed,*early});saved_dates=sorted({*saved_dates,*early})
            empty_dates=[d for d in empty_dates if d not in early]
            issues.append('Saved copies from soon after closing were used for: '+', '.join(early[:20])+'. Later tip or refund changes on those days may be missing.')
        completed.sort()
        dates=[] if query.dataset in SNAPSHOTS else [(query.start+timedelta(days=i)).isoformat() for i in range((query.end-query.start).days+1)]
        missing=[d for d in dates if d not in completed]
        complete=not missing and not empty_dates and (bool(rows) or not issues)
        if collect is not None:
            # A day whose orders could not be confirmed is a gap, and a closed holiday is not a trading day.
            gaps=set(missing)|set(empty_dates)
            collect.update(rows=[r for r in rows if r['day'] not in gaps],missing=sorted(gaps),closed=sorted(closed),names=owner_names,early=early,
                covered=[d for d in completed if d not in gaps and d not in closed])
        result=aggregate(rows,query,complete)
        if owner_names:
            result['_owner_only']=self._owner_names(rows,owner_names)
        if matched:result['matched_servers']=matched
        if query.end==today:issues.append('Current business day is still in progress; these are observed-to-date values.')
        result.update({'available':bool(completed) if dates else complete,'schema_version':'toast.query.v1','dataset':query.dataset,
                       'source':'Saved Toast history plus Toast read-only API' if saved_dates else 'Toast read-only API','start':query.start.isoformat() if query.start else None,
                       'end':query.end.isoformat() if query.end else None,'fresh_at':utcnow(),'cache_max_age_seconds':120,
                       'time_basis':('Eastern '+query.time_basis+' payment event business date; hour is event time' if query.time_basis!='order' else 'Eastern order business date; hour is order-open time (time_entries: clock-in time)'),
                       'business_cutoff_hour':closeout,'definition':DEFINITIONS[query.dataset],
                       'coverage':{'complete_dates':completed,'missing_dates':missing,'requests':budget.requests,
                                   'unconfirmed_empty_dates':empty_dates,'closed_holidays':closed,'saved_dates':saved_dates,'order_pages':budget.pages,
                                   'projected_rows':len(rows),'current_day_partial':query.end==today},
                       'limitations':list(dict.fromkeys(issues))+[
                           'All values are current revised API records, not historical point-in-time snapshots.',
                           'Counts/sums match the selected dataset grain. Missing fields and incomplete dates withhold exact values; observed is not an exact total.',
                           'No guest/contact/card data, employee identities, credentials or unrestricted source records are returned.',
                           'No inventory usage, COGS, profit, causal impact or complete labor is inferred.']})
        elapsed=int((time.monotonic()-started)*1000)
        if query.source=='history':result.update(source='Protected Toast projection history',fresh_at=None,available=False)
        result.update(request_id=identity,elapsed_ms=elapsed)
        self._shorten(result)
        if self.ledger:self.ledger.finish(identity,'unavailable' if not result['available'] else 'complete' if result['exact'] else 'partial',elapsed)
        return result

    async def staff(self,status='nondeleted',include_names=False):
        try:
            async with asyncio.timeout(60):
                return await self._staff(status,include_names)
        except TimeoutError:raise ProviderError('Toast roster read timed out.') from None

    async def _staff(self,status,include_names):
        if status not in {'nondeleted','deleted','all'} or type(include_names) is not bool:raise ValueError('Invalid roster query.')
        values=await self.toast.get('/labor/v1/employees',ttl=300)
        if not isinstance(values,list) or len(values)>10000 or any(not isinstance(e,dict) for e in values):raise ProviderError('Invalid employee response.')
        roles={};roles_available=True
        try:
            jobs=await self.toast.get('/labor/v1/jobs',ttl=300)
            if not isinstance(jobs,list):raise ValueError('Invalid jobs.')
            roles={j.get('guid'):text(j.get('title')) for j in jobs if isinstance(j,dict) and j.get('guid')}
        except (ProviderError,ValueError,TypeError):roles_available=False
        counts=Counter();seen=set();selected=[];unknown_ids=0
        for e in values:
            key=e.get('guid')
            if not key:unknown_ids+=1;continue
            if key in seen:continue
            seen.add(key)
            state='deleted' if e.get('deleted') is True else 'nondeleted' if e.get('deleted') is False else 'unknown'
            counts[state]+=1
            if status!='all' and status!=state:continue
            jobs=sorted({roles.get(j.get('guid')) or 'Unresolved role' for j in e.get('jobReferences') or [] if isinstance(j,dict)})
            first=e.get('chosenName') or e.get('firstName')
            name=' '.join(x for x in (text(first),text(e.get('lastName'))) if x) or 'Unnamed employee record'
            selected.append({'name':name,'status':state,'roles':jobs})
        result={'available':True,'source':'Toast labor employees + jobs','fresh_at':utcnow(),'cache_max_age_seconds':300,
                'status_filter':status,'count':len(selected),'nondeleted_records':counts['nondeleted'],
                'deleted_records':counts['deleted'],'unknown_status_records':counts['unknown'],
                'records_without_identity':unknown_ids,'roles_available':roles_available,'names_requested':include_names,
                'limitations':['Nondeleted Toast records are not proof of current employment, scheduling, or a complete HR roster.',
                               'Toast labor excludes staff clocking only into another system. No pay rates, contacts, passcodes or payroll identifiers are disclosed.',
                               'Requested names are rendered locally to the authenticated owner, excluded from AI context and stored encrypted separately.']}
        if include_names:
            selected.sort(key=lambda e:e['name'].casefold())
            owner={'kind':'toast_staff','rows':selected[:300],'truncated':len(selected)>300}
            while len(json.dumps(owner))>24000 and owner['rows']:
                owner['rows'].pop();owner['truncated']=True
            result['_owner_only']=owner
        return result

def staff_text(value):
    """Owner-only rendering, never a model prompt or ordinary message history."""
    if isinstance(value,dict) and value.get('kind')=='toast_server_labels':
        return 'Toast server labels (configured identities, not performance assessments):\n'+'\n'.join(row['alias']+' = '+row['name'] for row in value['rows'])
    if not isinstance(value,dict) or value.get('kind')!='toast_staff':return ''
    lines=['Toast staff roster (configured records):']
    for row in value['rows']:
        line='• '+row['name']+' — '+row['status']+(' — '+', '.join(row['roles']) if row['roles'] else '')
        if sum(map(len,lines))+len(line)>22000:
            lines.append('List truncated at the private reply size limit; narrow the roster status filter.');break
        lines.append(line)
    if value.get('truncated'):lines.append('List truncated at the record/private reply size limit; narrow the roster status filter.')
    return '\n'.join(lines)
