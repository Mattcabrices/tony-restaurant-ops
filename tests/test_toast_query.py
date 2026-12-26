import copy
import json
from datetime import date,datetime,timezone
from types import SimpleNamespace
import pytest
pytest.importorskip('msal', reason='Operational Windows dependencies required.')

pytestmark = pytest.mark.usefixtures('sample_restaurant')
from pydantic import ValidationError
from fastapi.testclient import TestClient
from app.toast_query_contracts import ToastQuery,FIELDS,MAX_PAGES,MAX_REQUESTS,capabilities
from app.toast_query import ToastExplorer,aggregate,staff_text,Budget
from app.toast_projection import order_relations,menu_relations,time_relations,payment_relation
from app.toast_query import apply_contains
from app.agent import scrub
from app.operations import Operations,TOOLS
from app.providers import ProviderError
from app.calculations import ET
from app.main import create_app
from app.code_proposals import allowed_path

DAY=date(2026,11,4)
NOW=datetime(2026,11,6,16,tzinfo=timezone.utc)
MAPPING={'items':{'pizza':{'size':'Lrg'}},'groups':{},'version':'test'}

def query(dataset='checks',**kwargs):
    return ToastQuery.model_validate({'dataset':dataset,'start':DAY.isoformat(),'end':DAY.isoformat(),**kwargs})

def order():
    return {'guid':'o1','businessDate':'20261104','displayNumber':'901','openedDate':'2026-11-04T17:00:00-05:00',
      'closedDate':'2026-11-04T18:00:00-05:00','numberOfGuests':3,'source':'In Store',
      'customer':{'phone':'PRIVATE_PHONE'},'server':{'guid':'PRIVATE_STAFF'},
      'checks':[{'guid':'c1','displayNumber':'1','amount':50,'totalAmount':54,'taxAmount':4,'paymentStatus':'CLOSED',
        'tabName':'PRIVATE_TAB','customer':{'email':'PRIVATE_EMAIL'},
        'appliedDiscounts':[{'name':'Manager discount','discountAmount':5}],
        'payments':[{'guid':'p1','type':'CREDIT','cardType':'VISA','paymentStatus':'CAPTURED','amount':54,'tipAmount':10,
                     'refund':{'refundAmount':2,'tipRefundAmount':1},'last4Digits':'9999','first6Digits':'123456'}],
        'appliedServiceCharges':[{'name':'Delivery charge','chargeAmount':3,'gratuity':False}],
        'selections':[{'guid':'s1','displayName':'Large Cheese','item':{'guid':'pizza'},'quantity':2,
          'price':40,'preDiscountPrice':45,'tax':3,'modifiers':[{'guid':'m1','displayName':'Extra cheese','quantity':2,'price':4}]},
          {'guid':'s2','displayName':'10 Wings','quantity':1,'price':10,'preDiscountPrice':10,'tax':1}]},
        {'guid':'c2','displayNumber':'2','amount':20,'totalAmount':21.6,'taxAmount':1.6,'payments':[], 'selections':[]}]}

@pytest.mark.parametrize('changes',[
 {'dataset':'../secrets'}, {'group_by':['customer']}, {'group_by':['order_key']},
 {'filters':[{'field':'email','value':'x'}]}, {'measures':[{'op':'sum','field':'item'}]},
 {'measures':[{'op':'exec','field':'*'}]}, {'measures':[{'op':'sum','field':'*'}]},
 {'sql':'DROP TABLE messages'}, {'limit':1000}, {'start':'2026-11-05','end':'2026-11-04'},
 {'start':'2026-09-01','source':'live'}, {'filters':[{'field':'net_sales','op':'gte','value':'100'}]},
 {'filters':[{'field':'channel','op':'contains','value':True}]},
 {'filters':[{'field':'net_sales','op':'gte','value':float('nan')}]},
 {'filters':[{'field':'channel','op':'in','value':'delivery'}]},
 {'order_by':'__import__(os)'}, {'group_by':['day','day']},
 {'filters':[{'field':'order_key','op':'eq','value':'private-guid'}]},
])
def test_invalid_language_never_reaches_toast(changes):
    with pytest.raises(ValidationError):query(**changes)

