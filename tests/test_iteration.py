import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crawler import expand_variants, percent_observations
from database import Database
from fixtures import product
from moisture import candidate, recover, review_csv
from nutrition import classify_declaration, label_sections, parse_nutrients, validate
from pipeline import normalize, import_products, standard_offers


BASE = 'protein 36%; fat 16%; fiber 3%; ash 7%'
LABEL = BASE + '; moisture 8%'


def food(source, text=BASE):
    p=product(nutrition=text)
    p.update(source_site=source, source_url='https://'+source, name='Demo 2 kg')
    return p


class IterationTests(unittest.TestCase):
    def test_finnish_panels_preserve_evidence_without_merging(self):
        text = ('Ravintoaineet: Proteiini: 28.5%, Rasvasisältö: 12%, '
                'Hehkutusjäännös: 7%, Raakakuitu: 0.5%. '
                'RAVINTOAINEET: Kosteus: 82%, Proteiini: 11,5%, '
                'Rasvasisältö: 2.5%, Hehkutusjäännös: 2.5%, Raakakuitu: 0.05%.')
        first, second = label_sections(text)
        self.assertNotIn('moisture', first)
        self.assertEqual(second['moisture'], ['Kosteus: 82%'])
        self.assertEqual(first['fat'], ['Rasvasisältö: 12%'])
        self.assertEqual(second['ash'], ['Hehkutusjäännös: 2.5%'])
        self.assertEqual(len(percent_observations(text, 'test')), 9)
        record = normalize(food('peten', text))[0][0]
        self.assertTrue(record['needs_review'])
        for key in ('protein', 'fat', 'fiber', 'ash'):
            self.assertIsNone(record['as_fed'][key])
        self.assertEqual(label_sections('protein 9%, protein 10%'),
                         [{'protein': ['protein 9%', 'protein 10%']}])

    def test_thresholds(self):
        for text,expected in [('protein 65%; fat 30%; ash 7%',False),
                              ('protein 65%; fat 30%; ash 7.01%',True)]:
            self.assertEqual(validate(parse_nutrients(text)[0],'dry')[0],expected)
        p=product(nutrition='Kosteus (88 %), raakavalkuainen (4 %), fat 0.1%, tauriini 1843 %')
        r=normalize(p)[0][0]
        self.assertEqual(r['product_type'],'wet')
        self.assertFalse(r['needs_review'])
        self.assertIsNone(r['as_fed']['taurine'])
        self.assertIn('单位异常',r['warnings'][-1])

    def test_grammar_and_type(self):
        p=food('zooplus')
        p.pop('product_type')
        p['product_description_raw']='Complete food. Also try dry food.'
        p['variants'][0]['attributes']={'type_food assortment':'Märkäruoka'}
        self.assertEqual(normalize(p)[0][0]['product_type'],'wet')
        p['variants'].append({'sku':'b','attributes':{'type_food assortment':'Kuivaruoka'}})
        self.assertEqual(normalize(p)[1][0]['reason'],'type_not_found')
        for word in ('täysravinnon','dieettitäysrehu','täysravintoa'):
            p['product_description_raw']=word
            item=normalize(p)[1][0]
            self.assertEqual(item['reason'],'declaration_inflected')
            self.assertIn(word,item['declaration_raw'])
        self.assertEqual(classify_declaration('täydennysravintoa täysravinto')[0],'complementary')

    def test_prices(self):
        p=product(kind='wet',nutrition='moisture 80%')
        v=p['variants'][0]
        v['offers']=[dict(price=5.1,priceSpecification=[dict(validForMemberTier={},price=3),
                         dict(referenceQuantity=1),dict(priceType='StrikethroughPrice')])]
        for name,price in [('6 × 85 g',10),('6 x 0,085 kg',10),('1 x 85g',5.1),
                           ('85g',5.1),('6 x ? g',None),('2 x 6 x 85 g',None),('6x85 g + 2x85 g',None)]:
            v['name']=name
            offer=standard_offers(p)[0]
            self.assertEqual(offer['reference_price'],price)
            if price:
                self.assertTrue(offer['promotion'])
                self.assertEqual(offer['per_kg'],price==10)

    def test_scoped_tables(self):
        p=food('zooplus')
        p['product_id']='12'
        p['nutrition_blocks']=[]
        p['variants']=[dict(sku='12.'+str(i),gtin=str(i),name='food') for i in [1,2]]
        group=dict(shopIdentifier=12,articleVariants=[
            dict(variantId=i,ean=str(i),description='flavour '+str(i),
                 articleConstituents=[dict(ingredientName='kosteus',amount=m,unit='%')])
            for i,m in [(1,8),(2,82)]])
        html='self.__next_f.push('+json.dumps([1,json.dumps(dict(product=group),separators=(',',':'))])+')</script>'
        records=normalize(expand_variants(html,p))[0]
        self.assertEqual([(r['gtin'],r['product_type']) for r in records],[('1','dry'),('2','wet')])
        p['name']='lajitelma'
        p['nutrition_blocks'].pop()
        self.assertEqual(normalize(p)[1][0]['reason'],'mixed_pack')

    def test_moisture_gates(self):
        r=normalize(food('zooplus'))[0][0]
        r.update(gtin='123',label_images=['image'])
        self.assertIsNone(candidate(r,'M2',LABEL,'image','456'))
        self.assertIsNone(candidate(r,'M2',LABEL,'other','123'))
        self.assertTrue(candidate(r,'M2',LABEL,'image','123')['automatic'])
        for text in (LABEL+' moisture 8%',LABEL.replace('36','35'),BASE+' moisture 80 g/kg'):
            self.assertFalse(candidate(r,'M2',text,'image','123')['automatic'])
        self.assertIsNone(candidate(r,'M3',LABEL.replace('36','35'),'other'))
        with patch('moisture.image_text',return_value=LABEL):
            self.assertEqual(next(recover([r],{}))['moisture_source'],'label_image_ocr')
        r=normalize(food('zooplus'))[0][0]
        r['moisture_texts']=[LABEL,LABEL.replace('8%','9%')]
        self.assertEqual(next(recover([r],{}))['moisture_status'],'pending')
        r['moisture_texts']=[LABEL]
        self.assertEqual(next(recover([r],{}))['moisture_source'],'same_page_other_variant')

    def test_review_roundtrip(self):
        for action in ('确认','否决'):
            with tempfile.TemporaryDirectory() as d:
                db=Database(Path(d)/'data.db')
                path=Path(d)/'review.csv'
                target=food('zooplus')
                import_products(db,[target,food('peten',LABEL)])
                self.assertEqual(review_csv(db,path),1)
                with path.open(encoding='utf-8-sig',newline='') as f:
                    row=next(csv.DictReader(f))
                row['action']=action
                with path.open('w',newline='') as f:
                    writer=csv.DictWriter(f,fieldnames=row)
                    writer.writeheader()
                    writer.writerow(row)
                review_csv(db,path,'tester')
                import_products(db,[target])
                self.assertEqual(review_csv(db,path),0)
                r=next(r for r in db.products() if r['source']=='zooplus')
                if action=='确认':
                    self.assertEqual(r['moisture_confirmed_by'],'tester')
                    self.assertEqual(r['as_fed']['moisture'],8)
                    self.assertIsNotNone(r['analysis']['protein_dm_pct'])
                else:
                    self.assertEqual(r['moisture_status'],'moisture_not_declared')
                    self.assertIsNone(r['analysis']['protein_dm_pct'])

    def test_named_panels_and_addons(self):
        p=food('zooplus')
        p['variants']=[dict(sku='1',size_label='Siipikarja'),
                       dict(sku='2',size_label='oheen märkäruoka: wet food')]
        prose=dict(scope='page_description',raw='Siipikarja ja taimen:\nprotein 10%\nVasikka:\nprotein 11%, fat 3,')
        p['nutrition_blocks']=[prose]+[dict(scope='variant',source='article',variant=k,raw=LABEL) for k in ('1','2')]
        r,=normalize(p)[0]
        self.assertFalse(r['needs_review'])
        self.assertEqual(r['excluded_addon_scopes'],['2'])
        prose['raw']='Siipikarja:\nprotein 10%'
        self.assertTrue(normalize(p)[0][0]['needs_review'])
        p['variants'][0]['size_label']='Kenguru & ankka'
        prose['raw']='Lohi & sorsa ja Kenguru & ankka:\nprotein 10%'
        self.assertTrue(normalize(p)[0][0]['needs_review'])

    def test_inline_flavour_ingredients(self):
        p=food('peten')
        names=['Demo kana 85g.', 'Demo ankka 85g.']
        text=' '.join(n+' Analyyttiset ainesosat: '+LABEL.replace('36',v)+'.'
                      for n,v in zip(names,['35','37']))
        p['nutrition_blocks']=[dict(scope='variant',variant='1',raw=text)]
        self.assertTrue(normalize(p)[0][0]['needs_review'])
        p['ingredient_blocks']=[dict(variant='1',raw='Demo kana 85g. A. Demo ankka 85g. B.')]
        a,b=normalize(p)[0]
        self.assertEqual(a['ingredients_raw'],'Demo kana 85g. A.')
        self.assertEqual(b['as_fed']['protein'],37)
        self.assertFalse(a['offers'] or b['offers'])

    def test_finnish_soup_and_ash(self):
        self.assertEqual(classify_declaration('Onko keitto täysravinto? Ei, tämä on täydentävä ravinto.')[0],
                         'complementary')
        self.assertEqual(parse_nutrients('raakatuha (2,15 %)')[0]['ash'],2.15)

    def test_verified_moisture_only_applies_to_matching_snapshot(self):
        values=dict(protein=11.7,fat=12,fiber=1.7,ash=3.8,moisture=69)
        r=dict(source='zooplus',gtin='4260275025351',product_type='wet',
               nutrition_scope=dict(variant='2473642.2'),fetched_at='2026-10-25T15:04:49+00:00',
               as_fed=values)
        self.assertFalse(validate(values,'wet',record=r)[1])
        self.assertTrue(validate(values,'wet',['conflict'],record=r)[1])
        self.assertTrue(validate(values,'wet',record=dict(r,gtin='other'))[1])
        values['fat']=11
        self.assertTrue(validate(values,'wet',record=r)[1])

    def test_scoped_flavour_prose(self):
        p=food('zooplus')
        p['name']='Demo lajitelma'
        p['nutrition_blocks'][0]['raw']='Chicken:\n'+LABEL+'\nFish:\n'+LABEL.replace('36','40')
        records=normalize(p)[0]
        self.assertEqual([(r['nutrition_scope']['variant'],r['as_fed']['protein']) for r in records],
                         [('Chicken',36),('Fish',40)])
        self.assertFalse(any(r['offers'] for r in records))

    def test_table_and_prose(self):
        p=food('zooplus')
        p['nutrition_blocks']=[dict(scope='rendered_table_variant',variant='400g',raw=BASE),
                               dict(scope='page_description',raw='moisture 8%')]
        record=normalize(p)[0][0]
        self.assertIsNone(record['as_fed']['moisture'])
        self.assertEqual(next(recover([record],{}))['moisture_status'],'pending')
        p['nutrition_blocks'][1]['raw']='fiber 3.1%'
        self.assertTrue(normalize(p)[0][0]['needs_review'])
