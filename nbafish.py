"""直播吧 / 虎扑 NBA 文字直播"""
import argparse
import json
import re
import sys
import time
from common import clean, fetch
import hupu
import common
import mixed
import immersive

BASE = "https://dingshi4pc.qiumibao.com/livetext/data/cache"


def schedule():
    page = fetch("https://www.zhibo8.com/")
    games = {}
    for attrs, body in re.findall(r"<li\b([^>]*)>(.*?)</li>", page, re.S):
        tags = dict(re.findall(r'([\w-]+)="([^"]*)"', attrs))
        mid = tags.get("id", "").removeprefix("saishi")
        if not mid.isdecimal() or "NBA" not in tags.get("label", "").split(","):
            continue
        if tags.get("data-type") != "basketball":
            continue
        games[mid] = tags.get("data-time", "") + " " + clean(body.split("</b>")[0].split("</time>")[-1])
    return games


def latest(mid):
    return int(fetch(f"{BASE}/max_sid/{mid}/0.htm").strip())


def read_page(mid, end):
    records = json.loads(fetch(f"{BASE}/livetext/{mid}/0/page_10/{end}.htm"))
    if not isinstance(records, list) or not all(isinstance(x, dict) for x in records):
        raise ValueError("直播页格式异常")
    return {int(x["live_sid"]): x for x in records}