def test_catalog_is_finite_and_protected_and_snapshot_dates_cannot_lie():
    catalog=capabilities()
    assert set(catalog['datasets'])==set(FIELDS) and len(FIELDS)==11
    assert catalog['limits']['days']==31
    for path in ('app/toast_query.py','app/toast_query_contracts.py','app/toast_projection.py'):
        assert not allowed_path(path)
    with pytest.raises(ValidationError):ToastQuery.model_validate({'dataset':'menu','start':'2026-11-04'})
    assert ToastQuery.model_validate({'dataset':'menu'}).start is None

def test_grain_prevents_join_inflation_and_receipt_total_excludes_tips():
    o=order()
    orders=list(order_relations([o,o],DAY,NOW,'orders',mapping=MAPPING))
    checks=list(order_relations([o,o],DAY,NOW,'checks',mapping=MAPPING))
    assert len(orders)==1 and len(checks)==2
    assert orders[0]['net_sales']==68 and orders[0]['check_total']==75.6
    assert sum(c['net_sales'] for c in checks)==68
    payments=list(order_relations([o],DAY,NOW,'payments',mapping=MAPPING))
    assert payments[0]['amount']==54 and payments[0]['tip']==10
    result=aggregate(checks,query(measures=[{'op':'avg','field':'net_sales'},{'op':'sum','field':'net_sales'}]))
    assert result['totals']['avg:net_sales']['value']==34
    assert result['totals']['sum:net_sales']['value']==68
    assert 'PRIVATE_' not in json.dumps(result) and '9999' not in json.dumps(result)
    rounded=aggregate([{'net_sales':2.675}],query(measures=[{'op':'sum','field':'net_sales'}]))
    assert rounded['totals']['sum:net_sales']['value']==2.68 # Existing Decimal HALF_UP rule.

def test_quantities_pieces_and_modifiers_are_separate_and_unknowns_are_not_zero():
    items=list(order_relations([order()],DAY,NOW,'items',mapping=MAPPING))
    assert items[0]['item_kind']=='whole_pizza' and items[0]['pizza_size']=='Lrg'
    assert items[1]['known_pieces']==10 and items[0]['known_pieces'] is None
    mods=list(order_relations([order()],DAY,NOW,'modifiers',mapping=MAPPING))
    assert len(mods)==1 and mods[0]['quantity']==2 # Not 2 parents x 2 modifiers.
    q=query('items',filters=[{'field':'item_kind','value':'wings'}],measures=[{'op':'sum','field':'known_pieces'}])
    assert aggregate(items,q)['totals']['sum:known_pieces']['value']==10
    o=order();o['checks'][0]['selections'][1]['displayName']='Wings'
    rows=list(order_relations([o],DAY,NOW,'items',mapping=MAPPING))
    result=aggregate(rows,q)
    assert result['totals']['sum:known_pieces']['value'] is None

def test_filters_unknown_classification_top_n_shares_and_grand_total():
    q=query(measures=[{'op':'sum','field':'net_sales'}],group_by=['channel'],limit=1)
    r=aggregate([{'channel':'dine_in','net_sales':60},{'channel':'delivery','net_sales':40}],q)
    assert r['results_truncated'] and r['totals']['sum:net_sales']['value']==100
    assert r['rows'][0]['measures']['sum:net_sales']['share_percent']==60
    q=query(measures=[{'op':'sum','field':'net_sales'}],filters=[{'field':'channel','value':'delivery'}])
    r=aggregate([{'channel':None,'net_sales':50},{'channel':'delivery','net_sales':40}],q)
    assert r['unknown_filter_rows']==1 and not r['exact']
    assert r['totals']['sum:net_sales']=={'value':None,'observed':40.0,'missing':0,'share_of_all_percent':44.44}
    assert aggregate([],q)['totals']['sum:net_sales']['value']==0
    assert aggregate([],q,False)['totals']['sum:net_sales']['value'] is None

