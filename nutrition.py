"""Deterministic label analysis. No LLM, estimated moisture, scores or diagnoses."""
import copy
import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CORE = ('protein', 'fat', 'fiber', 'ash', 'moisture')
LABELS = {
 'protein':r'raakaproteiini|raakavalkuainen|valkuainen|proteiini|crude protein|protein',
 'fat':r'raakarasva|rasvapitoisuus|rasvasisältö|crude fat|fat',
 'fiber':r'raakakuitu|crude fib(?:er|re)|fib(?:er|re)',
 'ash':r'raakatuhka|raakatuha|tuhka|hehkutusjäännös|crude ash|ash',
 'moisture':r'kosteus|moisture', 'calcium':r'kalsium|calcium',
 'phosphorus':r'fosfori|phosphorus', 'magnesium':r'magnesium', 'sodium':r'natrium|sodium',
 'taurine':r'tauriini|taurine'}
PER_1000KCAL = ('protein', 'phosphorus', 'calcium', 'sodium')


def config():
    return json.loads((ROOT/'config/benchmarks.json').read_text(encoding='utf-8'))


REFERENCE_BASES = ('per_100g_dm', 'per_1000kcal', 'per_mj')


def convert_reference(value, from_basis, to_basis, cfg=None):
    """Convert a FEDIAF table reference value between bases (Table III-2).

    Only for reference values; product values use the product's own ME."""
    for basis in (from_basis, to_basis):
        if basis not in REFERENCE_BASES:
            raise ValueError(f'unknown basis {basis!r}; expected one of {REFERENCE_BASES}')
    if value is None:
        return None
    if from_basis == to_basis:
        return value
    factors = (cfg or config())['unit_conversion']['factors']
    return value*factors[f'{from_basis}->{to_basis}']


def legal_max(nutrient, basis, moisture_pct=None, cfg=None):
    """EU legal maximum in an explicitly requested basis.

    basis: 'per_100g_dm', 'per_kg_dm' or 'per_kg_as_fed'. As-fed conversion needs
    the product's declared moisture; missing moisture returns None (never estimated)."""
    limit = (cfg or config())['legal_limits'][nutrient]
    if limit['basis'] != 'per_100g_dm':
        raise ValueError(f'unsupported stored basis {limit["basis"]!r}')
    per_100g_dm = limit['max']
    if basis == 'per_100g_dm':
        return per_100g_dm
    if basis == 'per_kg_dm':
        return per_100g_dm*10
    if basis == 'per_kg_as_fed':
        if moisture_pct is None:
            return None
        if not 0 <= moisture_pct < 100:
            raise ValueError('moisture_pct must be in [0, 100)')
        return per_100g_dm*10*(100-moisture_pct)/100
    raise ValueError(f'unknown basis {basis!r}; expected per_100g_dm, per_kg_dm or per_kg_as_fed')


def parse_nutrients(text):
    values, issues, evidence = {}, [], []
    for key, label in LABELS.items():
        matches = list(re.finditer(rf'(?<!\w)(?:{label})(?!\w)\s*[:：]?\s*\(?\s*(?P<q>≥|≤|>=|<=|>|<|min\.?|max\.?|vähintään|enintään)?\s*(?P<n>-?\d+(?:[.,]\d+)?)\s*(?P<u>mg\s*/\s*kg|g\s*/\s*100\s*g|g\s*/\s*kg|%)(?!\w)', text, re.I))
        nums = []
        for m in matches:
            n = float(m['n'].replace(',', '.'))
            unit = re.sub(r'\s+', '', m['u'].lower())
            n *= {'%':1, 'g/100g':1, 'g/kg':.1, 'mg/kg':.0001}[unit]
            evidence.append({'nutrient':key,'raw':m[0],'pct':n,'qualifier':m['q']})
            if key == 'taurine' and n > config()['validation']['taurine_max']:
                evidence[-1]['warning'] = '牛磺酸单位异常，已忽略'
                continue
            if m['q']:
                issues.append(f'{key}: 标签为上下限，未作为精确值分析')
            else:
                nums.append(n)
        distinct = {round(x, 8) for x in nums}
        if len(distinct) > 1:
            issues.append(f'{key}: 同一适用范围存在冲突值')
        values[key] = nums[0] if len(distinct) == 1 and not any(m['q'] for m in matches) else None
    return values, issues, evidence


