"""Evidence-based dry food moisture recovery. No network during ordinary imports."""
import csv
import hashlib
import json
import re
import subprocess
from collections import defaultdict, Counter
from pathlib import Path

from nutrition import CORE, parse_nutrients, validate, analyze, config

FIELDS = CORE[:4]
SOURCES = {'M1':'same_page_other_variant','M2':'label_image_ocr','M3':'cross_channel_confirmed'}


def identity(r):
    name = re.sub(r'(?:\d+\s*[x×]\s*)?\d+(?:[.,]\d+)?\s*(?:kg|g)\b', '', r['name'].casefold())
    return ((r.get('brand') or '').strip().casefold(), re.sub(r'[\W_]', '', name))


def candidate(r, step, raw, url, gtin=None):
    if step=='M2' and (not gtin or gtin!=r.get('gtin') or url not in r.get('label_images',[])):
        return None
    values, issues, evidence = parse_nutrients(raw)
    hits = [e for e in evidence if e['nutrient']=='moisture' and not e['qualifier']]
    if not hits or not any(0 <= e['pct'] < 100 for e in hits):
        return None
    matches = {k: values[k] is not None and r['as_fed'].get(k)==values[k] for k in FIELDS}
    exact = all(matches.values()) and not issues and values['moisture'] is not None
    if step=='M3' and not exact:
        return None
    if step=='M2' and (len(hits)!=1 or '%' not in hits[0]['raw']):
        exact=False
    item = dict(step=step,url=url,raw=raw,gtin=gtin,matches=matches,values=values,
                automatic=step!='M3' and exact,moisture=values['moisture'])
    payload = [r['id'],r.get('gtin'),r['as_fed'],item]
    item['fingerprint']=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
    return item


def image_text(cache, url, client=None):
    path=Path(cache)/(hashlib.sha256(url.encode()).hexdigest()+'.image')
    if client:
        path=client.label_image(url)
    output=path.with_suffix('.ocr')
    if not output.exists() and client:
        process=subprocess.run(['tesseract',str(path),'stdout','-l','fin'],capture_output=True,check=True,timeout=60)
        output.write_bytes(process.stdout)
    return output.read_text() if output.exists() else None


def recover(rows, decisions, cache='.cache', limit=None, client=None):
    by_page, by_name = defaultdict(list), defaultdict(list)
    for r in rows:
        if r['product_type']!='dry' or r['needs_review'] or r['data_suspect']:
            continue
        if r['as_fed']['moisture'] is not None and r.get('moisture_source','label_table')=='label_table':
            by_page[r['source_url']].append(r)
            by_name[identity(r)].append(r)
    seen=set()
    for r in rows:
        if (r['product_type']!='dry' or r['needs_review'] or r['data_suspect']
                or r['as_fed']['moisture'] is not None or r['source']=='demo'):
            continue
        if limit is not None:
            if len(seen)>=limit: break
            if r['source']!='zooplus' or not r.get('label_images') or r['source_product_id'] in seen:
                continue
            seen.add(r['source_product_id'])
        url=r['source_url']
        pending={}
        checked=True
        for step in SOURCES:
            items=[]
            if step=='M1':
                texts=[x['nutrition_raw'] for x in by_page[url] if url and x['source']==r['source']]+r.get('moisture_texts',[])
                items=[candidate(r,step,t,url) for t in sorted(set(texts))]
            elif step=='M2':
                for image in r.get('label_images',[]):
                    raw=image_text(cache,image,client)
                    if raw is None:
                        checked=False
                    else:
                        items.append(candidate(r,step,raw,image,r.get('gtin')))
            elif all(identity(r)):
                items=[candidate(r,step,x['nutrition_raw'],x['source_url']) for x in by_name[identity(r)]
                       if x['source']!=r['source'] and x['source']!='demo']
            items=[i for i in items if i and decisions.get(i['fingerprint'],{}).get('action')!='否决']
            pending.update({i['fingerprint']:i for i in items})
            approved=[i for i in items if decisions.get(i['fingerprint'],{}).get('action')=='确认']
            if approved or (items and (step!='M2' or checked) and all(i['automatic'] for i in items) and len({i['moisture'] for i in items})==1):
                item=approved[0] if approved else items[0]
                decision=decisions.get(item['fingerprint'],{})
                r['as_fed']['moisture']=item['moisture']
                r.update(moisture_source=SOURCES[step],moisture_evidence=item,
                         moisture_confirmed_by=decision.get('reviewer'),moisture_confirmed_at=decision.get('at'))
                r['data_suspect'],r['needs_review'],r['review_reasons']=validate(r['as_fed'],'dry')
                pending.clear()
                break
        r['moisture_candidates']=list(pending.values())
        r['moisture_status']='pending' if pending else ('moisture_not_declared' if r['as_fed']['moisture'] is None else step)
        r['ocr_checked']=checked and bool(r.get('label_images')) and r['moisture_status']!='M1'
        yield r


def refresh(c, cache='.cache', limit=None, client=None):
    from database import encode, now
    rows=[json.loads(row[0]) for row in c.execute("SELECT payload FROM products ORDER BY id")]
    decisions={row[0]:json.loads(row[1]) for row in c.execute('SELECT * FROM moisture_decisions')}
    counts=Counter()
    cfg=config()
    for r in recover(rows,decisions,cache,limit,client):
        counts[r['moisture_status']]+=1
        counts['ocr_checked']+=int(r['ocr_checked'])
        if r['as_fed']['moisture'] is not None:
            r['analysis']=analyze(r,cfg)
            r['analyzed_at']=None if r['needs_review'] else now()
        c.execute('UPDATE products SET payload=? WHERE id=?',(encode(r),r['id']))
    return dict(counts)


def review_csv(db, file, reviewer=None):
    from database import now, encode
    with db.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        queue={}
        for row in c.execute('SELECT payload FROM products'):
            r=json.loads(row[0])
            for i in r.get('moisture_candidates',[]):
                queue[i['fingerprint']]=(r,i)
        if reviewer is None:
            from crawler import write_csv
            write_csv(file,['fingerprint','id','name','target_url','label','step','url','raw','matches','moisture','action'],
                      [dict(fingerprint=k,id=r['id'],name=r['name'],target_url=r['source_url'],label=r['nutrition_raw'],
                            step=i['step'],url=i['url'],raw=i['raw'],matches=encode(i['matches']),moisture=i['moisture'])
                       for k,(r,i) in queue.items()])
            return len(queue)
        if not reviewer.strip():
            raise ValueError('请填写复核人')
        approved=set()
        with file.open(encoding='utf-8-sig',newline='') as f:
            for row in csv.DictReader(f):
                action=row['action'].strip()
                if not action: continue
                key=row['fingerprint']
                if key not in queue or action not in ('确认','否决'):
                    raise ValueError('候选已失效或操作无效')
                r,i=queue[key]
                if action=='确认':
                    if i['moisture'] is None or r['id'] in approved:
                        raise ValueError('水分不唯一，无法确认')
                    approved.add(r['id'])
                c.execute('INSERT INTO moisture_decisions VALUES(?,?)',
                          (key,encode(dict(action=action,reviewer=reviewer,at=now()))))
        return refresh(c)