def test_voided_deleted_future_splits_and_dates_are_not_silent_sales():
    o=order();o['voided']=True
    assert not list(order_relations([o],DAY,NOW,'orders',mapping=MAPPING))
    assert len(list(order_relations([o],DAY,NOW,'orders',mapping=MAPPING,state='voided')))==1
    o['deleted']=True
    assert not list(order_relations([o],DAY,NOW,'orders',mapping=MAPPING,state='all'))
    o=order();o['approvalStatus']='FUTURE'
    during=datetime(2026,11,4,20,tzinfo=ET)
    assert not list(order_relations([o],DAY,during,'checks',mapping=MAPPING)) # Still ahead while its day is open.
    assert len(list(order_relations([o],DAY,NOW,'checks',mapping=MAPPING)))==2 # A closed day counts what was ordered.
    o=order();o['checks'][0]['selections'][1]['splitOrigin']={'guid':'unknown'}
    assert list(order_relations([o],DAY,NOW,'items',mapping=MAPPING))[1]['quantity'] is None
    o=order();o['businessDate']='20261103'
    with pytest.raises(ValueError):list(order_relations([o],DAY,NOW,'orders',mapping=MAPPING))

def test_discounts_charges_job_hours_and_menu_have_own_grains():
    assert len(list(order_relations([order()],DAY,NOW,'discounts',mapping=MAPPING)))==1
    assert list(order_relations([order()],DAY,NOW,'service_charges',mapping=MAPPING))[0]['amount']==3
    menus={'menus':[{'name':'Dinner','menuGroups':[{'name':'Pizza','menuItems':[{'name':'Cheese','guid':'i','price':12}]}]}]}
    assert list(menu_relations(menus))[0]['base_price']==12
    e={'guid':'e','employeeReference':{'guid':'private'},'inDate':'2026-11-04T11:00:00-05:00',
       'outDate':'2026-11-04T15:00:00-05:00','regularHours':4,'overtimeHours':0,'hourlyWage':None}
    r=list(time_relations([e,e],DAY,NOW,{},4,None))
    assert len(r)==1 and r[0]['hours']==4 and r[0]['cost'] is None
    assert r[0]['week']=='2026-11-04'

class Toast:
    def __init__(self):self.calls=[]
    async def get(self,path,params=None,ttl=0):
        self.calls.append((path,params))
        if path.endswith('employees'):
            return [{'guid':'a','firstName':'PRIVATE_ALICE','lastName':'PRIVATE_LAST','deleted':False,
                     'email':'PRIVATE_EMAIL','passcode':'SECRET','wageOverrides':[{'wage':20}],'jobReferences':[{'guid':'j'}]},
                    {'guid':'a','deleted':False},{'guid':'d','firstName':'Deleted','deleted':True},
                    {'guid':'u','firstName':'Unknown'}]
        if path.endswith('/jobs'):return [{'guid':'j','title':'Server','tipped':True,'defaultWage':99,'wageFrequency':'HOURLY'}]
        if path.endswith('ordersBulk'):return [order()]
        if path.endswith('/menus'):return {'menus':[]}
        raise ProviderError('SECRET never print')

@pytest.mark.asyncio
async def test_general_bounded_read_provenance_older_dates_and_no_raw_records():
    t=Toast();ex=ToastExplorer(t)
    value=await ex.query(query(measures=[{'op':'sum','field':'net_sales'}]).model_dump(mode='json'),now=NOW)
    assert value['available'] and value['totals']['sum:net_sales']['value']==68
    assert value['coverage']['complete_dates']==['2026-11-04']
    assert len(t.calls)==1 and 'PRIVATE_' not in json.dumps(value) and '9999' not in json.dumps(value)
    assert ex.active==0
    with pytest.raises(ValueError):await ex.query({'dataset':'checks','start':'2026-11-07','end':'2026-11-07'},now=NOW)
    assert len(t.calls)==1