def label_sections(text):
    """Keep repeated Finnish panels in source order for display only."""
    parts = re.split(r'(?<!\w)ravintoaineet\s*:', text, flags=re.I)
    parts = parts[1:] if len(parts) >= 3 and not parts[0].strip() else [text]
    sections = []
    for part in parts:
        _, _, evidence = parse_nutrients(part)
        fields = {}
        for item in evidence:
            raw = fields.setdefault(item['nutrient'], [])
            if item['raw'] not in raw:
                raw.append(item['raw'])
        sections.append(fields)
    return sections


def classify_declaration(text):
    cfg = json.loads((ROOT/'config/declarations.json').read_text(encoding='utf-8'))
    for kind in ('complementary_stems', 'complementary', 'complete', 'inflected'):
        for word in cfg[kind]:
            if kind in ('complementary_stems','inflected'):
                m = re.search(r'\w*'+re.escape(word)+r'\w*', text, re.I)
                if m:
                    reason = 'complementary' if kind == 'complementary_stems' else 'declaration_inflected'
                    return reason, text[max(0,m.start()-70):m.end()+100].strip()
                continue
            m = re.search(r'(?<!\w)'+re.escape(word)+r'(?!\w)', text, re.I)
            if m:
                return kind, text[max(0,m.start()-70):m.end()+100].strip()
    return 'declaration_not_found', None


def verified_moisture(record):
    # A second label confirms this snapshot only. Never supply or replace values.
    if record.get('product_type')!='wet' or not record.get('gtin'):
        return None
    entries=json.loads((ROOT/'config/verified_moisture.json').read_text(encoding='utf-8'))
    entry=entries.get(str(record['gtin']))
    if (entry and entry['source']==record['source'] and entry['fetched_at']==record['fetched_at']
            and entry['variant']==record['nutrition_scope']['variant']
            and entry['core']=={k:record['as_fed'].get(k) for k in CORE}):
        return entry
    return None


def validate(values, food_type, issues=(), *, record=None):
    rules = config()['validation']
    reasons = list(issues)
    suspect = any(v is not None and (not math.isfinite(v) or v < 0 or v > 100) for v in values.values())
    known = [values.get(k) for k in CORE if values.get(k) is not None]
    if sum(known) > rules["sum_max"] + 1e-8:
        suspect = True
        reasons.append(f"已知五项分析成分加和超过 {rules['sum_max']}%")
    if suspect:
        reasons.append('标签数值异常，禁止进入分析')
    limits = {'protein':rules['protein'], 'fat':rules['fat'], 'moisture':rules[food_type]}
    for k, (lo, hi) in limits.items():
        if values.get(k) is not None and not lo <= values[k] <= hi:
            if k=='moisture' and record and verified_moisture(record):
                continue
            reasons.append(f'{k}: 超出入库复核范围 {lo}–{hi}%')
    return suspect, bool(reasons), reasons


def metabolisable_energy(v):
    """NRC 2006 cat equation as given in FEDIAF 2025; kcal per 100 g as fed."""
    if any(v.get(k) is None for k in CORE) or v['moisture'] >= 100:
        return None
    protein, fat, fiber, ash, moisture = (v[k] for k in CORE)
    nfe = 100 - protein - fat - fiber - ash - moisture
    gross = 5.7*protein + 9.4*fat + 4.1*(nfe+fiber)
    digestibility = 87.9 - 0.88*fiber/(100-moisture)*100
    me = gross*digestibility/100 - 0.77*protein
    return me if me > 0 else None


