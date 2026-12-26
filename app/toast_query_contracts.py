"""A finite relational language for Toast reads; never SQL, code or API paths."""
from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

# field: type. Keys support distinct counts but never grouping/filtering/output.
COMMON={'day':'text','weekday':'text','week':'text','hour':'number','minute':'number','daypart':'text','channel':'text',
        'order_source':'text','order_number':'text','state':'text','order_key':'key',
        'server':'text','table':'text','revenue_center':'text','dining_option':'text'}
TIPS={'tips':'number','gratuity':'number','tip_base':'number'}
CHECK={**COMMON,'check_number':'text','payment_status':'text','check_key':'key'}
FIELDS={
 'orders':{**COMMON,'net_sales':'number','discounts':'number','refunds':'number',
           'tax':'number','check_total':'number','guest_count':'number','checks':'number','duration_minutes':'number',**TIPS},
 'checks':{**CHECK,'net_sales':'number','discounts':'number','refunds':'number','tax':'number',
           'check_total':'number','duration_minutes':'number',**TIPS},
 'items':{**CHECK,'item':'text','menu_group':'text','sales_category':'text','item_kind':'text',
          'pizza_size':'text','quantity':'number','known_pieces':'number','price':'number',
          'pre_discount_price':'number','tax':'number','allocated_tip':'number','selection_key':'key','split_checks':'key'},
 'modifiers':{**CHECK,'item':'text','parent_item':'text','option_group':'text','depth':'number',
              'quantity':'number','price':'number','selection_key':'key'},
 'payments':{**CHECK,'payment_type':'text','card_type':'text','status':'text','refund_status':'text',
             'amount':'number','tip':'number','refund':'number','refund_tip':'number','settled':'text','tip_net':'number','payment_key':'key'},
 'discounts':{**CHECK,'discount':'text','level':'text','item':'text','amount':'number'},
 'service_charges':{**CHECK,'charge':'text','category':'text','gratuity':'text','amount':'number'},
 'time_entries':{'day':'text','weekday':'text','week':'text','hour':'number','job':'text','status':'text',
                 'regular_hours':'number','overtime_hours':'number','hours':'number','cost':'number',
                 'entry_key':'key','employee_key':'key'},
 'menu':{'menu':'text','menu_group':'text','item':'text','base_price':'number','item_key':'key'},
 'jobs':{'job':'text','tipped':'text','wage_frequency':'text','job_key':'key'},
 'inventory':{'item':'text','status':'text','quantity':'number','item_key':'key'},
}

MAX_REQUESTS,MAX_PAGES=170,100 # A 31-day month is about 70 order pages.

class Strict(BaseModel):
    model_config=ConfigDict(extra='forbid',allow_inf_nan=False)

class Measure(Strict):
    op:Literal['count','count_distinct','sum','avg','median','min','max','ratio']='count'
    field:str=Field(default='*',max_length=50)
    per:str|None=Field(default=None,max_length=50)
    @property
    def name(self):return self.op+':'+self.field+('/'+self.per if self.per else '')

class Filter(Strict):
    field:str=Field(max_length=50)
    op:Literal['eq','ne','contains','in','gte','lte','is_null']='eq'
    value:str|float|bool|list[str|float]|None=None

class Contains(Strict):
    dataset:Literal['items','modifiers']
    filters:list[Filter]=Field(min_length=1,max_length=6)
    mode:Literal['exists','not_exists']='exists'

