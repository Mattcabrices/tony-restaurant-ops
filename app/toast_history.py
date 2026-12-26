"""Protected, replaceable Toast projections. No raw orders or personal records.

Construction and reads never create state. Only complete live day reads can
replace a partition; corrections remove obsolete rows atomically. A history
answer is explicitly an as-of observation, not a promise of current API truth.
"""
from contextlib import contextmanager
from datetime import date
import hashlib
import json
from pathlib import Path
import sqlite3

from .storage import protect_directory, utcnow
from .toast_projection import order_relations
from .toast_query_contracts import FIELDS
from .whole_pizzas import load_mapping

DATASETS=('orders','checks','items','modifiers','payments','discounts','service_charges')
PROJECTION_VERSION='toast.history.v3'
MAX_ROWS=100000 # One saved day.
MAX_READ_ROWS=600000 # Slim rows: only the fields a question needs.


def signature(closeout):
    try:_,mapping=load_mapping()
    except (ValueError,OSError):mapping='unavailable'
    return hashlib.sha256(f'{PROJECTION_VERSION}:{closeout}:{mapping}'.encode()).hexdigest()


class ToastHistory:
    def __init__(self,directory):
        self.directory=Path(directory)
        self.path=self.directory/'history.sqlite3'

    @contextmanager
    def connect(self,write=False):
        if write:
            protect_directory(self.directory)
            c=sqlite3.connect(self.path,timeout=5)
            if c.execute('PRAGMA user_version').fetchone()[0]>1:
                c.close();raise ValueError('History schema is newer than this application; downgrade blocked.')
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('PRAGMA foreign_keys=ON')
            c.executescript('''
                CREATE TABLE IF NOT EXISTS migrations(version INTEGER PRIMARY KEY,applied_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS days(
                  day TEXT PRIMARY KEY,signature TEXT NOT NULL,observed_at TEXT NOT NULL,
                  confirmed INTEGER NOT NULL,digest TEXT NOT NULL,row_count INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS records(
                  day TEXT NOT NULL REFERENCES days(day) ON DELETE CASCADE,dataset TEXT NOT NULL,
                  position INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(day,dataset,position));
                CREATE INDEX IF NOT EXISTS records_dataset_day ON records(dataset,day);
                CREATE TABLE IF NOT EXISTS labels(guid TEXT PRIMARY KEY,payload TEXT NOT NULL,observed_at TEXT NOT NULL);
            ''')
            c.execute('INSERT OR IGNORE INTO migrations VALUES(1,?)',(utcnow(),))
            c.execute('PRAGMA user_version=1')
            c.commit()
        else:
            c=sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
        try:
            c.row_factory=sqlite3.Row
            yield c
            if write:c.commit()
        except BaseException:
            if write:c.rollback()
            raise
        finally:c.close()

    def capture(self,orders,day,now,closeout,options=None,names=None):
        """Caller must have finished every page. Strict projection allowlist at rest."""
        # A caller without labels (the nightly collector) must not erase table/channel names.
        options={**self.labels(),**{k:v for k,v in (options or {}).items() if v}}
        partitions={};count=0
        for dataset in DATASETS:
            rows=[]
            state='all' if dataset not in {'payments','service_charges'} else 'active'
            for row in order_relations(orders,day,now,dataset,options,names,state=state,closeout=closeout):
                row={k:v for k,v in row.items() if k in FIELDS[dataset]}
                count+=1
                if count>MAX_ROWS:raise ValueError('History day exceeds the projection bound; prior partition retained.')
                rows.append(row)
            partitions[dataset]=rows
        payload=json.dumps(partitions,sort_keys=True,allow_nan=False,separators=(',',':'))
        if len(payload.encode())>32_000_000:raise ValueError('History partition exceeds byte limit.')
        digest=hashlib.sha256(payload.encode()).hexdigest()
        with self.connect(write=True) as c:
            c.execute('BEGIN IMMEDIATE')
            previous=c.execute('SELECT digest,confirmed,row_count FROM days WHERE day=?',(day.isoformat(),)).fetchone()
            if previous and previous['confirmed'] and not orders:  # Toast returned nothing: keep the good copy.
                return {'day':day.isoformat(),'rows':previous['row_count'],'changed':False}
            c.execute('DELETE FROM days WHERE day=?',(day.isoformat(),))
            c.execute('INSERT INTO days VALUES(?,?,?,?,?,?)',
                (day.isoformat(),signature(closeout),now.isoformat(),int(bool(orders)),digest,count))
            c.executemany('INSERT OR REPLACE INTO labels VALUES(?,?,?)',
                [(k,json.dumps({x:v.get(x) for x in ('guid','name','behavior')}),now.isoformat()) for k,v in options.items()])
            c.executemany('INSERT INTO records VALUES(?,?,?,?)',
                ((day.isoformat(),dataset,i,json.dumps(row,allow_nan=False,separators=(',',':')))
                 for dataset,rows in partitions.items() for i,row in enumerate(rows)))
        return {'day':day.isoformat(),'rows':count,'changed':not previous or previous['digest']!=digest}

    def labels(self):
        """Remembered configuration names; no request and no error when none are saved yet."""
        if not self.path.exists():return {}
        try:
            with self.connect() as c:
                return {r['guid']:json.loads(r['payload']) for r in c.execute('SELECT guid,payload FROM labels')}
        except sqlite3.OperationalError:return {}

    def read(self,dataset,first,last,closeout,fields=None):
        if dataset not in DATASETS:raise ValueError('This dataset is not stored in order history.')
        if first>last or (last-first).days>1095:raise ValueError('History supports up to 1096 dates.')
        if not self.path.exists():return [],[]
        with self.connect() as c:
            c.execute('BEGIN') # One consistent snapshot for rows and coverage.
            metadata=[dict(r) for r in c.execute('SELECT * FROM days WHERE day BETWEEN ? AND ? AND signature=? ORDER BY day',
                (first.isoformat(),last.isoformat(),signature(closeout)))]
            rows=[];bytes_read=0
            # Reading only the needed fields keeps a year of items inside the size bound.
            fields=sorted(set(fields)&set(FIELDS[dataset])) if fields is not None else None
            if fields is not None and len(fields)<2:fields=sorted({*fields,'state','day'})
            column='r.payload' if fields is None else 'json_extract(r.payload,'+','.join("'$."+f+"'" for f in fields)+')'
            for r in c.execute('SELECT '+column+' AS payload FROM records r JOIN days d ON d.day=r.day WHERE r.dataset=? AND r.day BETWEEN ? AND ? AND d.signature=? ORDER BY r.day,r.position',
                (dataset,first.isoformat(),last.isoformat(),signature(closeout))):
                bytes_read+=len(r['payload'].encode())
                if len(rows)>=MAX_READ_ROWS or bytes_read>64_000_000:raise ValueError('Narrow the historical query; row/byte limit reached.')
                value=json.loads(r['payload'])
                rows.append(value if fields is None else dict(zip(fields,value)))
        return rows,metadata

    def status(self):
        if not self.path.exists():return {'available':False,'schema_version':PROJECTION_VERSION,'days':0,'rows':0}
        with self.connect() as c:
            result=dict(c.execute('SELECT COUNT(*) AS days,COALESCE(SUM(row_count),0) AS rows,MIN(day) AS first_day,MAX(day) AS last_day,MAX(observed_at) AS latest_observation FROM days').fetchone())
        return {'available':True,'schema_version':PROJECTION_VERSION,**result,
            'limitations':['Coverage can have gaps; use query coverage for a date range.',
                'Revised only when a complete day is reread. Empty responses do not prove zero sales.',
                'No customer contacts, tab names, employee names, wages or raw records are stored.']}
