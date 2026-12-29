"""Adapter from the existing crawler output to the Food Guide database."""
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from nutrition import parse_nutrients, classify_declaration, validate
from database import Database


def types_in(text):
    return {kind for kind,pattern in [('dry',r'kuivaruoka|\bdry\b'),('wet',r'm[äa]rk[äa]ruoka|\bwet\b')]
            if re.search(pattern,text,re.I)}


def infer_type(p, moisture=None, variants=None):
    text=' '.join(p.get('breadcrumbs',[])+[p.get('source_url') or '',p['name'],str(p.get('product_type',''))])
    if re.search(r'freeze.dried|pakastekuivattu|raakaravinto|raw food|cat treat|kissanherkku',text,re.I):
        return 'excluded'
    structured=types_in(' '.join(str(v.get('attributes',{}).get('type_food assortment',''))
                                 for v in (variants or p.get('variants',[]))))
    if variants is None and moisture is None and len(p.get('nutrition_blocks',[]))==1:
        moisture=parse_nutrients(p['nutrition_blocks'][0]['raw'])[0]['moisture']
    if len(structured)>1:
        return None
    if moisture is not None:
        if moisture>=60: return 'wet'
        if moisture<=14: return 'dry'
    kinds=structured or types_in(text)
    return next(iter(kinds)) if len(kinds)==1 else None


def standard_offers(p, food_type=None):
    food_type=food_type or infer_type(p)
    result=[]
    for v in p.get('variants',[]):
        if p['source_site']=='zooplus' and v.get('sku') and not str(v['sku']).startswith(str(p['product_id'])+'.'):
            continue
        size=(p['source_site']=='peten' and v.get('size_raw')) or v.get('name') or v.get('size_raw') or ''
        price=None
        promo=False
        kg=None
        multi=re.search(r'\d\s*[x×]|\b[x×]\s*\d|säästöpakkaus|multipack|\d+\s*kpl|\d+[- ]pack|\+\s*\d',size,re.I)
        if multi and food_type=='wet':
            match=re.search(r'(?<![\d.,])([1-9]\d*)\s*[x×]\s*(\d+(?:[.,]\d+)?)\s*(kg|g)\b',size,re.I)
            if match and len(re.findall(r'\d\s*[x×]|\d+[- ]pack|\+\s*\d|\d\s*(?:kg|g)\b',size,re.I))==2:
                count=int(match[1])
                weight=float(match[2].replace(',','.'))
                if count==1 and weight>0:
                    multi=False
                elif weight>0:
                    kg=count*weight/(1000 if match[3].lower()=='g' else 1)
        for o in v.get('offers',[]):
            if (multi and not kg) or o.get('priceCurrency','EUR')!='EUR':
                continue
            if any(k in o for k in ('validForMemberTier','referenceQuantity','eligibleQuantity','subscription')):
                continue
            if re.search('aggregateoffer|strikethrough|subscription',str(o.get('@type'))+str(o.get('priceType')),re.I):
                continue
            try:
                candidate=float(str(o.get('price')).replace(',','.'))
            except (TypeError,ValueError):
                continue
            if 0 < candidate < 1e6:
                price=round(candidate/kg,2) if kg else candidate
                promo='strikethroughprice' in str(o.get('priceSpecification')).lower()
                break
        result.append({'sku':v.get('sku'),'size':size,'reference_price':price,'currency':'EUR',
                       'per_kg':bool(kg),'promotion':promo,'source':p['source_site'],'fetched_at':p.get('fetched_at'),
                       'note':None if price else '未找到可确认的标准单件价格'})
    return result


PANEL_HEADING = re.compile(r'(?m)^([^:\n%]{2,90}):[ \t]*\n')


def named_labels(raw):
    """Split only explicit headings followed by their own complete core label."""
    sections=PANEL_HEADING.split(raw)
    if sections[0].strip():
        return {}
    labels={}
    for title,text in zip(sections[1::2],sections[2::2]):
        values,issues,_=parse_nutrients(text)
        if issues or title in labels or any(values[k] is None for k in ('protein','fat','fiber','ash')):
            return {}
        labels[title]=text.strip()
    return labels