class ToastQuery(Strict):
    dataset:Literal['orders','checks','items','modifiers','payments','discounts','service_charges',
                    'time_entries','menu','jobs','inventory']
    start:date|None=None
    end:date|None=None
    source:Literal['auto','live','history']='auto'
    group_by:list[str]=Field(default_factory=list,max_length=3)
    measures:list[Measure]=Field(default_factory=lambda:[Measure()],min_length=1,max_length=8)
    filters:list[Filter]=Field(default_factory=list,max_length=12)
    has:list[Contains]=Field(default_factory=list,max_length=3)
    state:Literal['active','voided','all']='active'
    time_basis:Literal['order','paid','refund','void']='order'
    order_by:str=Field(default='',max_length=65)
    descending:bool=True
    limit:int=Field(default=30,ge=1,le=100,strict=True)

    @model_validator(mode='after')
    def validate_query(self):
        snapshot=self.dataset in {'menu','jobs','inventory'}
        if self.source=='history' and (snapshot or self.dataset=='time_entries' or self.time_basis!='order'):
            raise ValueError('History contains order-date order/check/item/modifier/payment/discount/charge projections only.')
        if self.time_basis!='order' and self.dataset!='payments':raise ValueError('Payment-event dates apply only to payments.')
        if snapshot:
            if self.start or self.end:raise ValueError('Catalog/stock/jobs are current snapshots, not historical dates.')
        elif not self.start or not self.end or self.start>self.end or (self.end-self.start).days>(1095 if self.source!='live' else 30):
            raise ValueError('Choose 1–31 live dates, or up to 1096 dates with source=auto or history.')
        elif self.source=='auto' and (self.dataset=='time_entries' or self.time_basis!='order') and (self.end-self.start).days>30:
            raise ValueError('Time entries and payment-event dates are live reads: use 1–31 dates per query.')
        if self.state!='active' and self.dataset not in {'orders','checks','items','modifiers','discounts'}:
            raise ValueError('This dataset supports active records only.')
        schema=FIELDS[self.dataset]
        if self.has and self.dataset not in {'orders','checks'}:raise ValueError('Contains-item filters apply only to orders/checks.')
        for child in self.has:
            if any(f.field=='server' for f in child.filters):raise ValueError('Filter server on the parent order/check, not inside an item condition.')
            ToastQuery.model_validate({'dataset':child.dataset,'source':self.source,'start':self.start,'end':self.end,'filters':[f.model_dump() for f in child.filters]})
        for f in self.group_by:
            if f not in schema or schema[f]=='key':raise ValueError('Unsupported grouping field.')
        if len(set(self.group_by))!=len(self.group_by):raise ValueError('Duplicate grouping field.')
        names=[]
        for m in self.measures:
            kind=schema.get(m.field)
            if (m.op=='ratio')!=bool(m.per) or m.per and schema.get(m.per)!='number':raise ValueError('ratio needs field and per, both numeric; other measures take no per.')
            if m.field=='*':
                if m.op!='count':raise ValueError('Only count accepts *.')
            elif not kind:raise ValueError('Unsupported measure field.')
            # min/max of day give each group's first and last business date (ISO text sorts by date).
            elif m.op in {'min','max'} and m.field=='day':pass
            elif m.op in {'sum','avg','median','min','max','ratio'} and kind!='number':raise ValueError('Numeric measure requires a numeric field.')
            names.append(m.name)
        if len(set(names))!=len(names):raise ValueError('Duplicate measures.')
        if self.order_by and self.order_by not in self.group_by+names:raise ValueError('Invalid sort field.')
        for f in self.filters:
            kind=schema.get(f.field)
            if not kind or kind=='key':raise ValueError('Unsupported filter field.')
            values=f.value if isinstance(f.value,list) else [f.value]
            if len(values)>30 or any(isinstance(v,str) and len(v)>160 for v in values):raise ValueError('Filter too large.')
            if f.op=='in' and not isinstance(f.value,list):raise ValueError('in requires a list.')
            if f.op!='in' and isinstance(f.value,list):raise ValueError('Only in accepts a list.')
            if f.op=='is_null':
                if type(f.value) is not bool:raise ValueError('is_null requires a boolean.')
            elif f.value is None or any(v is None or type(v) is bool for v in values):raise ValueError('Filter requires a value.')
            elif kind=='number' and any(type(v) not in (int,float) for v in values):raise ValueError('Numeric filter requires numbers.')
            elif kind=='text' and any(not isinstance(v,str) for v in values):raise ValueError('Text filter requires text.')
            if f.op in {'gte','lte'} and kind!='number':raise ValueError('Range comparisons require numbers.')
            if f.op=='contains' and kind!='text':raise ValueError('contains requires text.')
        return self

