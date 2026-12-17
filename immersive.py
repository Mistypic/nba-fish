"""独立轮询、单线程绘制的终端看板。"""
from copy import copy
import os
import queue
import re
import shutil
import sys
import threading
import time
import unicodedata
from collections import deque
from contextlib import contextmanager

import common
import hupu
from common import clean


def wrap(text, width):
    line, size = "", 0
    for ch in text:
        n = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if size + n > width:
            yield line
            line, size = "", 0
        line += ch
        size += n
    yield line


@contextmanager
def screen(enabled):
    enabled = enabled and sys.stdout.isatty() and os.getenv("TERM") != "dumb"
    restore = None
    if enabled and os.name == "nt":
        import ctypes
        import msvcrt
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdout.fileno()))
        kernel = ctypes.windll.kernel32
        mode = ctypes.c_uint()
        enabled = (kernel.GetConsoleMode(handle, ctypes.byref(mode))
                   and kernel.SetConsoleMode(handle, mode.value | 4))
        if enabled:
            restore = lambda: kernel.SetConsoleMode(handle, mode.value)
    try:
        if enabled:
            print("\033[?1049h\033[?25l\033[2J", end="", flush=True)
        yield enabled
    finally:
        if enabled:
            print("\033[0m\033[?25h\033[?1049l", end="", flush=True)
        if restore:
            restore()


def panel(feed):
    feed.poll()
    events = list(feed.recent.values())
    parts = events[-1].split("  ", 2)
    return feed.teams + "    " + "   ".join(parts[:2]), events


class GameClock:
    period = ""
    last = ""

    def annotate(self, row):
        period = clean(row.get("pid_text"))
        if period != self.period:
            self.period, self.last = period, ""
        if not re.fullmatch(r"第[一二三四1-4]节|第?[一二三四\d]*个?加时赛?", period):
            return row

        direct = clean(row.get("live_ptime"))
        if direct:
            self.last = direct
            return row

        text = clean(row.get("live_text"))
        # 只识别独立报时
        report = re.fullmatch(
            rf"(?:{re.escape(period)})?(剩余|还剩|还有)?"
            r"(?:(\d{1,2})分)?(\d{1,2}(?:\.\d+)?)秒[！!。]*", text)
        if report and not row.get("user_live_text"):
            prefix, minutes, seconds = report.groups()
            limit = 5 if "加时" in period else 12
            minute = int(minutes or 0)
            if (minutes or (prefix and text.startswith(period))) and (
                    float(seconds) < 60 and minute * 60 + float(seconds) <= limit * 60):
                whole, dot, fraction = seconds.partition(".")
                self.last = f"{minute}:{whole.zfill(2)}{dot}{fraction}"
                return dict(row, live_ptime="剩 " + self.last)
        if self.last:
            return dict(row, live_ptime="上次报时 " + self.last)
        return row


KEY_BUDGET = 256


def windows_key():
    import msvcrt
    for _ in range(KEY_BUDGET):
        if not msvcrt.kbhit():
            break
        key = msvcrt.getwch()
        if key in ("\x00", "\xe0"):
            msvcrt.getwch()  # 扩展键的第二个字符可能恰好是 S 或 Q
        elif key in (" ", "s", "S", "q", "Q"):
            return key.lower()
    return ""


def posix_reader(fd):
    import select

    # 方向键和功能键通常发送 ESC [ ... 或 ESC O ...，末字节也可能是 Q/S。
    escape = ""
    deadline = 0

    def poll():
        nonlocal escape, deadline
        if escape and time.monotonic() >= deadline:
            escape = ""
        for _ in range(KEY_BUDGET):
            if not select.select([fd], [], [], 0)[0]:
                break
            ch = os.read(fd, 1)
            if not ch:
                break
            if ch == b"\x1b":
                escape = "prefix"
                deadline = time.monotonic() + .3
            elif escape == "prefix":
                escape = "sequence" if ch in (b"[", b"O") else ""
            elif escape:
                if b"@" <= ch <= b"~":
                    escape = ""
            elif ch in (b" ", b"s", b"S", b"q", b"Q"):
                return ch.decode("ascii").lower()
        return ""

    return poll


