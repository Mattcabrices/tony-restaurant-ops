"""Versioned operator-question fixtures and explicit answer/plan grading.

No production reads, model calls or credentials. Execution checks use supplied
plans. They do NOT establish natural-language planner accuracy: grade_plan is a
separate gate for plans obtained from an explicitly authorized model evaluation.
"""
from datetime import date,datetime,timezone
import json

from .toast_projection import order_relations
from .toast_query_contracts import ToastQuery

VERSION='toast.operator-eval.v1'
DAY=date(2026,11,4)
NOW=datetime(2026,11,8,17,tzinfo=timezone.utc)


def fixture():
    def check(key,amount,total,items,refund=0):
        return {'guid':key,'amount':amount,'totalAmount':total,'taxAmount':round(total-amount,2),
            'payments':[{'guid':'p'+key,'type':'CREDIT','paymentStatus':'CAPTURED','amount':total,
                'tipAmount':5,'refund':{'refundAmount':refund,'tipRefundAmount':0}}],
            'selections':[{'guid':key+str(i),'displayName':name,'quantity':qty,'price':price,
                'modifiers':[{'displayName':'Extra cheese','quantity':2,'price':4}] if name=='Large Cheese' else []}
                for i,(name,qty,price) in enumerate(items)]}
    return [
        {'guid':'o1','displayNumber':'901','businessDate':20261104,'openedDate':'2026-11-04T17:00:00-05:00',
         'source':'In Store','diningOption':{'guid':'dine'},'server':{'guid':'synthetic-a'},
         'checks':[check('c1',50,54,[('Large Cheese',2,40),('10 Wings',1,10)],2),check('c2',20,21.6,[])]},
        {'guid':'o2','displayNumber':'902','businessDate':20261104,'openedDate':'2026-11-04T12:00:00-05:00',
         'source':'DoorDash','diningOption':{'guid':'delivery'},'server':{'guid':'synthetic-b'},
         'checks':[check('c3',30,32.4,[('6 Wings',2,30)])]},
        {'guid':'o3','displayNumber':'903','businessDate':20261104,'openedDate':'2026-11-04T17:30:00-05:00',
         'source':'Online','diningOption':{'guid':'pickup'},'server':{'guid':'synthetic-a'},
         'checks':[check('c4',100,108,[('Medium Pepperoni',2,70),('10 Wings',3,30)])]},
    ]


OPTIONS={'dine':{'behavior':'DINE_IN','name':'Dine In'},'delivery':{'behavior':'DELIVERY','name':'Delivery'},
         'pickup':{'behavior':'TAKE_OUT','name':'Online Takeout'}}