def capabilities():
    return {'version':'toast.query.v1','datasets':FIELDS,
      'syntax':ToastQuery.model_json_schema(),
      'examples':[
        {'dataset':'checks','start':'YYYY-MM-DD','end':'YYYY-MM-DD','group_by':['channel'],
         'measures':[{'op':'sum','field':'net_sales'},{'op':'avg','field':'net_sales'}]},
        {'dataset':'items','start':'YYYY-MM-DD','end':'YYYY-MM-DD','group_by':['item'],
         'filters':[{'field':'item_kind','op':'eq','value':'whole_pizza'}],
         'measures':[{'op':'sum','field':'quantity'}],'order_by':'sum:quantity'},
        {'dataset':'items','source':'history','start':'YYYY-MM-DD','end':'YYYY-MM-DD','group_by':['item','menu_group'],
         'measures':[{'op':'min','field':'day'},{'op':'max','field':'day'},{'op':'sum','field':'quantity'}],'order_by':'min:day','limit':100},
        {'dataset':'orders','start':'YYYY-MM-DD','end':'YYYY-MM-DD','group_by':['server'],
         'measures':[{'op':'sum','field':'tips'},{'op':'ratio','field':'tips','per':'tip_base'}]},
        {'dataset':'checks','start':'YYYY-MM-DD','end':'YYYY-MM-DD','has':[{'dataset':'items','filters':[{'field':'item','op':'contains','value':'party'}]}],
         'measures':[{'op':'count','field':'*'},{'op':'sum','field':'tips'},{'op':'sum','field':'net_sales'}]},
      ],
      'routes':{'staff':'get_toast_staff: current nondeleted/deleted Toast roster and role labels; names only when requested.',
                'guest':'find_orders: people, tabs, contacts, order numbers and dollar ranges.',
                'item':'get_item_report: one item with sales, share, tips and what sells with it.',
                'groups':'get_sales_by: sales, share, tips and guests by table, server, channel, daypart, hour, weekday or date.',
                'bookings':'get_booked_orders for future scheduled orders, not actual sales.',
                'forecast':'get_operator_forecast, including backtest and uncertainty.',
                'historical_summary':'get_business_lookup for stored Toast/Clover aggregates over up to 93 dates.'},
      'limits':{'days':31,'history_days':1096,'http_requests':MAX_REQUESTS,'order_pages':MAX_PAGES,'seconds':120,'projected_rows':100000,
                'output_groups':100,'output_characters':28000},
      'rules':['Use this catalog before refusing a Toast question. Natural language is interpreted by AI into this validated read language.',
               'source=auto (default) uses saved history for settled days and rereads recent or missing days from Toast; use it for everything. source=live forces a reread (31 dates); source=history never reads orders from Toast. Do not re-check a finished answer with source=live.',
               'Table/revenue_center/dining_option are Toast configuration labels, not guest tab names. "No table" is a real answer: takeout, delivery and bar orders without a table. Filter server by first name or full name; an ambiguous name returns the candidates.',
               'tips = voluntary tips kept (settled payments, less refunded tips), at check or order grain. gratuity = mandatory service gratuity, separate. tip_base = net sales on card/gift-card money; tip percent = ratio tips per tip_base. Cash tips and DoorDash/Uber tips are not recorded in Toast: unknown, never zero.',
               'items.allocated_tip shares each check\'s tip across its items by price, so items add up to the total. For all tips on checks containing an item use checks with has; never add that figure across items.',
               'share_percent is the share of the rows matching the filters; share_of_all_percent is the share of everything on the same dates. For "what percent of sales is X", group_by the field or read share_of_all_percent.',
               'median and ratio measures: {"op":"median","field":"duration_minutes"}; {"op":"ratio","field":"net_sales","per":"guest_count"}. duration_minutes is check-open time: filter 5 to 360 before calling it table turn time. Most guest counts are left at 1.',
               'Whole-pizza totals for a day come from get_operator_sales or get_item_sales (pizzas count on the day made); items here count on the day ordered.',
               'No SQL, Python, arbitrary fields, URLs or write actions. Missing values are unknown, never zero.',
               'Counts refer to the selected dataset; use count_distinct order_key/check_key for guest orders/checks.',
               'Current snapshot inventory is Toast stock, not food purchasing/inventory accounting.',
               'Toast nondeleted employees are configured records, not a verified current HR headcount.',
               'Historical detailed reads are attempted regardless of age; vendor permission/retention gaps remain explicit.',
               'Money uses USD. check_total is Toast totalAmount, including tax and excluding voluntary tips.',
               'Payments default to associated order business dates. Set time_basis=paid/refund/void to read actual payment event dates, including prior/future orders; never substitute order-day totals for money collected/refunded today.',
               'Day/week use Eastern business dates, Wednesday–Tuesday; hour uses order opened time.',
               'Unmapped pizza and unknown piece sizes remain unknown. Generic items exclude package contents and modifiers.',
               'Null/Unclassified groups and incomplete fields prevent an exact filtered total. Read coverage metadata.',
               'New menu items: use source=history over the widest saved range, group_by item (and menu_group), measures min:day (first sale), max:day and sum:quantity, order_by min:day, newest first. Do not judge newness by comparing two short windows: an item added before the comparison window looks old, and a 100-group limit makes rarely sold old items look new. Name missing dates before an item\'s first sale, compare items by sales per covered day since each first sale, and say that Specials or event buttons (spirit nights, fundraisers) are not menu dishes.']}
