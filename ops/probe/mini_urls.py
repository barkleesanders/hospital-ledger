import json,gzip,glob,os,re,sys
# read-only: ccn -> source_url/source_updated from the head of local parsed files
def head(p):
    op=gzip.open if p.endswith('.gz') else open
    with op(p,'rt',errors='replace') as f: return f.read(4096)
out={}
H=os.path.expanduser('~')
for pat in (H+'/hl-publish-tree/data/parsed/*.json*', H+'/hl-fleet/results/*.json*'):
    for p in glob.glob(pat):
        ccn=os.path.basename(p).split('.')[0]
        try: h=head(p)
        except Exception as e: continue
        u=re.search(r'"source_url"\s*:\s*"((?:[^"\\]|\\.)*)"',h); s=re.search(r'"source_updated"\s*:\s*"([^"]*)"',h); f=re.search(r'"fetched_at"\s*:\s*"([^"]*)"',h)
        if not u: continue
        rec={'url':json.loads('"%s"'%u.group(1)),'source_updated':s.group(1) if s else None,'fetched_at':f.group(1) if f else ''}
        if ccn not in out or rec['fetched_at']>out[ccn]['fetched_at']: out[ccn]=rec
json.dump(out,sys.stdout)