def cases():
    out=[]
    def add(name,question,dataset,measure,expected,**extra):
        q={'dataset':dataset,'start':DAY.isoformat(),'end':DAY.isoformat(),
            'measures':[{'op':measure.split(':')[0],'field':measure.split(':')[1]}],**extra}
        out.append({'id':name,'question':question,'query':q,'expected':{measure:expected}})
    add('net','What were our net sales Wednesday?','orders','sum:net_sales',198)
    add('checks-net','Give me the net for all checks, after refunds.','checks','sum:net_sales',198)
    add('orders','How many orders did we have?','orders','count:*',3)
    add('checks','How many separate checks were there?','checks','count:*',4)
    add('average-check','What was the average check?','checks','avg:net_sales',49.5)
    add('average-order','What was the average order?','orders','avg:net_sales',66)
    add('tax','How much tax was on checks?','checks','sum:tax',16)
    add('check-totals','Total checks with tax, without voluntary tips?','checks','sum:check_total',216)
    add('refund','What amount was refunded?','checks','sum:refunds',2)
    add('tips','How much in captured tips?','payments','sum:tip',20,filters=[{'field':'status','value':'CAPTURED'}])
    add('tenders','How much was captured before refunds and tips?','payments','sum:amount',216,filters=[{'field':'status','value':'CAPTURED'}])
    add('dine','How much did dine-in bring in?','checks','sum:net_sales',68,filters=[{'field':'channel','value':'dine_in'}])
    add('delivery','Show delivery sales.','checks','sum:net_sales',30,filters=[{'field':'channel','value':'delivery'}])
    add('online','Online takeout, please.','checks','sum:net_sales',100,filters=[{'field':'channel','value':'online_takeout'}])
    add('evening','What did we sell from 4 to 9 PM?','orders','sum:net_sales',168,filters=[{'field':'hour','op':'gte','value':16},{'field':'hour','op':'lte','value':20}])
    add('lunch','How much before 1 PM?','orders','sum:net_sales',30,filters=[{'field':'hour','op':'lte','value':12}])
    add('wings-orders','How many wing orders?','items','sum:quantity',6,filters=[{'field':'item_kind','value':'wings'}])
    add('wing-pieces','How many individual wings?','items','sum:known_pieces',52,filters=[{'field':'item_kind','value':'wings'}])
    add('ten-wings','How many ten-wing orders?','items','sum:quantity',4,filters=[{'field':'item','value':'10 Wings'}])
    add('six-wings','How many six-wing orders?','items','sum:quantity',2,filters=[{'field':'item','value':'6 Wings'}])
    add('modifier','How many extra cheese selections?','modifiers','sum:quantity',2,filters=[{'field':'item','value':'Extra cheese'}])
    add('modifier-money','Recorded extra-cheese charges?','modifiers','sum:price',4)
    add('parent-money','Sales on orders containing extra cheese?','orders','sum:net_sales',68,has=[{'dataset':'modifiers','filters':[{'field':'item','value':'Extra cheese'}]}])
    add('parent-checks','How many checks had extra cheese?','checks','count:*',1,has=[{'dataset':'modifiers','filters':[{'field':'item','value':'Extra cheese'}]}])
    add('without-cheese','Sales without extra cheese?','orders','sum:net_sales',130,has=[{'dataset':'modifiers','mode':'not_exists','filters':[{'field':'item','value':'Extra cheese'}]}])
    add('contains-wings','How many orders contained wings?','orders','count:*',3,has=[{'dataset':'items','filters':[{'field':'item_kind','value':'wings'}]}])
    add('check-901','Combined net sales for order 901?','checks','sum:net_sales',68,filters=[{'field':'order_number','value':'901'}])
    add('amount','Orders with totals between $70 and $100?','orders','count:*',1,filters=[{'field':'check_total','op':'gte','value':70},{'field':'check_total','op':'lte','value':100}])
    add('high','Largest check net?','checks','max:net_sales',100)
    add('low','Smallest check net?','checks','min:net_sales',20)
    add('distinct','Distinct orders among wing item rows?','items','count_distinct:order_key',3,filters=[{'field':'item_kind','value':'wings'}])
    add('channel-groups','Break sales down by channel.','orders','sum:net_sales',198,group_by=['channel'])
    add('server-groups','Sales by server?','orders','sum:net_sales',198,group_by=['server'])
    add('weekday','Show Wednesday sales.','orders','sum:net_sales',198,filters=[{'field':'weekday','value':'Wednesday'}])
    return out


def execute(case):
    from .toast_query import aggregate,apply_contains
    query=ToastQuery.model_validate(case['query']);orders=fixture()
    rows=list(order_relations(orders,DAY,NOW,query.dataset,OPTIONS,mapping={'items':{},'groups':{}}))
    if query.has:apply_contains(rows,orders,query,DAY,NOW,OPTIONS,{})
    return aggregate(rows,query)


def grade_answer(case,result):
    return result.get('exact') is True and all(
        result.get('totals',{}).get(key,{}).get('value')==expected for key,expected in case['expected'].items())


def grade_plan(case,value):
    """Compare planner output with the full expected contract, including dates/grain.

    No execution of a model-provided plan. Extra filters/changed dates fail closed.
    Alternate equivalent plans require human review before changing golden cases.
    """
    try:return ToastQuery.model_validate(value).model_dump()==ToastQuery.model_validate(case['query']).model_dump()
    except (ValueError,TypeError):return False


def dry_run():
    results=[{'id':c['id'],'passed':grade_answer(c,execute(c))} for c in cases()]
    return {'version':VERSION,'synthetic':True,'model_calls':0,'http_requests':0,
        'planner_tested':False,'passed':all(r['passed'] for r in results),'cases':results}


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run',action='store_true',required=True)
    parser.parse_args()
    report=dry_run();print(json.dumps(report,indent=2));raise SystemExit(0 if report['passed'] else 1)
