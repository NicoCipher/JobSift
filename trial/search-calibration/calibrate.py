"""One unauthenticated search GET per public endpoint; no employer contact."""
import datetime as dt
import hashlib
import http.client
import json
import ssl
from pathlib import Path
from urllib.parse import urlencode

QUERY='RapidSOS "Senior Software Engineer, AI" Greenhouse'
SOURCES=(('bing','www.bing.com','/search?'+urlencode({'format':'rss','q':QUERY})),('google','www.google.com','/search?'+urlencode({'q':QUERY})),('brave','search.brave.com','/search?'+urlencode({'q':QUERY})))
LIMIT=3
MAX_BYTES=8*1024*1024

def stamp():return dt.datetime.now(dt.timezone.utc).isoformat()

class Calibration:
    def __init__(self,root,connection=http.client.HTTPSConnection):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True);self.conn=connection;self.attempted=set();self.ledger=[]
    def fetch(self,source):
        if source not in SOURCES or source[0] in self.attempted or len(self.ledger)>=LIMIT:raise RuntimeError('request denied before send')
        name,host,path=source
        self.attempted.add(name)
        row={'attempt':len(self.ledger)+1,'source':name,'host':host,'query':QUERY,'started':stamp(),'status':None,'bytes':0,'retry':False,'redirect_followed':False,'complete':False}
        self.ledger.append(row)
        c=None
        try:
            c=self.conn(host,timeout=12,context=ssl.create_default_context())
            c.request('GET',path,headers={'User-Agent':'JobSift search calibration/1.0 (+https://github.com/NicoCipher/JobSift)','Accept':'text/html,application/rss+xml,application/xml','Accept-Encoding':'identity','Connection':'close'})
            response=c.getresponse();row['status']=response.status
            row['content_type']=response.getheader('Content-Type');row['content_encoding']=response.getheader('Content-Encoding');row['redirect_present']=bool(response.getheader('Location'))
            # Save even a blocked/non-200 response; do not follow Location or make another send.
            body=response.read(MAX_BYTES+1);row['complete']=len(body)<=MAX_BYTES
            body=body[:MAX_BYTES];out=self.root/f'{name}.response';out.write_bytes(body)
            row['bytes']=len(body);row['sha256']=hashlib.sha256(body).hexdigest();row['saved_response']=out.name
        except Exception as e:
            row['error']=type(e).__name__
        finally:
            if c is not None:c.close()
            row['finished']=stamp()
            (self.root/'ledger.json').write_text(json.dumps({'query':QUERY,'hard_limit':LIMIT,'attempts':self.ledger},indent=2))
    def run(self):
        for source in SOURCES:self.fetch(source)
        assert len(self.ledger)==len(self.attempted)==LIMIT
        print(json.dumps([{'source':r['source'],'status':r['status'],'bytes':r['bytes'],'complete':r['complete']} for r in self.ledger]))

if __name__=='__main__':Calibration('calibration-evidence').run()
