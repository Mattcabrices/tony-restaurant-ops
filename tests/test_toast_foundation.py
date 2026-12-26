import copy
from datetime import date,timedelta
import json
import sqlite3
import pytest
pytest.importorskip('msal', reason='Operational Windows dependencies required.')

pytestmark = pytest.mark.usefixtures('sample_restaurant')

from app import toast_history
from app.toast_history import ToastHistory
from app.toast_evaluation import cases,execute,grade_answer,grade_plan,fixture,DAY,NOW,OPTIONS,dry_run
from app.toast_query import ToastExplorer,staff_text
from app.toast_query_contracts import ToastQuery
from app.toast_projection import server_alias,order_relations
from app.agent import scrub
from app.providers import ProviderError


@pytest.fixture
def history(tmp_path,monkeypatch):
    # Disposable native sandbox already has its restricted inherited ACL. Never
    # apply production's owner-only DACL here (would remove AppContainer access).
    monkeypatch.setattr(toast_history,'protect_directory',lambda p:p.mkdir(parents=True,exist_ok=True))
    return ToastHistory(tmp_path/'history')


def request(dataset='orders',**extra):
    return {'dataset':dataset,'start':DAY.isoformat(),'end':DAY.isoformat(),**extra}


@pytest.mark.parametrize('case',cases(),ids=lambda c:c['id'])
def test_operator_question_goldens_check_answers_and_plan_contract(case):
    assert grade_answer(case,execute(case))
    assert grade_plan(case,case['query'])
    wrong=copy.deepcopy(case['query']);wrong['start']='2026-11-03'
    assert not grade_plan(case,wrong)
    wrong=execute(case);wrong['totals'][next(iter(case['expected']))]['value']=999999
    assert not grade_answer(case,wrong)


def test_dry_run_is_truthful_about_planner_and_cost():
    result=dry_run()
    assert result['passed'] and len(result['cases'])>=30
    assert not result['planner_tested'] and result['model_calls']==result['http_requests']==0


def test_lazy_store_and_unknown_schema_are_fail_closed(history):
    assert history.status()['days']==0 and not history.directory.exists()
    assert history.read('orders',DAY,DAY,4)==([],[]) and not history.directory.exists()
    history.capture(fixture(),DAY,NOW,4,OPTIONS)
    with history.connect(write=True) as c:c.execute('PRAGMA user_version=2')
    with pytest.raises(ValueError,match='newer'):history.capture([],DAY,NOW,4)
    assert history.status()['days']==1


def test_replace_day_handles_revisions_voids_deletes_and_privacy(history):
    orders=fixture();orders[0]['customer']={'email':'PRIVATE_EMAIL'}
    orders[0]['checks'][0]['tabName']='PRIVATE_TAB'
    orders[0]['checks'][0]['payments'][0]['last4Digits']='PRIVATE_CARD'
    first=history.capture(orders,DAY,NOW,4,OPTIONS)
    assert first['changed'] and history.status()['days']==1
    assert not history.capture(orders,DAY,NOW,4,OPTIONS)['changed']
    rows,_=history.read('orders',DAY,DAY,4)
    assert len(rows)==3 and sum(r['net_sales'] for r in rows)==198
    raw=history.path.read_bytes()
    with history.connect() as c:payload=''.join(r[0] for r in c.execute('SELECT payload FROM records'))
    assert 'PRIVATE_' not in payload and 'synthetic-a' not in payload
    assert 'customer' not in payload and 'tabName' not in payload and 'last4Digits' not in payload
    assert 'PRIVATE_' not in raw.decode(errors='ignore')
    orders[0]['checks'][0]['amount']=60;orders[1]['deleted']=True;orders[2]['voided']=True
    history.capture(orders,DAY,NOW,4,OPTIONS)
    rows,_=history.read('orders',DAY,DAY,4)
    assert len(rows)==2 and {r['state'] for r in rows}=={'active','voided'}
    assert next(r for r in rows if r['state']=='active')['net_sales']==78


def test_failed_replace_preserves_partition_and_signature_invalidation(history,monkeypatch):
    history.capture(fixture(),DAY,NOW,4,OPTIONS)
    before=history.read('orders',DAY,DAY,4)
    assert history.read('orders',DAY,DAY,5)==([],[])
    monkeypatch.setattr(toast_history,'MAX_ROWS',1)
    with pytest.raises(ValueError):history.capture(fixture(),DAY,NOW,4)
    monkeypatch.setattr(toast_history,'MAX_ROWS',100000)
    assert history.read('orders',DAY,DAY,4)==before
    monkeypatch.setattr(toast_history,'signature',lambda cutoff:'new-projection')
    assert history.read('orders',DAY,DAY,4)==([],[])


class NoNetwork:
    async def get(self,*args,**kwargs):raise AssertionError('Offline history must not contact Toast.')