@contextmanager
def keyboard(active):
    if not active or not sys.stdin or not sys.stdin.isatty():
        yield None
        return
    if os.name == "nt":
        yield windows_key
        return
    if os.name != "posix":
        yield None
        return

    import termios
    import tty
    try:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        yield None
        return
    try:
        # cbreak 关闭回显及按行输入，保留 Ctrl+C 信号。
        tty.setcbreak(fd, termios.TCSANOW)
        yield posix_reader(fd)
    finally:
        # TCSAFLUSH 在恢复终端时一并丢弃尚未消费的按键。
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)


class Board:
    def __init__(self):
        self.monitor = False
        self.show_stats = common.session.stats
        self.shortcuts = False
        self.score = "等待虎扑比分"
        self.plays = []
        self.chat = deque(maxlen=300)
        self.status = {"虎扑":"连接中", "直播吧":"连接中"}
        self.previous = []
        self.dirty = True
        self.last_stats = None

    def handle_key(self, key):
        if key == " ":
            self.monitor = not self.monitor
        elif key == "s" and not self.monitor:
            self.show_stats = not self.show_stats
        else:
            return key == "q"
        self.dirty = True
        return False

    def monitor_rows(self):
        requests, size, hits = common.session.snapshot()
        return [
            (96, "DEV MONITOR"),
            (97, f"Requests    {requests:,}"),
            (97, f"Received    {common.format_size(size)}"),
            (97, f"304 hits    {hits:,}"),
            (90, ""),
            (37, "Stream A    " + self.status["虎扑"]),
            (37, "Stream B    " + self.status["直播吧"]),
            (90, ""),
            (93, "Space 切换   Q 退出"),
        ]

    def frame(self, cols, height):
        width = max(2, cols - 2)
        if self.monitor:
            rows = self.monitor_rows()
            if height <= len(rows):
                rows = [row for row in rows if row[1]]
            return [(color, next(wrap(line, width))) for color, line in rows[:max(1, height-1)]]
        count = 3 if height >= 17 else 1
        result = [(96, "NBA FISH   " + self.score)]
        for play in ([""] * count + self.plays)[-count:]:
            result.append((37, play))
        hint = "Space 切换  S 统计  Q 退出" if self.shortcuts else "Ctrl+C 退出"
        result.append((93, "  ".join(k+" "+v for k,v in self.status.items()) + "   " + hint))
        if self.show_stats:
            result.append((90, common.session.summary()))
        result.append((36, "─" * width))
        room = max(0, height - len(result) - 1)
        chat = deque()
        for msg in reversed(self.chat):
            if len(chat) >= room:
                break
            for line in reversed(msg.splitlines()):
                color = 96 if line.startswith("  @") else 93 if "↳" in line else 97 if line.startswith(" ") else 90
                tail = deque(wrap(line, width), maxlen=room - len(chat))
                chat.extendleft((color, part) for part in reversed(tail))
                if len(chat) >= room:
                    break
        result.extend(chat)
        return [(color, next(wrap(text, width))) for color,text in result[:max(1,height-1)]]

    def draw(self):
        size = shutil.get_terminal_size()
        if size != getattr(self, "size", None):
            self.size = size
            self.previous = []
            print("\033[2J", end="")
            self.dirty = True
        stats = common.session.snapshot() if self.monitor or self.show_stats else None
        if not self.dirty and stats == self.last_stats:
            return
        self.last_stats = stats
        self.dirty = False
        frame = self.frame(*size)
        changes = []
        for i in range(max(len(frame),len(self.previous))):
            color, line = frame[i] if i < len(frame) else (0,"")
            if i >= len(self.previous) or self.previous[i] != (color,line):
                changes.append(f"\033[{i+1};1H\033[2K\033[{color}m{line}\033[0m")
        if changes:
            print("".join(changes), end="", flush=True)
        self.previous = frame