@pytest.mark.asyncio
async def test_missing_date_budget_empty_historical_and_permission_errors_withhold_exactness():
    class Empty:
        async def get(self,*a,**k):return []
    value=await ToastExplorer(Empty()).query(query().model_dump(mode='json'),now=NOW)
    assert value['coverage']['unconfirmed_empty_dates']==['2026-11-04']
    assert value['totals']['count:*']['value'] is None and value['totals']['count:*']['observed']==0
    class Denied:
        async def get(self,*a,**k):raise ProviderError('PRIVATE_PERMISSION_DETAILS')
    r=await ToastExplorer(Denied()).query(query().model_dump(mode='json'),now=NOW)
    assert not r['available'] and r['coverage']['missing_dates']==['2026-11-04']
    assert r['totals']['count:*']['value'] is None and 'PRIVATE_' not in json.dumps(r)
    b=Budget(Empty());b.pages=MAX_PAGES
    with pytest.raises(ProviderError):await b.orders(DAY)
    b.requests=MAX_REQUESTS
    with pytest.raises(ProviderError):await b.get('/orders/v2/ordersBulk')

@pytest.mark.asyncio
async def test_staff_count_names_job_joins_status_and_model_exclusion():
    t=Toast();ex=ToastExplorer(t)
    r=await ex.staff('nondeleted',False)
    assert r['count']==1 and r['nondeleted_records']==1 and r['deleted_records']==1 and r['unknown_status_records']==1
    assert 'PRIVATE_' not in json.dumps(r) and 'SECRET' not in json.dumps(r)
    r=await ex.staff('all',True)
    assert r['count']==3 and 'PRIVATE_ALICE' in staff_text(r['_owner_only'])
    assert 'Server' in staff_text(r['_owner_only'])
    safe=json.dumps({k:v for k,v in scrub(r).items() if not k.endswith(('_at','_ms'))}) # A clock can contain 99.
    assert 'PRIVATE_' not in safe and 'SECRET' not in safe and '99' not in safe
    assert not any('timeEntries' in p for p,_ in t.calls)


def test_http_new_read_language_keeps_auth_csrf_and_validation(db,vault,monkeypatch):
    from app.code_proposals import CodeProposals
    monkeypatch.setattr('app.telegram.CodeProposals',lambda db,**kwargs:CodeProposals(db,root=db.path.parent,**kwargs))
    app=create_app(db.path.parent,vault=vault,background=False)
    with TestClient(app) as c:
        c.headers.update({'origin':'http://127.0.0.1:8790','x-tony-request':'1'})
        assert c.get('/api/operator/toast/capabilities').status_code==401
        assert c.get('/api/operator/toast/history').status_code==401
        r=c.post('/api/login',json={'setup_code':vault.read()['setup_code'],'password':'test-password-long'})
        assert r.status_code==200
        c.headers['x-csrf-token']=r.json()['csrf']
        assert c.get('/api/operator/toast/capabilities').json()['version']=='toast.query.v1'
        assert c.get('/api/operator/toast/history').json()['days']==0
        assert c.post('/api/operator/toast/history/collect',json={'start':'2026-11-01','end':'2026-11-07'},headers={'x-csrf-token':'bad'}).status_code==403
        assert c.post('/api/operator/toast/history/collect',json={'start':'2026-10-01','end':'2026-11-07'}).status_code==422
        assert c.post('/api/operator/toast/history/collect',json={'start':'2026-11-01','end':'2026-11-07'}).status_code==409
        valid=query().model_dump(mode='json')
        assert c.post('/api/operator/toast/query',json=valid,headers={'x-csrf-token':'bad'}).status_code==403
        assert c.post('/api/operator/toast/query',json={**valid,'sql':'SELECT secrets'}).status_code==422
        assert c.post('/api/operator/toast/query',json=valid).status_code==409


def test_contains_item_filters_count_parent_receipts_without_sales_fanout():
    q=query('orders',has=[{'dataset':'items','filters':[{'field':'item','op':'contains','value':'wing'}]}],
            measures=[{'op':'sum','field':'net_sales'}])
    rows=list(order_relations([order()],DAY,NOW,'orders',mapping=MAPPING))
    filtered=apply_contains(rows,[order()],q,DAY,NOW,{}, {})
    assert aggregate(filtered,q)['totals']['sum:net_sales']['value']==68
    q=query('checks',has=[{'dataset':'modifiers','filters':[{'field':'item','op':'contains','value':'cheese'}]}])
    rows=list(order_relations([order()],DAY,NOW,'checks',mapping=MAPPING))
    assert aggregate(apply_contains(rows,[order()],q,DAY,NOW,{},{}),q)['totals']['count:*']['value']==1
    with pytest.raises(ValidationError):query('items',has=[{'dataset':'items','filters':[{'field':'item','value':'x'}]}])

