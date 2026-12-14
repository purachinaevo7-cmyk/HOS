"""Monday edition of HOS Benefits Watch."""
import datetime as dt
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).parent
OUT = ROOT / 'weekly'
TODAY = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
MONDAY = TODAY - dt.timedelta(days=TODAY.weekday())
if '--preview' in sys.argv:
    MONDAY += dt.timedelta(days=7)
START = MONDAY - dt.timedelta(days=7)
END = MONDAY - dt.timedelta(days=1)
PNG = OUT / f'{START}.png'
REPORT = OUT / f'{START}.md'

from watch import TOPICS, CHECKS, priority


def angle(row):
    topic = row['topic']
    return topic, *TOPICS[topic][3:]


def draw(period, stats, panels):
    ink, teal, gold = '#152D42', '#00685E', '#FFBA4A'
    image = Image.new('RGB', (1080, 1350), '#FFF9EB')
    pen = ImageDraw.Draw(image)

    def label(x, y, value, size, color=ink, width=960):
        while True:
            font = ImageFont.truetype('/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc', size)
            if pen.textlength(value, font=font) <= width:
                break
            size -= 1
        pen.text((x, y), value, fill=color, font=font, anchor='lt')

    label(54, 46, 'HOS    /    BENEFITS WATCH     +     WEEKLY', 27, teal)
    label(54, 104, '今週の福利厚生ノート', 64)
    label(54, 200, period+'    •    '+stats, 31)
    for i, (topic, question, answer) in enumerate(panels):
        y = 276 + i*326
        pen.rounded_rectangle((44,y,1036,y+300),32,['#C9EEE4','#FFE2AC','#DCDFFF'][i],ink,4)
        # A cat employee in three poses.
        x = 171
        pen.rounded_rectangle((91,y+194,251,y+298),48,teal,ink,5)
        ears = [(x+a,y+b) for a,b in [(-86,134),(-77,45),(-23,85),(23,85),(77,45),(86,134)]]
        pen.polygon(ears,gold)
        pen.line(ears,ink,6)
        pen.ellipse((80,y+83,262,y+229),gold,ink,5)
        pen.rectangle((91,y+95,251,y+135),gold)
        for dx in (-34,34):
            if i == 2:
                pen.arc((x+dx-11,y+131,x+dx+11,y+155),180,360,ink,5)
            else:
                pen.ellipse((x+dx-6,y+133,x+dx+6,y+155),ink)
        pen.polygon([(162,y+166),(180,y+166),(171,y+176)],ink)
        pen.arc((151,y+162,191,y+192),10,170,ink,4)
        label(144,y+246,'0'+str(i+1),34,'white')
        label(300,y+30,topic,37,teal)
        pen.rounded_rectangle((292,y+92,1006,y+188),25,'white',ink,3)
        pen.polygon([(294,y+128),(268,y+152),(299,y+153)],'white')
        label(312,y+123,question,35,width=670)
        label(300,y+220,answer,34,width=698)
    label(54,1280,'日報から考えた架空の会話と改善案  ｜  出典は週報本文へ',29,teal)
    image.save(PNG)


def generate():
    OUT.mkdir(exist_ok=True)
    days = [d for d in json.loads((ROOT/'archive.json').read_text())
            if str(START) <= d['date'] <= str(END)]
    rows = {r['key']:r for d in days for r in d['rows'] if r['topic'] in TOPICS and r.get('source')}
    counts = Counter(r.get('kind') for r in rows.values())
    ranked = sorted((r for r in rows.values() if r.get('kind') in CHECKS), key=priority)
    topics = Counter(angle(r)[0] for r in rows.values())
    period = f'{START} 〜 {END}'
    stats = f'日報 {len(days)}/7日分　掲載 {len(rows)}件'
    panels = []
    lines = ['# 福利厚生3.0 週報　'+period, stats,
             '取得失敗のあった日報は'+str(sum(bool(d['failed']) for d in days))+'日分です。',
             f'![週報イラスト]({PNG.name})', '## 今週のポイント',
             '掲載数は日報内の集計です。会話と改善案は編集上の提案です。']
    lines.append(' ｜ '.join(f'{k} {counts[k]}件' for k in CHECKS))
    if ranked:
        lines.extend(['## 制度改定で優先して確認すること', ranked[0]['title'], ranked[0]['tip']])
    for topic in dict.fromkeys([r['topic'] for r in ranked]+list(topics)):
        count = topics[topic]
        matches = [r for r in rows.values() if angle(r)[0] == topic]
        panel = angle(matches[0])
        if len(panels) < 3:
            panels.append(panel)
        lines.extend([f'### {topic}（{count}件）', panel[1]+'　'+panel[2]])
        for r in matches:
            title = re.sub(r'[<>\[\]]', '', r['title'])
            lines.append(f"- {r.get('kind','参考')}・{r['label']}・{r['date']}・出典：{r['source']} [{title}]({r['link']})")
    if not panels:
        lines.append('対象期間の掲載記事はありません。')
        panels.append(('掲載記事なし','今週はデータがないの？','日報の取得状況を確認しよう。'))
    credits = list(dict.fromkeys(r['source'] for r in rows.values()))
    if credits:
        lines.insert(2, '出典：'+'、'.join(credits))
    draw(period, stats, panels)
    REPORT.write_text('\n\n'.join(lines)+'\n')
    index = sorted(OUT.glob('????-??-??.md'), reverse=True)
    (OUT/'README.md').write_text('# Benefits Watch 週報\n\n'+''.join(
        f'- [{p.stem} の週]({p.name})\n' for p in index))


def send():
    import requests
    hook = os.environ['DISCORD_WEBHOOK_URL']
    if not re.match(r'https://(?:discordapp|discord)\.com/api/webhooks/', hook):
        raise ValueError('Discord設定を確認してください')
    link = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/blob/main/benefits/weekly/{REPORT.name}"
    sources = next((s for s in REPORT.read_text().splitlines() if s.startswith('出典：')), '')
    payload = {'content':'**福利厚生3.0 週報**　'+str(START)+' 〜 '+str(END)+'\n'+sources[:1400]+'\n全記事と出典　<'+link+'>',
               'allowed_mentions':{'parse':[]}}
    try:
        result = requests.post(hook, params={'wait':'true'}, timeout=35, allow_redirects=False,
                               headers={'User-Agent':'DiscordBot (https://github.com/purachinaevo7-cmyk/HOS, 1.0)'},
                               data={'payload_json':json.dumps(payload)},
                               files={'files[0]':(PNG.name, PNG.read_bytes(),'image/png')})
    except requests.RequestException:
        raise RuntimeError('Discord接続失敗') from None
    if result.status_code != 200 or not result.json().get('attachments'):
        raise RuntimeError(f'Discord画像送信を確認できません HTTP {result.status_code}')


if __name__ == '__main__':
    send() if sys.argv[1:] == ['send'] else generate()