def analyze(record, cfg=None):
    cfg = cfg or config()
    v = record['as_fed']
    out = {k:None for k in ('protein_dm_pct','fat_dm_pct','fiber_dm_pct','ash_dm_pct','phosphorus_dm_pct','calcium_dm_pct','magnesium_dm_pct','carbs_est_dm_pct','ca_p_ratio','me_kcal_per_100g')}
    out.update({k+'_g_per_1000kcal':None for k in PER_1000KCAL})
    if record['data_suspect'] or record['needs_review']:
        return out
    moisture = v.get('moisture')
    if moisture is not None and 0 <= moisture < 100:
        for nutrient in ('protein','fat','fiber','ash','phosphorus','calcium','magnesium'):
            if v.get(nutrient) is not None:
                out[nutrient+'_dm_pct'] = round(v[nutrient]/(100-moisture)*100, 6)
        # Carbohydrate stays internal (ME input only) and is not displayed.
        if record['product_type']=='dry' and all(v.get(k) is not None for k in CORE):
            out['carbs_est_dm_pct'] = round((100-sum(v[k] for k in CORE))/(100-moisture)*100, 6)
    me = metabolisable_energy(v)
    if me is not None:
        out['me_kcal_per_100g'] = round(me, 6)
        for nutrient in PER_1000KCAL:
            if v.get(nutrient) is not None:
                out[nutrient+'_g_per_1000kcal'] = round(v[nutrient]/me*1000, 6)
    if v.get('calcium') is not None and v.get('phosphorus') is not None and v['phosphorus'] > 0:
        out['ca_p_ratio'] = round(v['calcium']/v['phosphorus'], 6)
    return out


def dimension_config(cfg, stage):
    dims = copy.deepcopy(cfg['dimensions'])
    if stage == 'kitten':
        minimum = cfg['life_stage_groups']['kitten']['protein_minimum']
        dims['protein_dm_pct']['bands'][0]['max'] = minimum
        dims['protein_dm_pct']['fediaf_lines'] = [{'value':minimum,'label':f'幼猫最低 {minimum}%','basis':'产品需求引用 FEDIAF 2025 growth；待原文核对'}]
    return dims


def band_for(value, dim):
    if value is None:
        return None
    if 'normal_range' in dim:
        r = dim['normal_range']
        within = value >= r['min'] and (r.get('max') is None or value <= r['max'])
        return {'label':'within' if within else 'outside', 'name':'常见区间内' if within else '常见区间外'}
    for band in dim.get('bands', []):
        if 'max' not in band or value < band['max'] or (band.get('inclusive') and value == band['max']):
            return band
    return None


def verdicts(record, cfg):
    """Four-level label on unrounded values; warnings never change it."""
    levels = cfg['verdict_levels']
    stage = 'kitten' if record['life_stage'] == 'kitten' else 'adult'
    result = {}
    for field, rule in cfg['verdicts'].items():
        ref = rule['stages'].get(stage)
        value = record['analysis'].get(field)
        if ref is None or value is None:
            level = 'not_assessed'
        elif ref.get('legal_max') is not None and value > ref['legal_max']:
            level = 'above_legal_max'
        elif ref.get('nutritional_max') is not None and value > ref['nutritional_max']:
            level = 'above_nutritional_max'
        elif ref.get('min') is None:
            level = 'not_assessed'
        elif value < ref['min']:
            level = 'below_recommended'
        else:
            level = 'meets_minimum'
        result[field] = {'level':level, **levels[level], 'reference':ref}
    return result


def context_notes(record, cfg):
    notes = []
    for rule in cfg['context_rules']:
        value = record.get(rule['field']) if rule['field']=='taurine_declared' else record['analysis'].get(rule['field'])
        if value is None:
            continue
        op = rule['op']
        hit = ((op=='eq' and value==rule['value'])
               or (op=='lt' and value<rule['value'])
               or (op=='gt' and value>rule['value'] and (rule.get('max') is None or value<=rule['max'])))
        if hit:
            notes.append({'text':rule['text'], 'level':rule.get('level','info')})
    return notes