@pytest.mark.asyncio
async def test_payment_event_date_finds_refund_for_an_older_order_without_card_details():
    identity='11111111-1111-4111-8111-111111111111'
    p={'guid':identity,'orderGuid':'older-order','checkGuid':'older-check','paidBusinessDate':20261001,
       'paidDate':'2026-10-01T15:00:00-04:00','amount':54,'tipAmount':10,'paymentStatus':'CAPTURED',
       'type':'CREDIT','last4Digits':'PRIVATE_CARD','refund':{'refundBusinessDate':20261104,
       'refundDate':'2026-11-04T18:00:00-05:00','refundAmount':54,'tipRefundAmount':10}}
    class PaymentToast:
        async def get(self,path,params=None,ttl=0):
            if path.endswith('/payments'):
                assert params=={'refundBusinessDate':'20261104'}
                return [identity]
            if path.endswith('ordersBulk'):return []
            return p
    q=query('payments',time_basis='refund',measures=[{'op':'sum','field':'refund'}])
    value=await ToastExplorer(PaymentToast()).query(q.model_dump(mode='json'),now=NOW)
    assert value['totals']['sum:refund']['value']==54 and value['coverage']['requests']==3
    assert 'PRIVATE_' not in json.dumps(value) and 'older-order' not in json.dumps(value)
    assert payment_relation(p,DAY,'refund')['day']=='2026-11-04'
    with pytest.raises(ValueError):payment_relation(p,DAY,'paid')
    with pytest.raises(ValidationError):query('orders',time_basis='refund')

@pytest.mark.asyncio
async def test_query_audit_is_metadata_only_and_cancellation_releases_slot(db):
    import asyncio
    from app.operator_service import OperatorLedger
    ex=ToastExplorer(Toast());ex.ledger=OperatorLedger(db)
    r=await ex.query(query().model_dump(mode='json'),now=NOW)
    row=db.rows('SELECT * FROM operator_queries_v1')[0]
    assert row['request_id']==r['request_id'] and row['kind']=='toast:checks' and row['status']=='complete'
    assert 'PRIVATE_' not in json.dumps(row) and 'net_sales' not in json.dumps(row)
    entered=asyncio.Event()
    class Slow:
        async def get(self,*a,**k):entered.set();await asyncio.Event().wait()
    ex.toast=Slow()
    task=asyncio.create_task(ex.query(query().model_dump(mode='json'),now=NOW))
    await entered.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    assert ex.active==0
    assert db.rows("SELECT status FROM operator_queries_v1 WHERE error_code='request_cancelled'")[0]['status']=='interrupted'

@pytest.mark.asyncio
async def test_one_missing_day_does_not_prevent_later_date_recovery_and_private_output_is_bounded():
    class Recover:
        async def get(self,path,params=None,ttl=0):
            if params['businessDate']=='20261103':raise ProviderError('Temporary source read failed.')
            return [order()]
    q={'dataset':'checks','start':'2026-11-03','end':'2026-11-04','measures':[{'op':'sum','field':'net_sales'}]}
    r=await ToastExplorer(Recover()).query(q,now=NOW)
    assert r['coverage']['missing_dates']==['2026-11-03'] and r['coverage']['complete_dates']==['2026-11-04']
    assert r['totals']['sum:net_sales']['value'] is None and r['totals']['sum:net_sales']['observed']==68
    class Huge(Toast):
        async def get(self,path,params=None,ttl=0):
            if path.endswith('/employees'):
                return [{'guid':str(i),'deleted':False,'firstName':'Name'+str(i)+'x'*150,'lastName':'y'*150} for i in range(500)]
            return await super().get(path,params,ttl)
    value=await ToastExplorer(Huge()).staff('nondeleted',True)
    assert value['count']==500 and value['_owner_only']['truncated']
    assert len(json.dumps(value['_owner_only']))<=24000 and len(staff_text(value['_owner_only']))<22500