def flavour_prose(raw, variant):
    """Distinguish a single flavour from a longer recipe sharing its prefix."""
    parts=PANEL_HEADING.split(raw)
    if not variant or len(parts)<3 or parts[0].strip():
        return raw
    sections=list(zip(parts[1::2],parts[2::2]))
    # A truncated panel can still identify its flavour, but cannot create a record.
    if not all(parse_nutrients(body)[0]['protein'] is not None for _,body in sections):
        return raw
    key=' '.join(variant.casefold().split())
    def matches(title):
        title=' '.join(title.casefold().split())
        if key == title:
            return True
        # "Lohi & sorsa ja Kenguru & ankka" names two paired recipes.
        pairs=title.split(' ja ')
        if len(pairs)>1 and all('&' in pair for pair in pairs):
            return key in pairs
        return False
    return '\n'.join(body.strip() for title,body in sections if matches(title))


def inline_flavours(block, ingredients):
    """Split repeated, explicitly named Finnish panels only with matching ingredients."""
    raw=block['raw']
    headings=list(re.finditer(r'(?:^|(?<=\. ))([^.:\n]{3,100}\d+\s*g)\.\s+Analyyttiset ainesosat:',raw,re.I))
    if (len(headings)<2 or headings[0].start()!=0 or
            len(headings)!=raw.casefold().count('analyyttiset ainesosat:')):
        return []
    ing='\n'.join(b['raw'] for b in ingredients if b.get('variant')==block.get('variant'))
    titles=[m[1] for m in headings]
    if len(set(titles))!=len(titles) or any(ing.count(t+'.')!=1 for t in titles):
        return []
    starts=[ing.index(t+'.') for t in titles]
    if starts!=sorted(starts):
        return []
    result=[]
    for m,end,start,stop in zip(headings,[h.start() for h in headings[1:]]+[len(raw)],starts,starts[1:]+[len(ing)]):
        text=raw[m.start():end].strip()
        values,issues,_=parse_nutrients(text)
        if issues or any(values[k] is None for k in ('protein','fat','fiber','ash','moisture')):
            return []
        result.append(dict(scope='flavour',variant=m[1],raw=text,ingredients=ing[start:stop].strip()))
    return result


