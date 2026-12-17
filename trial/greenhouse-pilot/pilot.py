"""One-shot public HTTP collection only; no databases, Sheets, credentials, or storage services."""
import collections, datetime as dt, hashlib, html, http.client, json, re, ssl, sys, time
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit, unquote

HERE=Path(__file__).resolve().parent
SPLIT_SHA='f378c66aee87a0ceed3cd0dc5dc1010c4f7aae0c022ad95e59e401bc91166251'
LIMITS={'shared':88,'control':20,'search':4,'verify':16}
TOKEN=re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$')
LINK=re.compile(r'https?://(?:job-boards|boards)\.greenhouse\.io/[A-Za-z0-9][A-Za-z0-9._-]{0,199}/jobs/[0-9]+', re.I)
ALLOWED={'boards-api.greenhouse.io','www.bing.com','lite.duckduckgo.com'}

def now(): return dt.datetime.now(dt.timezone.utc)
def stamp(): return now().isoformat()
def parse_date(value):
    try:
        d=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
        return d if d.tzinfo is not None else None
    except (AttributeError, ValueError, TypeError): return None

def load_split():
    raw=(HERE/'public-boards.json').read_bytes()
    assert hashlib.sha256(raw).hexdigest()==SPLIT_SHA
    p=json.loads(raw)
    assert set(p)=={'shared','control'} and [len(p[k]) for k in ('shared','control')]==[88,20]
    ids=[x.casefold() for rows in p.values() for x in rows]
    assert len(set(ids))==108 and all(TOKEN.fullmatch(k) for k in ids)
    return p

class Meter:
    def __init__(self, conn=http.client.HTTPSConnection, sleep=time.sleep):
        self.log=[]; self.count=collections.Counter(); self.conn=conn; self.sleep=sleep; self.blocked=set()
    def get(self,arm,host,path,tag):
        if host not in ALLOWED or arm not in LIMITS or not path.startswith('/'): raise ValueError('not allowed')
        if (arm in ('shared','control','verify')) != (host=='boards-api.greenhouse.io'): raise ValueError('wrong host')
        if host in self.blocked: return None, None
        if len(self.log)>=128 or self.count[arm]>=LIMITS[arm]: raise RuntimeError('budget exhausted before send')
        # Reserve before DNS/TLS/HTTP, so failures and ambiguous sends are charged; single-hop only.
        self.count[arm]+=1
        row={'n':len(self.log)+1,'arm':arm,'host':host,'tag':tag,'at':stamp(),'status':None,'bytes':0,'redirect_followed':False,'retry':False}
        self.log.append(row)
        c=None
        try:
            c=self.conn(host,timeout=8,context=ssl.create_default_context())
            c.request('GET',path,headers={'User-Agent':'JobSift research pilot/1.0 (+https://github.com/NicoCipher/JobSift)','Accept':'application/json,text/html,application/rss+xml,application/xml','Accept-Encoding':'identity','Connection':'close'})
            res=c.getresponse(); row['status']=res.status
            if res.status==429 or (res.status==403 and res.getheader('Retry-After')): self.blocked.add(host)
            if res.status!=200: return res.status,None
            data=res.read(24_000_001);row['bytes']=len(data)
            if len(data)>24_000_000: row['error']='response_limit'; return res.status,None
            return res.status,data
        except Exception as e:
            row['error']=type(e).__name__;return None,None
        finally:
            row['completed_at']=stamp()
            if c is not None: c.close()
            self.sleep(0.35)

def leads(body):
    # Decode search-engine link wrappers locally; never follow them. No alternate pages.
    s=body.decode('utf-8','replace'); values=[]; seen=set()
    # Preserve document order; DDG HTML wraps and percent-encodes direct target URLs.
    for line in re.split(r'[\s<>"\']+',s):
        for v in LINK.findall(unquote(html.unescape(line))):
            p=urlsplit(v).path.strip('/').split('/'); k=(p[0].casefold(),p[2])
            if k not in seen: seen.add(k); values.append(list(k))
    return values

