"""Writes schedule.json: today's and tomorrow's programmes of the channels in channels.json, from public TV guides.

The guides are three that iptv-org/epg lists (Türksat Kablo, D-Smart, Digiturk) and, for Tivibu Spor, epgshare01.online.
Each channel comes from the first guide that has real programmes for it. Python's standard library only.
A time is minutes since 1970 (UTC): {"made": minutes, "channels": {"Kanal D": [[start, end, "title"], ...]}}
"""
import datetime as dt
import gzip
import html
import io
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TR = dt.timezone(dt.timedelta(hours=3))   # Türkiye keeps +03:00 all year
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'schedule.json')
PLAIN = str.maketrans('ıİğĞüÜşŞöÖçÇâÂîÎ', 'iigguussooccaaii')
LIMIT = 60_000_000


def key(name):
    s = re.sub(r'\b(HD|SD)\b', '', html.unescape(name)).translate(PLAIN).lower()
    return re.sub(r'[^a-z0-9]', '', s)


def get(url, **headers):
    r = urllib.request.Request(url, headers=dict({'User-Agent': 'tv-schedule/1.0'}, **headers))
    for again in (True, False):
        try:
            with urllib.request.urlopen(r, timeout=40) as a:
                return a.read(LIMIT), a.headers
        except Exception:
            if not again:
                raise
            time.sleep(3)


def minutes(day, hour, minute):
    return int(dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=TR).timestamp() // 60)


def turksat(days):
    """One file a day of the month; an old month's file is refused by its date."""
    out = {}
    for day in days:
        data, head = get('https://www.turksatkablo.com.tr/userUpload/EPG/%02d.json' % day.day)
        made = head.get('Last-Modified')
        if made and time.time() - time.mktime(time.strptime(made, '%a, %d %b %Y %H:%M:%S %Z')) > 12 * 86400:
            raise ValueError('old file')
        seen = set()
        for c in json.loads(data.decode('utf-8-sig'))['k']:
            k, last, base = key(c['n']), -1, minutes(day, 0, 0)
            if k in seen:   # some channels are there twice
                continue
            seen.add(k)
            for p in c.get('p') or []:
                a, b = [int(x[:2]) * 60 + int(x[3:5]) for x in (p['c'], p['d'])]
                if a < last:
                    base += 1440
                last = a
                out.setdefault(k, []).append((base + a, base + b + (1440 if b <= a else 0), p['b']))
    return out