def normalize(p):
    source=p['source_site']
    if source not in ('zooplus','peten','demo'):
        raise ValueError('不支持的数据源')
    pid=str(p['product_id'])
    description=p.get('product_description_raw','')
    ingredients=p.get('ingredient_blocks',[])
    declaration_text=p.get('declaration_raw') or '\n'.join([description]+[b['raw'] for b in ingredients])
    declaration,raw=classify_declaration(declaration_text)
    def exclude(reason):
        return [], [{'id':source+':'+pid,'source':source,'source_product_id':pid,'name':p['name'],
                     'source_url':p.get('source_url'),'reason':reason,'declaration_raw':raw}]
    if declaration!='complete':
        return exclude(declaration)
    mix_pattern=r'lajitelma|sekoituspak|mixpack|maistiaissekoitus|tutustumispakkaus|(?:monta|\d+(?: eri)?) makua|kokeilupakkaus|variety pack'
    mixed=re.search(mix_pattern,p['name'],re.I)
    blocks=p.get('nutrition_blocks',[])
    # Never fan the rendered Zooplus table out across every SKU.
    if any(b['scope']=='rendered_table_variant' for b in blocks):
        scopes=[b for b in blocks if b['scope']=='rendered_table_variant']
    elif any(b['scope']=='variant' for b in blocks):
        scopes=[b for b in blocks if b['scope']=='variant']
    else:
        scopes=[{'scope':'page_description','variant':None,'raw':'\n'.join(b['raw'] for b in blocks)}]
    page_text='\n'.join(b['raw'] for b in blocks if b['scope']=='page_description')
    labels_by_name=named_labels(page_text)
    if len(labels_by_name)>1 and (scopes[0]['scope']=='page_description' or mixed):
        scopes=[dict(scope='flavour',variant=title,raw=text) for title,text in labels_by_name.items()]
    if source=='peten' and len(scopes)==1 and scopes[0]['scope']=='variant':
        scopes=inline_flavours(scopes[0],ingredients) or scopes
    records=[]
    skipped=[]
    addons=[]
    for block in scopes:
        scope=block.get('variant')
        matching_variants=[v for v in p.get('variants',[]) if v.get('sku')==scope or (scope and block['scope']=='rendered_table_variant' and re.search(r'(?<![\d.,])'+re.escape(str(scope))+r'(?![\d.,])',v.get('name') or '',re.I))]
        variant_label=' '.join(v.get('size_label') or v.get('name') or '' for v in matching_variants)
        if re.match(r'^oheen(?: märkäruoka)?:',variant_label,re.I):
            addons.append(scope)
            continue
        if mixed and block['scope']!='flavour' and (block['scope']!='variant' or len(scopes)<2 or not variant_label or
                      re.search(r'^[\d., x×kg]+$',variant_label,re.I)):
            skipped.append(scope)
            continue
        if re.search(mix_pattern,variant_label,re.I):
            skipped.append(scope)
            continue
        nutrient_text=block['raw']
        # Page-level analytical prose is also applicable to a rendered table;
        # disagreement must reach review instead of silently selecting one.
        if block['scope']=='rendered_table_variant' or (block.get('source')=='article' and not mixed):
            prose=flavour_prose(page_text,variant_label)
            table_values=parse_nutrients(nutrient_text)[0]
            if table_values['moisture'] is None and infer_type(p,None,matching_variants)=='dry':
                # Unscoped moisture needs M1 proof. Preserve disagreements on the other fields.
                for e in parse_nutrients(prose)[2]:
                    if e['nutrient']=='moisture':
                        prose=prose.replace(e['raw'],'')
            nutrient_text+='\n'+prose
        values,issues,evidence=parse_nutrients(nutrient_text)
        unresolved=mixed or re.search(r'multipack|multibox|kastikemix|hyytelömix|mixed pack',p['name'],re.I)
        if unresolved and any('冲突' in issue for issue in issues):
            skipped.append(scope)
            continue
        food_type=infer_type(p,values['moisture'],matching_variants if block['scope']=='variant' else None)
        if not food_type or food_type=='excluded':
            return exclude('excluded_type' if food_type else 'type_not_found')
        ing=block.get('ingredients') or '\n'.join(b['raw'] for b in ingredients if b.get('variant') in (None,scope))
        additives='\n'.join(v.get('additives_raw','') for v in p.get('variants',[]) if v.get('sku')==scope)
        attributes=' '.join(str(v.get('attributes',{})) for v in matching_variants)
        labels=' '.join([p['name'],description,attributes])
        stage_labels=' '.join([p['name'],attributes,description[:250]])
        # Product description + variant attributes, not recommendations elsewhere on page.
        stage=None
        for name,pattern in [('all',r'all life stages|kaikenikäis'),('kitten',r'\bkitten\b|kissanpenn|\bpentu'),('senior',r'\bsenior\b|ikäänty'),('adult',r'\badult\b|aikuis|täysikasvui')]:
            if re.search(pattern,stage_labels,re.I):
                stage=name;break
        taurine_text=ing+' '+additives+' '+description
        taurine=bool(re.search(r'\btauriini\b|\btaurine\b',taurine_text,re.I)) if taurine_text.strip() else None
        key=source+':'+pid+':'+hashlib.sha256((str(scope)+block['scope']).encode()).hexdigest()[:12]
        offers=standard_offers(p,food_type)
        if block['scope']=='variant' or (block['scope']=='rendered_table_variant' and scope):
            offers=[o for o in offers if o['sku'] in {v['sku'] for v in matching_variants}]
        if block['scope']=='flavour' or (block['scope']=='rendered_table_variant' and len(matching_variants)!=1):
            offers=[]
        records.append({'id':key,'source':source,'source_product_id':pid,'name':p['name'],'brand':p.get('brand'),'source_url':p.get('source_url'),'fetched_at':p.get('fetched_at'),'is_demo':source=='demo','product_type':food_type,'life_stage':stage,'is_prescription':bool(re.search(r'veterinary|prescription|dietetic',p['name'],re.I) or re.search(r'veterinary diet|prescription diet|dieettitäysravinto|dieettitäysrehu|eläinlääkärin erikoisruoka',labels,re.I)),'is_grain_free':True if re.search(r'grain.free|viljaton',labels,re.I) else None,'declaration_raw':raw,'ingredients_raw':ing,'nutrition_raw':nutrient_text,'nutrition_scope':{'scope':block['scope'],'variant':scope},'as_fed':values,'nutrient_evidence':evidence,'offers':offers,'taurine_declared':taurine,'snapshot_text':p.get('page_text_snapshot'), 'warnings':p.get('warnings',[])})
        r=records[-1]
        r['warnings']=list(r['warnings'])+[e['warning'] for e in evidence if 'warning' in e]
        if len(matching_variants)==1:
            v=matching_variants[0]
            r.update(gtin=v.get('gtin'), label_images=v.get('label_images',[]), size_label=v.get('size_label'))
        r['data_suspect'],r['needs_review'],r['review_reasons']=validate(values,food_type,issues,record=r)
        if food_type=='dry' and values['moisture'] is None:
            texts=[b['raw'] for b in blocks if b['scope']=='page_description']
            sections=re.split(r'analyyttiset ainesosat|analytical constituents|ravintoaineet',description,flags=re.I)
            texts.extend(section[:1200] for section in sections[1:])
            for v in matching_variants:
                texts.append(' '.join(f'{k} {val}' for k,val in v.get('attributes',{}).items()))
            r['moisture_texts']=[t for t in texts if re.search('kosteus|moisture',t,re.I)]
        r.update(moisture_source='label_table' if values['moisture'] is not None else 'not_declared',
                 moisture_evidence={'url':r['source_url'],'raw':[e['raw'] for e in evidence if e['nutrient']=='moisture']},
                 moisture_confirmed_by=None,moisture_confirmed_at=None)
    for record in records:
        if addons:
            record['excluded_addon_scopes']=addons
    if (skipped or addons) and not records:
        return exclude('mixed_pack')
    if skipped:
        for record in records:
            record['excluded_mixed_scopes']=skipped
    return records,[]


