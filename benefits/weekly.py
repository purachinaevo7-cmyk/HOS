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

# Editorial prompts, not findings attributed to the source.
ANGLES = [
    ('共同親権', '共同親権と子育て', '別居していても、子どもの通院に付き添える？', '休暇の要件に同居条件があるか確認しよう。'),
    ('pension|retirement', '年金情報', '将来の受取額、どこで確認できる？', '必要な情報に何分でたどり着けるか試そう。'),
    ('epilepsy|disclosure', '職場での相談', '病気のこと、誰まで伝わるのかな？', '相談前に、情報の共有範囲を説明しよう。'),
    ('育児|介護|parental|caregiv', '育児・介護', '急に休むとき、引き継ぎが心配。', '代理を頼める人と手順をチームで決めよう。'),
    ('健康|health|wellness', '健康支援', '勤務時間中に相談してもいいの？', '利用できる時間帯を案内に明記しよう。'),
    ('休暇|leave|勤務', '働き方', '休みたいけど、同僚に負担がかかりそう。', '休暇取得率と同時に周囲の残業も見よう。'),
    ('住宅|食事|通勤|生活支援', '生活支援', '申請の手間が気になって後回しに。', '申請完了までの時間を測ってみよう。'),
]


def angle(row):
    for pattern, topic, question, answer in ANGLES:
        if re.search(pattern, row['title']+' '+row['topic'], re.I):
            return topic, question, answer
    return row['topic'], '自分も使える制度なのかな？', '対象者と申請方法を一枚にまとめよう。'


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
    rows = {r['key']:r for d in days for r in d['rows']}
    topics = Counter(angle(r)[0] for r in rows.values())
    period = f'{START} 〜 {END}'
    stats = f'日報 {len(days)}/7日分　掲載 {len(rows)}件'
    panels = []
    lines = ['# 福利厚生3.0 週報　'+period, stats,
             '取得失敗のあった日報は'+str(sum(bool(d['failed']) for d in days))+'日分です。',
             f'![週報イラスト]({PNG.name})', '## 今週のポイント',
             '掲載数は日報内の集計です。会話と改善案は編集上の提案です。']
    for topic, count in topics.most_common():
        matches = [r for r in rows.values() if angle(r)[0] == topic]
        panel = angle(matches[0])
        if len(panels) < 3:
            panels.append(panel)
        lines.extend([f'### {topic}（{count}件）', panel[1]+'　'+panel[2]])
        for r in matches:
            title = re.sub(r'[<>\[\]]', '', r['title'])
            lines.append(f"- {r['label']}・{r['date']} [{title}]({r['link']})")
    if not panels:
        lines.append('対象期間の掲載記事はありません。')
        panels.append(('掲載記事なし','今週はデータがないの？','日報の取得状況を確認しよう。'))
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
    payload = {'content':'**福利厚生3.0 週報**　'+str(START)+' 〜 '+str(END)+'\n全記事と出典　<'+link+'>',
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
