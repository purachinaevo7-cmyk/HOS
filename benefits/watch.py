"""HOS-PJ-002 daily digest. Python 3.11+."""
import datetime as dt
import email.utils
import json
import os
import re
import sys
import urllib.error
import urllib.parse as url
import urllib.request as http
import xml.etree.ElementTree as ET
from pathlib import Path

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

TODAY = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
START = TODAY - dt.timedelta(days=365)
ROOT = Path(__file__).parent
FILE = ROOT / f'{TODAY}.md'
INDEX = ROOT / 'archive.json'
# Japanese and English search terms, headline filter, editorial prompts.
TOPICS = {
    '保障': ('団体保険 OR 団体長期障害所得補償 OR 就業不能保障 OR 遺族保障 OR 団体生命保険',
           'group life insurance|group disability insurance|employee insurance|employer-sponsored health insurance|income protection benefits',
           r'団体.*(?:保険|保障|補償)|就業不能保障|遺族保障|GLTD|(?:group|employer|employee|workplace|staff).*?(?:insurance|income protection|disability benefits|death benefits)|income protection benefits',
           '休職が長引くと、収入はどうなる？','保障が始まる日と給付期間を確認しよう。'),
    '退職金制度': ('退職金制度 OR 企業年金 OR 企業型DC OR 退職給付 OR 企業型確定拠出年金',
              'workplace pension|occupational pension|employer retirement plan|401(k)|defined benefit pension',
              r'退職金|退職給付|企業年金|企業型|確定給付企業|401\s*\(?k|(?:workplace|corporate|occupational|employer|defined benefit|defined contribution|employee|company).*?(?:pension|retirement (?:plan|benefit|scheme))|pension.*employer',
              '転職したら積立金はどうなる？','退職時の選択肢と手続き期限を整理しよう。'),
    '食事補助・社員食堂': ('食事補助 OR 社員食堂 OR 社食 OR 福利厚生ランチ OR 昼食補助',
                  'workplace cafeteria|employee cafeteria|staff canteen|employee meal benefits|meal vouchers',
                  r'社員食堂|社食|福利厚生ランチ|(?:社員|従業員|企業|職場|福利厚生).*(?:食事補助|昼食補助)|(?:食事補助|昼食補助).*(?:社員|従業員|企業|福利厚生)|(?:workplace|employee|staff|company|worker|employer).*?(?:canteen|cafeteria|meal|lunch)|(?:meal|lunch).*(?:employee|worker|workplace)',
                  '夜勤の人も食事補助を使える？','勤務帯ごとの利用率と自己負担を比べよう。'),
    'カフェテリアプラン': ('カフェテリアプラン OR 選択型福利厚生 OR 福利厚生ポイント',
                   'cafeteria plan|flexible benefits plan|flexible benefits scheme|flex benefits program',
                   r'カフェテリアプラン|選択型福利厚生|福利厚生ポイント|cafeteria plans?|flex(?:ible)? benefits? (?:plan|program|scheme|platform)',
                   '使い切れないポイントはどうなる？','失効率と選びにくいメニューを確認しよう。')
}


def read(endpoint, params):
    req = http.Request(endpoint+'?'+url.urlencode(params), headers={'User-Agent':'Mozilla/5.0'})
    with http.urlopen(req, timeout=9) as response:
        return response.read(5000000)


@lru_cache(maxsize=1)
def translator():
    from transformers import M2M100ForConditionalGeneration, M2M100Tokenizer
    model = 'facebook/m2m100_418M'
    return M2M100Tokenizer.from_pretrained(model, src_lang="en"), M2M100ForConditionalGeneration.from_pretrained(model).eval()


@lru_cache(maxsize=250)
def japanese(value):
    if re.search('[ぁ-んァ-ヶ一-龠]', value) and not re.search(r'[A-Za-z]+(?: [A-Za-z]+){4}', value):
        return value
    try:
        tok, model = translator()
        inputs = tok(value, return_tensors='pt', truncation=True, max_length=400)
        output = model.generate(**inputs, forced_bos_token_id=tok.get_lang_id("ja"), num_beams=3, max_new_tokens=180, no_repeat_ngram_size=5)
        result = tok.decode(output[0], skip_special_tokens=True)
        if re.search('[ぁ-んァ-ヶ一-龠]', result):
            return result
    except Exception as exc:
        print('翻訳モデル',type(exc).__name__,str(exc)[:150])
    try:
        data = json.loads(read('https://api.mymemory.translated.net/get', dict(q=value,langpair='en|ja')))
        result = data['responseData']['translatedText']
        if str(data['responseStatus']) == '200' and re.search('[ぁ-んァ-ヶ一-龠]', result):
            return result
    except Exception:
        pass
    for endpoint in ('translate.googleapis.com',):
        try:
            data = json.loads(read('https://'+endpoint+'/translate_a/single',
                                   dict(client='gtx', sl='en', tl='ja', dt='t', q=value)))
            result = ''.join(part[0] for part in data[0] if part[0])
            if re.search('[ぁ-んァ-ヶ一-龠]', result):
                return result
        except Exception:
            continue
    raise ValueError('日本語訳を取得できません')