@pytest.mark.asyncio
async def test_offline_history_contains_gaps_and_long_ranges(history):
    history.capture(fixture(),DAY,NOW,4,OPTIONS)
    explorer=ToastExplorer(NoNetwork(),history)
    result=await explorer.query(request(source='history',has=[{'dataset':'modifiers','filters':[{'field':'item','value':'Extra cheese'}]}],
        measures=[{'op':'sum','field':'net_sales'}]),now=NOW)
    assert result['exact'] and result['totals']['sum:net_sales']['value']==68
    assert result['coverage']['requests']==0 and result['fresh_at']==NOW.isoformat()
    result=await explorer.query(request(source='history',end=(DAY+timedelta(days=1)).isoformat()),now=NOW)
    assert result['available'] and not result['exact'] and result['totals']['count:*']['value'] is None
    assert result['coverage']['missing_dates']==['2026-11-05']
    result=await explorer.query(request(source='history',start='2024-01-01'),now=NOW)
    assert not result['exact'] and result['coverage']['missing_dates_count']>200
    assert len(json.dumps(result))<28000 and result['coverage']['date_lists_truncated']
    assert explorer.active==0


@pytest.mark.asyncio
async def test_empty_historical_day_is_never_asserted_zero(history):
    history.capture([],DAY,NOW,4)
    result=await ToastExplorer(NoNetwork(),history).query(request(source='history'),now=NOW)
    assert not result['exact'] and result['totals']['count:*']['value'] is None
    assert result['coverage']['unconfirmed_empty_dates']==[DAY.isoformat()]
    class Down:
        async def get(self,*args,**kwargs):raise ProviderError('down')
    result=await ToastExplorer(Down(),history).query(request(source='history',filters=[{'field':'server','value':'Synthetic Alice'}]),now=NOW)
    assert not result['available'] and result['error_code']=='server_names_unavailable' and not result['rows']


@pytest.mark.asyncio
async def test_history_failure_fails_closed_and_finishes_audit(history,monkeypatch):
    def broken(*args):raise sqlite3.OperationalError('SYNTHETIC_PRIVATE_PATH')
    monkeypatch.setattr(history,'read',broken)
    explorer=ToastExplorer(NoNetwork(),history)
    result=await explorer.query(request(source='history'),now=NOW)
    assert not result['available'] and not result['exact'] and result['fresh_at'] is None
    assert 'PRIVATE_PATH' not in json.dumps(result) and explorer.active==0


@pytest.mark.asyncio
async def test_live_read_populates_history_and_stable_server_labels_stay_private(history):
    class Source:
        async def get(self,path,params=None,ttl=0):
            if path=='/labor/v1/employees':return [{'guid':'synthetic-a','firstName':'Synthetic','lastName':'Alice'}]
            if path=='/menus/v2/menus':return {}
            if path=='/orders/v2/ordersBulk':return fixture()
            raise AssertionError(path)
    explorer=ToastExplorer(Source(),history)
    result=await explorer.query(request(group_by=['server'],measures=[{'op':'sum','field':'net_sales'}]),now=NOW)
    assert result['exact'] and history.status()['days']==1
    assert 'Synthetic Alice' not in json.dumps(scrub(result))
    assert 'Synthetic Alice' in staff_text(result['_owner_only'])
    q=request(filters=[{'field':'server','value':'Synthetic Alice'}],measures=[{'op':'sum','field':'net_sales'}])
    result=await explorer.query(q,now=NOW)
    assert result['totals']['sum:net_sales']['value']==168
    q['filters'][0]['value']='Unknown Staff'
    result=await explorer.query(q,now=NOW)
    assert not result['exact'] and not result['available'] # Never false zero identity result.


def test_drilldown_labels_are_config_not_tab_names():
    orders=fixture();orders[0].update(table={'guid':'table'},revenueCenter={'guid':'center'})
    orders[0]['checks'][0]['tabName']='PRIVATE_TAB'
    options={**OPTIONS,'table':{'name':'Patio 4'},'center':{'name':'Patio'}}
    row=next(order_relations(orders,DAY,NOW,'checks',options,mapping={}))
    assert row['table']=='Patio 4' and row['revenue_center']=='Patio' and row['dining_option']=='Dine In'
    assert row['server']==server_alias({'guid':'synthetic-a'}) and 'PRIVATE_TAB' not in json.dumps(row)


def test_history_contract_does_not_weaken_live_bounds():
    with pytest.raises(ValueError):ToastQuery.model_validate(request(start='2024-01-01',source='live'))
    assert ToastQuery.model_validate(request(start='2024-01-01',source='history',has=[{'dataset':'items','filters':[{'field':'item','value':'wings'}]}]))
    for dataset,extra in [('time_entries',{}),('menu',{}),('payments',{'time_basis':'paid'})]:
        with pytest.raises(ValueError):ToastQuery.model_validate(request(dataset,source='history',**extra))


@pytest.mark.parametrize('period,first,last',[
    ('today','2026-11-08','2026-11-08'),('yesterday','2026-11-07','2026-11-07'),
    ('this_week','2026-11-04','2026-11-08'),('last_week','2026-10-28','2026-11-03'),
    ('last_14_days','2026-10-25','2026-11-07')])
def test_operator_date_contracts_remain_wednesday_tuesday(period,first,last):
    from app.operator_contracts import SalesQuery,period_dates
    assert tuple(d.isoformat() for d in period_dates(SalesQuery(kind='sales',period=period),date(2026,11,8)))==(first,last)