def watch(args, latest, messages, render):
    updates = queue.Queue(maxsize=4)
    stop = threading.Event()
    cursor = None
    clock = GameClock()

    active = False

    def feed():
        nonlocal cursor, clock
        high = latest(args.id)
        common.check_live(high, cursor)
        start = max(0, high - args.last) if cursor is None else cursor
        pending = copy(clock)
        lines = (render(pending.annotate(row), args.mode)
                 for _, row in messages(args.id, start, high))
        visible = filter(None, lines)
        batch = deque(visible, maxlen=board.chat.maxlen) if active or args.once else list(visible)
        clock = pending
        cursor = max(start,high)
        return batch

    finished_marker = object()

    def publish(item):
        while not stop.is_set():
            try:
                updates.put(item, timeout=.2)
                return
            except queue.Full:
                continue

    def worker(name, read, interval):
        fatal = None
        try:
            delay = interval
            pace = common.Pace(name, interval)
            while not stop.is_set():
                try:
                    data = read()
                except common.WaitingForLive as exc:
                    delay = pace.waiting()
                    publish((name, None, exc))
                except common.UPDATE_ERRORS as exc:
                    delay = min(max(interval, 90), delay * 2)
                    publish((name, None, f"{type(exc).__name__}: {clean(exc)}"))
                else:
                    publish((name, data, None))
                    delay = pace.success()
                if args.once:
                    break
                wake = time.monotonic() + delay
                if common.session.ended.wait(delay):
                    stop.wait(common.session.remaining(max(0, wake - time.monotonic())))
                if not common.session.remaining(1):
                    break
        except Exception as exc:
            fatal = f"{type(exc).__name__}: {clean(exc)}"
        finally:
            publish((name, finished_marker, fatal))

    tiger = hupu.Feed(args.hupu_id, 3)
    board = Board()
    received = set()
    finished = set()
    failed = False
    failures = {}
    try:
        with screen(not args.once) as active, keyboard(active) as read_key:
            board.shortcuts = read_key is not None
            next_draw = 0
            for job in [("直播吧",feed,args.interval),("虎扑",lambda: panel(tiger),max(15,args.interval))]:
                threading.Thread(target=worker,args=job,daemon=True).start()
            while True:
                key = read_key() if board.shortcuts else ""
                if key and board.handle_key(key):
                    return
                if active and (key or time.monotonic() >= next_draw):
                    board.draw()
                    next_draw = time.monotonic() + .4
                try:
                    timeout = .08 if board.shortcuts else .4
                    name, data, error = updates.get(timeout=0 if key else timeout)
                except queue.Empty:
                    continue
                next_draw = 0
                board.dirty = True
                if data is finished_marker:
                    finished.add(name)
                    if error or name not in received:
                        failures[name] = error or "未收到数据，线程提前结束"
                        board.status[name] = "已停止 " + failures[name].split(":", 1)[0]
                        if not active:
                            print(f"[{name}] 已停止，{failures[name]}", file=sys.stderr)
                    if len(finished) == 2:
                        break
                    continue
                received.add(name)
                if not active:
                    common.session.report()
                if data is None:
                    failed = args.once
                    if isinstance(error, common.WaitingForLive):
                        board.status[name] = str(error)
                    else:
                        board.status[name] = "暂不可用" if args.once else "重试中"
                    if not active:
                        print(name,error,file=sys.stderr)
                else:
                    board.status[name] = time.strftime("%H:%M:%S")
                    if name == "虎扑":
                        board.score, board.plays = data
                        if not active and not args.once:
                            print("[虎扑]",board.score,flush=True)
                    else:
                        board.chat.extend(data)
                        if not active and not args.once and data:
                            print(*data,sep="\n",flush=True)
            if args.once:
                print("NBA FISH", board.score)
                print(*board.plays, *board.chat, sep="\n")
            if failed or failures:
                raise SystemExit(1)
    finally:
        stop.set()
        common.session.ended.set()
        if active:
            for name, reason in failures.items():
                print(f"[{name}] 已停止，{reason}", file=sys.stderr)
