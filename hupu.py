import hashlib
import common
import re
import sys
import time
from common import fetch, clean

BASE = "https://nba.hupu.com/games"


def schedule(day=None):
    games = {}
    page = fetch(f"{BASE}/{day}" if day else BASE)
    if day:
        date = re.search(r'class="table_list_r2"[^>]*\bdate="([0-9-]+)"', page)
        if not date or date[1] != day:
            raise ValueError("无法核实虎扑赛程日期")
    for block in page.split('class="list_box"')[1:]:
        mid = re.search(r'/games/(?:boxscore|playbyplay|live)/(\d+)', block)
        teams = re.findall(r'/teams/[^"]+">([^<]+)</a>', block)
        status = re.search(r'class="team_vs_b">(.*?)</div>', block, re.S)
        if mid and len(teams) >= 2:
            title = " vs ".join(map(clean, teams[:2]))
            games[mid[1]] = title + ("  " + clean(status[1]) if status else "")
    return games


def events(page, known=None, floor=-1):
    rows = {}
    period = ""
    records = re.findall(r'<tr\b[^>]*\bid="(\d+)"[^>]*>(.*?)</tr>', page, re.S)
    for rid, body in sorted(records, key=lambda item: int(item[0])):
        if known is not None and (int(rid) <= floor or rid in known) and "开始" not in body:
            continue
        cells = [clean(s) for s in re.findall(r'<td\b[^>]*>(.*?)</td>', body, re.S)]
        if len(cells) != 4:
            continue
        clock, team, text, score = cells
        start = re.search(r'(第[一二三四1234]节|第?[一二三四\d]*个?加时赛?)开始', text)
        if start:
            period = start[1]
        if known is not None and (int(rid) <= floor or rid in known):
            continue
        rows[rid] = f"{period} {clock}  {score}  {team}  {text}".strip()
    if not rows and (not known or not records):
        raise ValueError("虎扑暂无文字实录，可能尚未开赛或网页结构有变")
    return rows


class Feed:
    def __init__(self, mid, last):
        self.mid, self.last = mid, last
        self.digest = None
        self.known = set()
        self.floor = -1
        self.teams = "虎扑 " + mid
        self.recent = {}

    def poll(self):
        page = fetch(f"{BASE}/playbyplay/{self.mid}")
        digest = hashlib.blake2b(page.encode(), digest_size=16).digest()
        if digest == self.digest:
            return {}
        status = re.search(
            rf'href="/?(?:https?://nba\.hupu\.com/)?games/(?:boxscore|live|playbyplay)/{self.mid}"[^>]*>\s*<p>\s*(已结束|未开始|未开赛)\s*</p>',
            page)
        ended = status and status[1] == "已结束"
        if status and not ended and not self.known:
            raise common.WaitingForLive()
        rows = events(page, self.known, self.floor)
        self.digest = digest
        first = not self.known
        if first:
            title = re.search(r'<title>\s*(?:\d+月\d+日)?([^<]+?)文字直播', page)
            if title:
                self.teams = clean(title[1]).replace("vs", "  /  ")
        if rows:
            self.known.update(rows)
            if len(self.known) > 512:
                ids = sorted(self.known, key=int)
                self.floor = int(ids[-513])
                self.known = set(ids[-512:])
            self.recent.update(rows)
            self.recent = {k: self.recent[k] for k in sorted(self.recent, key=int)[-3:]}
        common.session.observe("虎扑", int(next(reversed(self.recent))), ended)
        if first:
            return {k: rows[k] for k in list(rows)[-self.last:]}
        return rows


def watch(args):
    feed = Feed(args.id, args.last)
    interval = max(15, args.interval)
    pace = common.Pace("虎扑", interval)
    delay = interval
    while True:
        try:
            for line in feed.poll().values():
                print(line, flush=True)
            delay = pace.success()
        except common.WaitingForLive as exc:
            if args.once:
                raise
            delay = pace.waiting()
            print(f"{exc}，{delay} 秒后再检查，Ctrl+C 退出", file=sys.stderr)
        except (OSError, ValueError) as exc:
            if args.once:
                raise
            delay = min(max(interval, 120), delay * 2)
            print(f"{exc}，{delay} 秒后重试，Ctrl+C 退出", file=sys.stderr)
        common.session.report()
        if args.once:
            return
        time.sleep(common.session.remaining(delay))
        if not common.session.remaining(1):
            return
