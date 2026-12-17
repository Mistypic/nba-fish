from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
import time
import sys
import common
import hupu

BJ = timezone(timedelta(hours=8))


def stamp(source, key, row):
    if source == "虎扑":
        if not (key.isdigit() and len(key) == 13):
            raise ValueError("虎扑事件编号不再符合毫秒时间格式")
        return int(key)
    dt = datetime.strptime(row["live_time"], "%Y-%m-%d %H:%M:%S")
    return int(dt.replace(tzinfo=BJ).timestamp()) * 1000


class Timeline:
    def __init__(self):
        self.pending = []
        self.watermark = 0

    def flush(self, batch, cutoff, late):
        self.pending.extend(batch)
        ready = sorted((x for x in self.pending if x[0] <= cutoff), key=lambda x: x[0])
        self.pending = [x for x in self.pending if x[0] > cutoff]
        if len(self.pending) > 1000:
            self.pending.sort(key=lambda item: item[0])
            ready.extend(self.pending[:-1000])
            self.pending = self.pending[-1000:]
        skipped = 0
        lines = []
        for ms, text in ready:
            gap = self.watermark - ms
            if late == "summary" and gap > 15000 and text.startswith("[虎扑]"):
                skipped += 1
                continue
            lines.append(("[补发] " if gap > 0 else "") + text)
            self.watermark = max(self.watermark, ms)
        if skipped:
            lines.insert(0, f"[虎扑] 已折叠 {skipped} 条较早回合（--late full 显示全文）")
        return lines


def watch(args, latest, messages, render):
    cursor = None
    feed = hupu.Feed(args.hupu_id, args.last)

    def zhibo():
        nonlocal cursor
        high = latest(args.id)
        common.check_live(high, cursor)
        start = max(0, high - args.last) if cursor is None else cursor
        batch = []
        for sid, row in messages(args.id, start, high):
            text = render(row, args.mode)
            if text:
                batch.append((stamp("直播吧", sid, row), "[直播吧] " + text))
        cursor = max(start, high)
        return batch

    def tiger():
        batch = []
        for key, text in feed.poll().items():
            ms = stamp("虎扑", key, None)
            clock = datetime.fromtimestamp(ms / 1000, BJ).strftime("%H:%M:%S")
            batch.append((ms + args.hupu_delay * 1000, f"[虎扑] {clock}  {text}"))
        return batch

    jobs = {"直播吧": zhibo, "虎扑": tiger}
    base = {"直播吧": args.interval, "虎扑": max(15, args.interval)}
    pace = {k: common.Pace(k, v) for k, v in base.items()}
    delay = base.copy()
    due = dict.fromkeys(jobs, 0)
    timeline = Timeline()
    failed = False
    with ThreadPoolExecutor(2) as pool:
        while True:
            futures = {k: pool.submit(fn) for k, fn in jobs.items() if due[k] <= time.monotonic()}
            batch = []
            errors = 0
            for name, future in futures.items():
                try:
                    batch.extend(future.result())
                    delay[name] = pace[name].success()
                except common.WaitingForLive as exc:
                    errors += 1
                    delay[name] = pace[name].waiting()
                    print(f"[{name}] {exc}", file=sys.stderr)
                except common.UPDATE_ERRORS as exc:
                    errors += 1
                    delay[name] = min(max(base[name], 120), delay[name] * 2)
                    print(f"[{name}] 更新失败，{exc}", file=sys.stderr)
                except Exception as exc:
                    failed = True
                    print(f"[{name}] 已停止，{type(exc).__name__}: {common.clean(exc)}", file=sys.stderr)
                    del jobs[name], due[name]
                    continue
                due[name] = time.monotonic() + delay[name]
            if futures:
                common.session.report()
            done = args.once or not jobs or not common.session.remaining(1)
            cutoff = float("inf") if done else (time.time() - args.buffer) * 1000
            for line in timeline.flush(batch, cutoff, getattr(args, "late", "summary")):
                print(line, flush=True)
            if done:
                if failed or (args.once and errors):
                    raise SystemExit(1)
                return
            wait = min(due.values()) - time.monotonic()
            if timeline.pending:
                wait = min(wait, min(t for t, _ in timeline.pending) / 1000 + args.buffer - time.time())
            time.sleep(common.session.remaining(max(0, wait)))
            if not common.session.remaining(1):
                for line in timeline.flush([], float("inf"), args.late):
                    print(line, flush=True)
                if failed:
                    raise SystemExit(1)
                return
