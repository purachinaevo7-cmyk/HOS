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

TODAY = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
START = TODAY - dt.timedelta(days=30)
ROOT = Path(__file__).parent
FILE = ROOT / f'{TODAY}.md'
INDEX = ROOT / 'archive.json'
TOPICS = [
    ('育児・介護', '育児|共同親権|介護|育休|parental|caregiv|childcare', '両立支援の対象者で復職半年後の定着率を追う。代替要員の費用も含める。'),
    ('健康', '健康|メンタル|mental|health|wellness', '希望部署で試し、個人を特定せず欠勤日数の推移を比較する。委託費も計上する。'),
    ('働く時間', '休暇|勤務|leave|flexible', '繁忙期を含めて試行し、残業時間と成果量を比較する。シフト調整の工数も記録する。'),
    ('生活支援', '住宅|食事|通勤|housing|commut|meal', '対象拠点で利用率と採用承諾率を追う。補助額と申請処理費を分ける。'),
]
SOURCES = ['日本の報道・発表', '海外の報道・発表', '日本関連の研究', '海外を含む研究']


def read(endpoint, params):
    req = http.Request(endpoint + '?' + url.urlencode(params), headers={'User-Agent': 'HOS-BenefitsWatch/1.0'})
    with http.urlopen(req, timeout=25) as response:
        return response.read(5000000)


def collect(i):
    if i < 2:
        query, lang, region = [
            ('福利厚生 (導入 OR 拡充 OR 新設) 企業', 'ja', 'JP'),
            ('"employee benefits" (launches OR expands OR introduces) employer', 'en', ['US','GB','CA','AU','IN','SG','IE'][TODAY.weekday()])
        ][i]
        rss = ET.fromstring(read('https://news.google.com/rss/search', dict(
            q=query+' when:30d', hl=lang, gl=region, ceid=region+':'+lang)))
        if rss.find('channel') is None:
            raise ValueError('Invalid RSS')
        for item in rss.findall('./channel/item'):
            date = email.utils.parsedate_to_datetime(item.findtext('pubDate')).date()
            yield date, item.findtext('title'), item.findtext('link')
    else:
        query = 'TITLE_ABS:("paid parental leave" OR "employee benefits" OR "workplace wellness" OR "flexible working arrangements" OR "paid sick leave" OR "workplace childcare")'
        if i == 2:
            query += ' AND (AFF:Japan OR TITLE_ABS:Japan)'
        query += f' AND FIRST_PDATE:[{START} TO {TODAY}]'
        data = json.loads(read('https://www.ebi.ac.uk/europepmc/webservices/rest/search',
                               dict(query=query, format='json', pageSize=100)))
        for paper in data['resultList']['result']:
            if paper.get('firstPublicationDate') and paper.get('id'):
                yield (dt.date.fromisoformat(paper['firstPublicationDate']),
                       paper['title']+' — '+(paper.get('journalTitle') or 'Europe PMC'),
                       'https://europepmc.org/article/'+paper['source']+'/'+paper['id'])


def select(seen):
    rows, failed = [], []
    for i, label in enumerate(SOURCES):
        try:
            for date, title, link in sorted(collect(i), reverse=True):
                if i == 0 and not re.search(r'福利厚生|育休|休暇|手当|補助|支援制度', title):
                    continue
                if i == 1 and not re.search(
                    r'employee benefits|staff benefits|parental leave|paid leave|workplace wellness|benefits for (employees|workers)|employee wellness|employee perks', title.split(' - ')[0], re.I
                ):
                    continue
                key = re.sub(r'\W', '', title.split(' - ')[0].split(' — ')[0].lower())
                if not key or key in seen or not START <= date <= TODAY:
                    continue
                if url.urlsplit(link).hostname not in ('news.google.com', 'europepmc.org'):
                    continue
                topic, tip = next(((name, tip) for name, pattern, tip in TOPICS
                                   if re.search(pattern, title, re.I)),
                                  ('制度全般', '対象部署を絞り、導入前後の利用率と定着率を確認する。事務負担を月次で測る。'))
                rows.append(dict(label=label, date=str(date), title=' '.join(title.split()),
                                 link=link, topic=topic, tip=tip, key=key))
                seen.add(key)
                break
        except Exception as exc:
            print(label, type(exc).__name__)
            failed.append(label)
    return rows, failed


def generate():
    history = json.loads(INDEX.read_text()) if INDEX.exists() else []
    if any(day['date'] == str(TODAY) for day in history):
        return
    rows, failed = select({r['key'] for day in history for r in day['rows']})
    if len(failed) == 4:
        raise RuntimeError('全情報源の取得に失敗')
    lines = [f'# 福利厚生3.0 ｜ {TODAY}', f'直近30日から未掲載 {len(rows)} 件。見出し・書誌情報に基づく速報です。']
    if failed:
        lines.append('取得失敗：'+'、'.join(failed))
    for row in rows:
        title = re.sub(r'([\\`*<>_\[\]#@])', r'\\\1', row['title'])
        lines.extend([f"## {row['label']} ｜ {row['topic']} ｜ {row['date']}",
                      title, '<'+row['link']+'>', '**検討案** '+row['tip']])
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
        lines += [f"・{r['label']}／{r['topic']}　{r['title'][:120]}" for r in day['rows']]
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