def run():
    p=load_split(); m=Meter(); start=now(); cutoff=start-dt.timedelta(hours=72)
    evidence={'version':1,'start':start.isoformat(),'cutoff':cutoff.isoformat(),'split_sha256':SPLIT_SHA,'limits':LIMITS,'boards':[],'queries':[],'leads':[]}
    def board(arm,b,ids=None):
        assert TOKEN.fullmatch(b)
        status,raw=m.get(arm,'boards-api.greenhouse.io',f'/v1/boards/{quote(b,safe="")}/jobs?content=true',b)
        o={'arm':arm,'board':b,'http_status':status,'at':stamp(),'listed':[],'fresh_payloads':[],'requested_leads':ids or [],'complete':False}
        evidence['boards'].append(o)
        if raw is None: return
        try:
            j=json.loads(raw); rows=j['jobs']; assert isinstance(rows,list)
            if any(not isinstance(x,dict) or not str(x.get('id','')).isdigit() for x in rows): raise ValueError('malformed listing')
            if len(set(str(x['id']) for x in rows))!=len(rows): raise ValueError('duplicate ids')
        except (ValueError,KeyError,TypeError,AssertionError) as e:
            o['parse_error']=type(e).__name__;return
        o['complete']=True
        for x in rows:
            ident=str(x['id'])
            if ids is not None and ident not in ids: continue
            first=x.get('first_published'); d=parse_date(first)
            o['listed'].append({'id':ident,'title':x.get('title'),'url':x.get('absolute_url'),'first_published':first,'open':True})
            # Save complete public source payloads only for age-eligible jobs; unknown dates must fail closed.
            if d and cutoff<=d<=start: o['fresh_payloads'].append(x)
    # Four predeclared targeted free searches; two engines to reduce single-index bias.
    # All four attempted before board collection; no retry/redirect, no seeded or prior-delivery inputs.
    site='site:job-boards.greenhouse.io'
    qs=[('www.bing.com',f'{site} "United States" remote "software engineer"'),
        ('lite.duckduckgo.com',f'{site} "remote" "United States" (backend OR frontend)'),
        ('www.bing.com',f'{site} "remote" US ("full stack" OR "platform engineer")'),
        ('lite.duckduckgo.com',f'{site} "remote" ("software developer" OR "mobile engineer") (US OR USA)')]
    ordered=[]
    for i,(host,q) in enumerate(qs,1):
        path=('/search?'+urlencode({'format':'rss','q':q})) if host=='www.bing.com' else ('/lite/?'+urlencode({'q':q}))
        status,raw=m.get('search',host,path,f'query-{i}'); found=leads(raw) if raw else []
        evidence['queries'].append({'index':i,'query':q,'host':host,'status':status,'leads':found})
        ordered.append(found)
    # Interleave the raw rank from all four results, independent of control/shared findings.
    seen=set(); ranked=[]
    for rank in range(max(map(len,ordered),default=0)):
        for group in ordered:
            if rank<len(group):
                b,j=group[rank];k=(b,j)
                if k not in seen: seen.add(k);ranked.append(k)
    selected={}
    for b,j in ranked:
        if b in selected or len(selected)<16: selected.setdefault(b,[]).append(j)
    evidence['leads']=[{'board':b,'id':j,'selected':b in selected} for b,j in ranked]
    # Interleave both frozen board arms and verification boards to reduce timing drift.
    shared=list(p['shared']); control=list(p['control']); verify=list(selected)
    while shared or control or verify:
        for _ in range(4):
            if shared: board('shared',shared.pop(0))
        if control: board('control',control.pop(0))
        if verify:
            b=verify.pop(0);board('verify',b,selected[b])
    evidence['end']=stamp(); evidence['ledger']=m.log; evidence['counts']=dict(m.count);evidence['total']=len(m.log);evidence['rate_limited_hosts']=sorted(m.blocked)
    assert len(m.log)==sum(m.count.values())<=128
    assert all(m.count[k]<=v for k,v in LIMITS.items())
    Path('pilot-evidence.json').write_text(json.dumps(evidence,separators=(',',':')),encoding='utf-8')
    print('Source request counts:',json.dumps(dict(m.count)),'total',len(m.log),flush=True)

if __name__=='__main__': run()