@pytest.mark.asyncio
async def test_payment_event_audit_keeps_request_id_separate_from_payment_guid(db):
    from app.operator_service import OperatorLedger
    identity='11111111-1111-4111-8111-111111111111'
    class Source:
        async def get(self,path,params=None,ttl=0):
            if path.endswith('/payments'):return [identity]
            if path.endswith('ordersBulk'):return []
            return {'guid':identity,'paidBusinessDate':20261104,'paidDate':'2026-11-04T12:00:00-05:00','amount':50}
    explorer=ToastExplorer(Source());explorer.ledger=OperatorLedger(db)
    result=await explorer.query(request('payments',time_basis='paid'),now=NOW)
    audit=db.rows('SELECT request_id,status,finished_at FROM operator_queries_v1')[0]
    assert result['request_id']!=identity and audit['request_id']==result['request_id']
    assert audit['status']=='complete' and audit['finished_at']


@pytest.mark.asyncio
async def test_incomplete_pagination_never_overwrites_good_history(history):
    history.capture(fixture(),DAY,NOW,4,OPTIONS)
    before=history.read('orders',DAY,DAY,4)
    class Source:
        async def get(self,path,params=None,ttl=0):
            if path=='/menus/v2/menus':return {}
            if params['page']==1:return fixture()*34 # Invalid >100 response: withhold whole day.
            raise ProviderError('Temporary page failure')
    result=await ToastExplorer(Source(),history).query(request(source='live'),now=NOW)
    assert not result['available'] and not result['exact']
    assert history.read('orders',DAY,DAY,4)==before


@pytest.mark.asyncio
async def test_history_capture_failure_does_not_break_live_answer(history,monkeypatch):
    def broken(*args):raise sqlite3.OperationalError('synthetic write failure')
    monkeypatch.setattr(history,'capture',broken)
    class Source:
        async def get(self,path,params=None,ttl=0):return {} if path=='/menus/v2/menus' else fixture()
    result=await ToastExplorer(Source(),history).query(request(),now=NOW)
    assert result['available'] and result['exact'] and result['totals']['count:*']['value']==3
    assert any('history update unavailable' in x for x in result['limitations'])


@pytest.mark.asyncio
async def test_collector_reuses_fetched_day_without_new_requests(tmp_path,monkeypatch,history):
    from app.corner.collect import collect_toast
    from app.corner.store import CornerStore
    from datetime import datetime,timezone
    from app.calculations import business_day
    day=business_day(datetime.now(timezone.utc),4)-timedelta(days=2)
    calls=[];captured=[]
    class Source:
        def __init__(self,*args,**kwargs):pass
        def config(self):return {'restaurant_guid':'synthetic'}
        async def get(self,path,*args,**kwargs):
            calls.append(path)
            if path.startswith('/restaurants/'):return {'general':{'closeoutHour':4}}
            return {} if path.startswith('/menus/') else []
        async def orders(self,requested):
            values=fixture()
            for order in values:order['businessDate']=int(requested.strftime('%Y%m%d'))
            return values
    class Sink:
        def labels(self):return {}
        def capture(self,orders,requested,now,closeout,options,names):
            captured.append(requested)
            return history.capture(orders,requested,now,closeout,options,names)
    monkeypatch.setattr('app.corner.collect.Toast',Source)
    result=await collect_toast(CornerStore(tmp_path/'corner'),object(),day.isoformat(),day.isoformat(),history=Sink())
    assert result['rows']>0 and captured==[day] and len(calls)==3
    assert len(history.read('orders',day,day,4)[0])==3


TABLE='22222222-2222-4222-8222-222222222222'
def test_nightly_capture_without_labels_keeps_known_table_and_channel(history):
    """Dec 15-22, 2026: the nightly save blanked every table and channel."""
    orders=fixture();orders[0]['table']={'guid':TABLE}
    known={**OPTIONS,TABLE:{'guid':TABLE,'name':'105'}}
    history.capture(orders,DAY,NOW,4,known)
    later=DAY+timedelta(days=1);again=copy.deepcopy(orders)
    for o in again:o['businessDate']=later.strftime('%Y%m%d')
    history.capture(orders,DAY,NOW,4,None)
    history.capture(again,later,NOW,4,None)
    rows,_=history.read('orders',DAY,later,4)
    assert [r['table'] for r in rows].count('105')==2 and all(r['channel'] for r in rows)


@pytest.mark.asyncio
async def test_known_labels_cost_no_requests_and_failures_are_retried(history):
    from app.toast_labels import resolve_labels
    orders=fixture();orders[0]['table']={'guid':TABLE};calls=[]
    async def down(path,ttl=0):calls.append(path);raise ProviderError('down')
    async def up(path,ttl=0):calls.append(path);return {'guid':TABLE,'name':'105'}
    known={}
    assert await resolve_labels(down,orders,known,{'table'})==1 and known=={}
    assert await resolve_labels(up,orders,known,{'table'})==0 and known[TABLE]['name']=='105'
    calls.clear()
    assert await resolve_labels(up,orders,known,{'table'})==0 and not calls