def import_products(db, products, failed=0, errors=None, source_label=None):
    errors=errors or []
    grouped={}
    for p in products:
        grouped.setdefault(p['source_site'],[]).append(p)
    # Failed URLs must be supplied per source; unknown failures guard the whole import.
    # 每条失败都标明 site 时按来源归属，单源批次只与该来源自己的历史比较。
    attributed=len(errors)==failed and all(e.get('site') in ('zooplus','peten','demo') for e in errors)
    if failed and not attributed:
        records,excluded=[],[]
        for p in products:
            a,b=normalize(p);records+=a;excluded+=b
        return [db.import_batch(records,excluded,source_label or 'mixed',failed,errors)]
    for e in errors if failed else []:
        grouped.setdefault(e['site'],[])
    summaries=[]
    for source,items in grouped.items():
        records,excluded=[],[]
        for p in items:
            a,b=normalize(p);records+=a;excluded+=b
        site_errors=[e for e in errors if e['site']==source] if failed else errors
        summaries.append(db.import_batch(records,excluded,source_label or source,len(site_errors) if failed else 0,site_errors))
    return summaries


def hydrate_cache(products, cache):
    """Migrate supplied historical HTML without network access or timestamp changes."""
    from bs4 import BeautifulSoup
    from crawler import schema_nodes, has_type, product_text, expand_variants
    for p in products:
        key=hashlib.sha256(p['source_url'].encode()).hexdigest()
        file=Path(cache)/(key+'.html')
        if not file.exists(): continue
        html=file.read_bytes().decode('utf-8')
        if p.get('source_html_sha256') and hashlib.sha256(html.encode()).hexdigest()!=p['source_html_sha256']:
            raise ValueError('缓存快照校验值与原始记录不匹配')
        expand_variants(html,p)
        if p.get('product_description_raw') and p.get('page_text_snapshot'):
            continue
        soup=BeautifulSoup(html,'html.parser')
        nodes=schema_nodes(soup)
        target=urlsplit(p['source_url']).path
        node=next((n for n in nodes if (has_type(n,'Product') or has_type(n,'ProductGroup')) and (n.get('name')==p['name'] or urlsplit(str(n.get('url',''))).path==target)),{})
        p['product_description_raw']=product_text(soup,p['source_site'],node.get('description',''))
        p['page_text_snapshot']=p['product_description_raw']
    return products