def messages(mid, cursor, high):
    while cursor < high:
        end = (cursor // 10 + 1) * 10
        rows = read_page(mid, end)
        limit = min(end, high)
        if not rows or max(rows) < limit:
            raise ValueError("直播页还没更新完整")
        for sid in sorted(rows):
            if cursor < sid <= limit:
                common.session.observe("直播吧", sid, clean(rows[sid].get("pid_text"))
                                       in {"比赛结束", "全场结束", "完场", "已结束"})
                yield sid, rows[sid]
        cursor = limit


def render(row, mode):
    def field(key):
        return clean(row.get(key))

    host = field("user_chn") or "解说"
    fan = field("user_name") or "吧友"
    quote, reply, raw = map(field, ("user_live_text", "reply_text", "live_text"))
    stamp = " ".join(filter(None, [field("live_time")[-8:], field("pid_text"), field("live_ptime")]))
    away, home = field("visit_score"), field("home_score")
    if away and home:
        stamp += f"  客 {away}–{home} 主"
    lines = []
    if quote:
        if mode != "host":
            lines.append(f"{fan}  {quote}")
        if reply and mode != "fans":
            lines.append(f"↳ {host} 回复 {fan}  {reply}")
    elif raw and mode != "fans":
        lines.append(f"{host}  {raw}")
    return stamp + "\n  " + "\n  ".join(lines) if lines else ""


def watch(args):
    cursor = None
    delay = args.interval
    pace = common.Pace("直播吧", delay)
    while True:
        try:
            high = latest(args.id)
            common.check_live(high, cursor)
            if cursor is None:
                cursor = max(0, high - args.last)
            for sid, row in messages(args.id, cursor, high):
                line = render(row, args.mode)
                if line:
                    print(line, flush=True)
                cursor = sid
            cursor = max(cursor, high)
            if args.once:
                common.session.report()
                return
            delay = pace.success()
        except common.WaitingForLive as exc:
            if args.once:
                raise
            delay = pace.waiting()
            print(f"{exc}，{delay} 秒后再检查，Ctrl+C 退出", file=sys.stderr)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if args.once:
                raise
            delay = min(max(60, args.interval), delay * 2)
            print(f"暂时无法更新（{exc}），{delay} 秒后重试，Ctrl+C 退出", file=sys.stderr)
        common.session.report()
        time.sleep(common.session.remaining(delay))
        if not common.session.remaining(1):
            return


def load_games(listing):
    try:
        return listing()
    except (OSError, ValueError) as exc:
        print(f"赛程加载失败（{exc}）")
        return {}


def choose_game(games):
    ids = list(games)
    for index, mid in enumerate(ids, 1):
        print(f"{index:>2}. {games[mid]}  [{mid}]")
    if not ids:
        print("暂无赛程，可手动输入比赛 ID")
    while True:
        value = input("比赛序号或 ID（回车退出）> ").strip()
        if not value:
            return None
        if re.fullmatch("[0-9]{1,18}", value):
            if 1 <= int(value) <= len(ids):
                return ids[int(value) - 1]
            if not ids or value in games or len(value) >= 5:
                return value
        print("请输入列表中的序号或完整比赛 ID")


def team_key(name):
    aliases = {"小牛": "独行侠", "七六人": "76人",
               "拓荒者": "开拓者"}
    return aliases.get(name, name)


def match_hupu(title):
    game = re.match(r"(\d{4}-\d{2}-\d{2})\s+.*?(\S+)\s+(?:-|vs)\s+(\S+)$", title, re.I)
    if not game:
        raise ValueError("直播吧赛程中未找到该场日期和对阵")
    teams = {team_key(game[2]), team_key(game[3])}
    matches = []
    for mid, other in hupu.schedule(game[1]).items():
        pair = other.split("  ", 1)[0].split(" vs ")
        if len(teams) == 2 and {team_key(name) for name in pair} == teams:
            matches.append(mid)
    if len(matches) != 1:
        raise ValueError(f"虎扑同日匹配到 {len(matches)} 场")
    return matches[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id", nargs="?", help="直播吧比赛 ID，省略时显示赛程")
    parser.add_argument("--mode", choices=["all", "host", "fans"], default="all",
                        help="全部、只看解说或只看入选留言")
    parser.add_argument("--last", type=int, default=20, help="启动时回看最近多少个消息序号")
    parser.add_argument("--interval", type=int, default=5, help="刷新秒数，最少 3")
    parser.add_argument("--once", action="store_true", help="读完即退出")
    parser.add_argument("-s", "--source", choices=["zhibo8", "hupu", "mix"], help="指定平台，比赛 ID 仅在对应平台有效")
    parser.add_argument("--hupu-delay", type=int, default=0, help="旧版混排虎扑延迟秒数，默认 0")
    parser.add_argument("--hupu-id", help="沉浸模式下同一场的虎扑 ID，位置参数为直播吧 ID")
    parser.add_argument("--buffer", type=int, default=5, help="旧版混排排序缓冲秒数，默认 5")
    parser.add_argument("--late", choices=["summary", "full"], default="summary",
                        help="落后已输出时间超过 15 秒的虎扑事件，默认合并提示，full 显示全文")
    parser.add_argument("--doctor", action="store_true", help="检查四个 HTTPS 地址后退出")
    parser.add_argument("--direct", action="store_true", help="仅本进程禁用 urllib 代理")
    parser.add_argument("--tls12", action="store_true", help="仅使用 TLS 1.2，仍校验证书")
    parser.add_argument("--legacy", action="store_true", help="第 3 项使用旧版双源混排，启用 --buffer、--late 和 --hupu-delay")
    parser.add_argument("--stats", action="store_true", help="实时显示累计请求和下载量")
    parser.add_argument("--fixed", action="store_true", help="无新消息时保持原刷新间隔")
    parser.add_argument("--postgame", type=int, default=300, help="识别完赛后继续刷新秒数，默认 300，-1 禁用")
    args = parser.parse_args()
    if args.postgame < -1:
        parser.error("--postgame 最小为 -1")
    common.session = common.Session(args.postgame, args.stats, args.fixed)
    common.direct, common.tls12 = args.direct, args.tls12
    if args.doctor:
        raise SystemExit(common.doctor())
    if not 0 <= args.buffer <= 300:
        parser.error("缓冲范围 0 到 300 秒")
    if args.interval < 3 or args.last < 1:
        parser.error("刷新间隔至少 3 秒，回看数量至少 1")
    if not args.source and not args.id:
        print("1  直播吧 · 中文解说、精选吧友留言和回复")
        print("2  虎扑   · 逐回合文字实录")
        print("3  沉浸   · 固定虎扑比分和回合，下方滚动直播吧解说")
        choice = input("选择来源 [1] > ").strip() or "1"
        if choice not in ("1", "2", "3"):
            parser.error("请输入 1、2 或 3")
        args.source = {"1":"zhibo8", "2":"hupu", "3":"mix"}[choice]
    dual = args.source == "mix"
    use_hupu = args.source == "hupu"
    if dual and not 0 <= args.hupu_delay <= 300:
        parser.error("延迟范围 0 到 300 秒")
    if args.hupu_id is not None and not dual:
        parser.error("--hupu-id 只适用于 -s mix")
    if use_hupu and args.mode != "all":
        parser.error("虎扑文字实录没有解说和留言分类，请使用 --mode all")
    for mid in (args.id, args.hupu_id):
        if mid is not None and not re.fullmatch("[0-9]+", mid):
            parser.error("比赛 ID 应为数字")
    if dual:
        print(("旧版混排" if args.legacy else "沉浸模式") + " · 直播吧赛程")
    else:
        print("虎扑 · 文字实录" if use_hupu else "直播吧 · 文字直播")
    if not args.id or (dual and not args.hupu_id):
        games = load_games(hupu.schedule if use_hupu else schedule)
        if not args.id:
            args.id = choose_game(games)
            if not args.id:
                return
    if dual:
        if not args.hupu_id:
            try:
                args.hupu_id = match_hupu(games.get(args.id, ""))
            except (OSError, ValueError) as exc:
                print(f"无法自动配对（{exc}），切换为直播吧纯文本。"
                      "可用 --hupu-id 指定虎扑比赛 ID。", file=sys.stderr)
                return watch(args)
        print(f"直播吧 {args.id} · 虎扑 {args.hupu_id}")
        return (mixed if args.legacy else immersive).watch(args, latest, messages, render)
    if use_hupu:
        hupu.watch(args)
    else:
        watch(args)


if __name__ == "__main__":
    # Preserve Unicode replies and emoji when Windows redirects output.
    if (sys.platform == "win32" and sys.stdout and not sys.stdout.isatty()
            and hasattr(sys.stdout, "reconfigure")):
        import os
        if not os.environ.get("PYTHONIOENCODING"):
            sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except common.WaitingForLive as exc:
        sys.exit(str(exc))
    except (KeyboardInterrupt, EOFError):
        print()
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"读取失败，请确认比赛已有文字直播并稍后重试（{error}）")
