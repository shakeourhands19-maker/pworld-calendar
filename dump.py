import json,time
from urllib.parse import quote_plus
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
import minrepo as m
x=json.load(open('site/minrepo_data/2026-12-26.json'))
names=list(dict.fromkeys(r[1] for r in x['all_data']))
want=['北斗の拳','カバネリ','東京喰種','番長番付','バジリスク～甲賀忍法帖～Ⅳ','転生の章2','戦国乙女','オンラインⅡ','ゴージャス','沖ドキ！BLACK','GOLD','モンキーターン','ハナハナ','吉宗','ミリオンゴッド','獣王','マギアレコード']
import unicodedata as u
n=lambda s:u.normalize('NFKC',s)
todo=[]
for w in want:
    h=[k for k in names if n(w) in n(k) and k not in todo]
    if w=='北斗の拳':h=[k for k in h if '転生' not in k]
    print('MATCH',w,h[:1],flush=True);todo+=h[:1]
with sync_playwright() as p:
    b=p.chromium.launch();pg=b.new_page(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36",locale="ja-JP")
    fail=0
    try:pg.goto(m.TAG_URL,wait_until='domcontentloaded',timeout=60000);time.sleep(6)
    except Exception as e:print('ERR tag',e,flush=True)
    for k in todo:
        try:
            pg.goto(x['url'].split('?')[0]+'?kishu='+quote_plus(k),wait_until='domcontentloaded',timeout=60000);time.sleep(10)
            s=BeautifulSoup(pg.content(),'html.parser')
            r=m.find_rows_by_columns(s,['台番','差枚','G数','BB','RB','ART','合成'])
            print('DUMP',json.dumps([k,r],ensure_ascii=False),flush=True)
            fail+=not r
        except Exception as e:print('ERR',k,str(e)[:90],flush=True);fail+=1;time.sleep(20)
        if fail>=3:break