def collect(job):
    topic, region = job
    ja, en, pattern, _, tip = TOPICS[topic]
    terms = ' OR '.join('"'+s+'"' for s in en.split('|'))
    if region == '論文':
        params = {'query.title':en.replace('|',' '), 'rows':60,
                  'filter':f'from-pub-date:{START},until-pub-date:{TODAY},type:journal-article',
                  'select':'title,DOI,published,container-title'}
        for p in json.loads(read('https://api.crossref.org/works',params))['message']['items']:
            parts = p.get('published',{}).get('date-parts',[[]])[0]
            if len(parts)==3 and p.get('title') and p.get('container-title') and p.get('DOI'):
                yield str(dt.date(*parts)),p['title'][0],p['container-title'][0],'https://doi.org/'+url.quote(p['DOI'])
    elif region == '研究':
        query = f'TITLE_ABS:({terms}) AND FIRST_PDATE:[{START} TO {TODAY}]'
        data = json.loads(read('https://www.ebi.ac.uk/europepmc/webservices/rest/search',
                               dict(query=query, format='json', pageSize=100)))
        for p in data['resultList']['result']:
            if p.get('firstPublicationDate') and p.get('title') and p.get('id'):
                yield (p['firstPublicationDate'], p['title'], p.get('journalTitle') or '欧州医学文献データベース',
                       'https://europepmc.org/article/'+p['source']+'/'+p['id'])
    else:
        lang = 'ja' if region == 'JP' else 'en'
        query = ja if region == 'JP' else terms
        rss = ET.fromstring(read('https://news.google.com/rss/search', dict(
            q='('+query+') when:365d', hl=lang, gl=region, ceid=region+':'+lang)))
        if rss.find('channel') is None:
            raise ValueError('Invalid RSS')
        for item in rss.findall('./channel/item'):
            source = item.findtext('source')
            if not source or not item.findtext('pubDate'):
                continue
            date = email.utils.parsedate_to_datetime(item.findtext('pubDate')).date()
            yield str(date), item.findtext('title','').removesuffix(' - '+source), source, item.findtext('link','')


def candidates(job):
    topic, region = job
    try:
        results = []
        for date, title, source, link in collect(job):
            if not str(START) <= date <= str(TODAY) or not link.startswith(('https://news.google.com/', 'https://europepmc.org/', 'https://doi.org/')):
                continue
            if re.search(r'横領|不正流用|私的流用|逮捕|懲戒免職|詐欺|退職給付金|不正受給|殺害|窃盗|盗難|fraud|theft|embezzlement|market (?:size|forecast|report)|shooting',title,re.I):
                continue
            if not re.search(TOPICS[topic][2], title, re.I):
                continue
            if topic == '食事補助・社員食堂' and re.search('cafeteria plan|給食費|子ども食堂', title, re.I):
                continue
            key = re.sub(r'\W', '', title.lower())
            label = '研究' if region in ('論文','研究') else ('国内報道・発表' if region == 'JP' else '海外報道・発表')
            results.append(dict(key=key, date=date, title=title, source=source, link=link,
                                topic=topic, label=label, tip=TOPICS[topic][4]))
        return results
    except Exception as exc:
        print(topic, region, type(exc).__name__)
        return None


def normalize(text):
    for pattern, term in [
        ('(?:定義された|定義済みの?)(?:寄付|貢献|拠出)(?:年金)?(?:計画|プラン|制度)?','確定拠出年金'),
        ('(?:定義された|定義済みの?)(?:利益|給付)(?:年金)?(?:計画|プラン|制度)?','確定給付年金'),
        ('欧州通話オプション','欧州型コールオプション'),
        ('プライベート株式','未公開株式'),
        ('雇用主支援の健康保険','企業が提供する医療保険'),
        ('グループ生命保険','団体生命保険'),
        ('食事券のバウチャー','食事券'),
    ]:
        text = re.sub(pattern,term,text)
    return text


def localize(row):
    row = row.copy()
    row['original'] = row['title']
    row['title'] = normalize(japanese(row['title']))
    source = row['source']
    names = {'Mathematics':'数学誌マセマティクス','RamaOnHealthcare':'ラマ・オン・ヘルスケア','www.tv-tokyo.co.jp':'テレビ東京','NPR':'米国公共ラジオ',
             'Employee Benefits':'エンプロイー・ベネフィッツ','Yahoo Finance':'ヤフーファイナンス',
             'Investing.com Canada':'インベスティング・ドットコム カナダ版',
             'Reuters':'ロイター','BBC':'英国放送協会','CNBC':'米国経済専門局ＣＮＢＣ'}
    name = names.get(source, source if re.search('[ぁ-んァ-ヶ一-龠]',source) else
                     ('研究掲載誌' if row['label']=='研究' else '報道・発表元'))
    row['source'] = name if source in name else name+'（'+source+'）'
    return row


