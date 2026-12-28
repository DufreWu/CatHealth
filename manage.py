#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
from database import Database
from pipeline import import_products, hydrate_cache

ROOT=Path(__file__).resolve().parent

def main():
    parser=argparse.ArgumentParser(description='Food Guide 本地数据管理（无需 API 密钥）')
    parser.add_argument('--db',type=Path,default=ROOT/'data/pawbase.db')
    sub=parser.add_subparsers(dest='command',required=True)
    imp=sub.add_parser('import');imp.add_argument('file',type=Path);imp.add_argument('--cache',type=Path);imp.add_argument('--errors',type=Path)
    pilot=sub.add_parser('moisture')
    pilot.add_argument('--limit',type=int,default=30)
    pilot.add_argument('--ocr',action='store_true')
    pilot.add_argument('--cache',type=Path,default=ROOT/'.cache')
    for command in ('moisture-export','moisture-import'):
        review=sub.add_parser(command)
        review.add_argument('file',type=Path)
        if command=='moisture-import':
            review.add_argument('--reviewer',required=True)
    sub.add_parser('review')
    exp=sub.add_parser('export');exp.add_argument('file',type=Path)
    args=parser.parse_args();db=Database(args.db)
    if args.command=='moisture':
        from moisture import refresh
        from crawler import Client
        with db.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            print(refresh(c,args.cache,args.limit,Client(args.cache,max_requests=500) if args.ocr else None))
    if args.command.startswith('moisture-'):
        from moisture import review_csv
        print(review_csv(db,args.file,getattr(args,'reviewer',None)))
    if args.command=='import':
        products=json.loads(args.file.read_text(encoding='utf-8'))
        if args.cache:products=hydrate_cache(products,args.cache)
        errors=json.loads(args.errors.read_text(encoding='utf-8')) if args.errors else []
        summaries=import_products(db,products,len(errors),errors)
        print(json.dumps(summaries,ensure_ascii=False,indent=2))
        return 2 if any(s['status']=='quarantined' for s in summaries) else 0
    if args.command=='review':print(json.dumps(db.review(),ensure_ascii=False,indent=2))
    if args.command=='export':args.file.write_text(json.dumps(db.products(),ensure_ascii=False,indent=2),encoding='utf-8')
    return 0

if __name__=='__main__':raise SystemExit(main())