def dsmart(days):
    out = {}
    for day in days:
        page, pages = 1, 1
        while page <= pages:
            d = json.loads(get('https://www.dsmart.com.tr/api/v1/public/epg/schedules?page=%d&limit=10&day=%s' % (page, day))[0])['data']
            pages = min(30, -(-int(d['total']) // 10))
            for c in d['channels']:
                last, base = -1, minutes(day, 0, 0)
                for p in c['schedule']:   # only the time of day is right in start_date (UTC)
                    a = (int(p['start_date'][11:13]) * 60 + int(p['start_date'][14:16]) + 180) % 1440
                    h, m = p['duration'].split(',')[-1].strip().split(':')[:2]
                    if a < last:
                        base += 1440
                    last = a
                    out.setdefault(key(c['channel_name']), []).append((base + a, base + a + int(h) * 60 + int(m), p['program_name']))
            page += 1
    return out


def digiturk(days):
    out = {}
    for day in days:
        t = get('https://www.digiturk.com.tr/Ajax/GetTvGuideFromDigiturk?Day=%s+00%%3A00%%3A00' % day.strftime('%m%%2F%d%%2F%Y'),
                **{'X-Requested-With': 'XMLHttpRequest'})[0].decode('utf-8', 'replace')
        for c in t.split('channelContent')[1:]:
            name = re.search(r'id="channelID"[^>]*value="([^"]*)"', c)
            last, base = -1, minutes(day, 0, 0)
            for p in c.split('channelDetail')[1:]:
                a, n = re.search(r'time-hour">\s*(\d\d):(\d\d)', p), re.search(r'totalMinute">[^\d<]*(\d+)', p)
                title = re.search(r'wholeDates-title"[^>]*?title="([^"]*)"', p)
                if not (name and a and n and title):
                    continue
                at = int(a[1]) * 60 + int(a[2])
                if at < last:
                    base += 1440
                last = at
                out.setdefault(key(name[1]), []).append((base + at, base + at + int(n[1]), title[1]))
    return out


def epgshare(days):
    """Tivibu Spor only."""
    t = gzip.GzipFile(fileobj=io.BytesIO(get('https://epgshare01.online/epgshare01/epg_ripper_TR3.xml.gz')[0])).read(LIMIT * 3).decode('utf-8', 'replace')
    out = []
    for tag, title in re.findall(r'<programme ([^>]*channel="TİVİBU\.SPOR\.tr"[^>]*)>\s*<title[^>]*>([^<]*)', t):
        a, b = [int(dt.datetime.strptime(re.search(w + r'="(\d{12})\d\d ([+-]\d{4})"', tag).expand(r'\1 \2'), '%Y%m%d%H%M %z').timestamp() // 60)
                for w in ('start', 'stop')]
        out.append((a, b, title))
    return {key('Tivibu Spor'): out}


def tidy(rows, names, first, end):
    """In order, without overlaps; titles that only repeat the channel's name are no programmes."""
    out = []
    for a, b, title in sorted(rows, key=lambda r: r[:2]):
        title = re.sub(r'\s+', ' ', html.unescape(title)).strip()[:120]
        title = re.sub(r' (Ve|İle) ', lambda m: ' %s ' % {'Ve': 've', 'İle': 'ile'}[m[1]], title)
        if not key(title) or re.sub(r'(tv|yayini|yayinlari|canliyayin)+$', '', key(title)) in names or b <= first or a >= end or not 0 < b - a <= 1440:
            continue
        if out and out[-1][2] == title and a <= out[-1][1]:
            out[-1][1] = max(b, out[-1][1])
            continue
        if out and a < out[-1][1]:
            out[-1][1] = a
            if out[-1][1] <= out[-1][0]:
                out.pop()
        out.append([a, b, title])
    return out


def main():
    now = dt.datetime.now(TR)
    today = now.date()
    days = [today, today + dt.timedelta(days=1)]
    first, end = minutes(today, 0, 0), minutes(today, 0, 0) + 3 * 1440
    with open(os.path.join(HERE, 'channels.json'), encoding='utf-8') as f:
        channels = json.load(f)

    def read(g):
        try:
            return g.__name__, g(days)
        except Exception as e:
            print('%s: FAILED, %s %s' % (g.__name__, type(e).__name__, str(e)[:120]))
            return g.__name__, {}
    with ThreadPoolExecutor(4) as pool:
        guides = list(pool.map(read, (turksat, dsmart, digiturk, epgshare)))
    down = {guide for guide, found in guides if not any(found.values())}
    new, used = {}, {}
    for name, also in channels.items():
        keys = [key(n) for n in [name] + also]
        names = {re.sub(r'tv$', '', k) for k in keys} | set(keys)
        for guide, found in guides:
            if guide == 'epgshare' and name != 'Tivibu Spor':
                continue
            rows = tidy([r for k in keys[:] if k in found for r in found[k]][:600], names, first, end)
            if guide == 'epgshare' and (len({r[2] for r in rows}) < 3 or not any(r[1] > now.timestamp() / 60 for r in rows)):
                rows = []   # old or wrong: only the name
            if rows:
                new[name], used[name] = rows, guide
                break
    for guide, found in guides:
        print('%s: %d channels read, %d used' % (guide, len(found), sum(1 for u in used.values() if u == guide)))
    try:
        with open(OUT, encoding='utf-8') as f:
            old = json.load(f)['channels']
    except (OSError, ValueError, KeyError):
        old = {}
    if len(new) < max(1, len(old) // 2):
        sys.exit('Only %d channels: the last good file stays.' % len(new))
    for name in channels:   # while a guide is down, its channels keep what the last file still knows
        left = [r for r in old.get(name, []) if r[1] > first]
        if name not in new and left and down & ({'epgshare'} if name == 'Tivibu Spor' else {'turksat', 'dsmart', 'digiturk'}):
            new[name] = left
    print('without a schedule:', ', '.join(n for n in channels if n not in new) or 'none')
    text = json.dumps({'made': int(now.timestamp() // 60), 'channels': new}, ensure_ascii=False, separators=(',', ':'))
    with open(OUT + '.new', 'w', encoding='utf-8') as f:
        f.write(text + '\n')
    os.replace(OUT + '.new', OUT)
    print('%d channels, %d KB' % (len(new), len(text.encode()) // 1024))


if __name__ == '__main__':
    main()