def select(seen):
    jobs = [(t,r) for t in TOPICS for r in ('JP','US','GB','CA','AU','IN','SG','研究','論文')]
    pool, failed, rows = {}, set(), []
    with ThreadPoolExecutor(6) as executor:
        for (topic, region), batch in zip(jobs, executor.map(candidates, jobs)):
            if batch is None:
                failed.add(topic+'の一部')
            else:
                for row in batch:
                    if row['key'] not in seen:
                        pool[row['key']] = row
    if len(failed) == len(TOPICS) and not pool:
        failed.add('候補なし・一部未確認')
    ordered = sorted(pool.values(), key=lambda r:r['date'], reverse=True)
    # Prefer recent items, then vary geography and subject.
    labels = ['研究','国内報道・発表','海外報道・発表']
    attempts = 0
    for age in (30, 365):
        for label in labels+[None]*4:
            if len(rows) == 4:
                break
            if label and any(r['label']==label for r in rows):
                continue
            choices = [r for r in ordered if r['key'] not in seen and
                       (not label or r['label']==label) and
                       r['date'] >= str(TODAY-dt.timedelta(days=age))]
            choices.sort(key=lambda r:any(x['topic']==r['topic'] for x in rows))
            for item in choices[:2]:
                attempts += 1
                if attempts > 8:
                    return rows, sorted(failed)
                seen.add(item['key'])
                try:
                    rows.append(localize(item))
                    break
                except ValueError:
                    failed.add('翻訳未取得の記事は保留')
    return rows, sorted(failed)


def generate():
    history = json.loads(INDEX.read_text()) if INDEX.exists() else []
    if '--preview' not in sys.argv and any(day['date'] == str(TODAY) for day in history):
        return
    rows, failed = select({r['key'] for day in history for r in day['rows']})
    if '--preview' in sys.argv:
        print('候補', [(r['original'],r['label'],r['topic'],r['title'],r['source']) for r in rows], failed)
        if not rows:
            raise RuntimeError('検索・翻訳の動作を確認できません')
        return
    lines = [f'# 福利厚生3.0 ｜ {TODAY}', f'過去1年から未掲載 {len(rows)} 件。見出し・書誌情報に基づく速報です。']
    if failed:
        lines.append('取得失敗：'+'、'.join(failed))
    for row in rows:
        title = re.sub(r'([\\`*<>_\[\]#@])', r'\\\1', row['title'])
        lines.extend([f"## {row['label']} ｜ {row['topic']} ｜ {row['date']}",
                      title, '出典：'+row['source'], '<'+row['link']+'>', '**検討案** '+row['tip']])
    lines.extend(['## 制度設計の問い', '利用しにくい層は誰か。離職回避などの便益が制度費と運用費を上回るには何人に届く必要があるか。',
                  '発表は効果の証明ではありません。研究は対象者、比較群、観察期間を原文で確認してください。'])
    history.insert(0, dict(date=str(TODAY), rows=rows, failed=failed))
    FILE.write_text('\n\n'.join(lines)+'\n')
    INDEX.write_text(json.dumps(history, ensure_ascii=False, indent=2)+'\n')
    (ROOT/'README.md').write_text('# Benefits Watch ｜ HOS-PJ-002\n\n'+''.join(
        f"- [{d['date']}]({d['date']}.md) ｜ {len(d['rows'])}件\n" for d in history))


def notify():
    hook = os.environ['DISCORD_WEBHOOK_URL']
    if url.urlsplit(hook).hostname not in ('discord.com','discordapp.com') or not hook.startswith('https://'):
        raise ValueError('Discord設定を確認してください')
    base = 'https://github.com/'+os.environ['GITHUB_REPOSITORY']+'/blob/main/benefits/'
    if FILE.exists():
        day = json.loads(INDEX.read_text())[0]
        lines = [f"**福利厚生3.0 ｜ {TODAY}** 未掲載 {len(day['rows'])}件"]
        lines += [f"・{r['label']}／{r['topic']}　{r['title'][:145]}\n　出典：{r.get('source','過去の日報参照')[:85]}（{r['date']}）" for r in day['rows']]
        if day['failed']:
            lines.append('取得失敗：'+'、'.join(day['failed']))
        lines.append('日報と検討案 '+base+FILE.name)
    else:
        lines = ['福利厚生3.0 ｜ 日報を生成できませんでした。Actionsを確認してください。']
    payload = json.dumps(dict(content='\n'.join(lines), allowed_mentions={'parse':[]})).encode()
    try:
        with http.urlopen(http.Request(hook, data=payload, headers={'Content-Type':'application/json', 'User-Agent':'DiscordBot (https://github.com/purachinaevo7-cmyk/HOS, 1.0)'}), timeout=20):
            pass
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'Discord HTTP {exc.code}') from None
    except Exception:
        raise RuntimeError('Discord配信失敗') from None


if __name__ == '__main__':
    notify() if sys.argv[1:] == ['notify'] else generate()
