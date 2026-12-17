import gzip
import zlib
import threading
from collections import OrderedDict
from urllib.error import HTTPError
import html
import re
import ssl
import time
import sys
from http.client import HTTPException, IncompleteRead, RemoteDisconnected
from urllib.request import (Request, ProxyHandler, HTTPSHandler, build_opener,
                            getproxies)

direct = False
tls12 = False


def format_size(size):
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB"):
        size /= 1024
        if size < 1024 or unit == "GiB":
            return f"{size:.2f} {unit}"


class Session:
    def __init__(self, grace=300, stats=False, fixed=False):
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.requests = self.size = self.hits = 0
        self.grace, self.stats, self.fixed = grace, stats, fixed
        self.ended = threading.Event()
        self.deadline = None
        self.progress = {}

    def observe(self, source, number, ended):
        with self.lock:
            self.progress[source] = max(number, self.progress.get(source, 0))
            if ended and self.grace >= 0 and self.deadline is None:
                self.deadline = time.monotonic() + self.grace
                self.ended.set()

    def remaining(self, delay):
        with self.lock:
            if self.deadline is None:
                return delay
            return max(0, min(delay, self.deadline - time.monotonic()))

    def snapshot(self):
        with self.lock:
            return self.requests, self.size, self.hits

    def summary(self):
        requests, size, hits = self.snapshot()
        return f"请求 {requests} 次  下载 {format_size(size)}  304 命中 {hits} 次"

    def report(self):
        if self.stats:
            print(self.summary(), file=sys.stderr, flush=True)


session = Session()


class WaitingForLive(ValueError):
    def __init__(self):
        super().__init__("等待开播")


def check_live(high, cursor):
    if high <= 0:
        if cursor is None:
            raise WaitingForLive()
        raise ValueError("直播吧消息编号异常")


class Pace:
    def __init__(self, source, base):
        self.source, self.base = source, base
        self.last = None
        self.idle = 0

    def waiting(self):
        return max(15, self.base)

    def success(self):
        current = session.progress.get(self.source)
        self.idle = self.idle + 1 if current == self.last else 0
        self.last = current
        return self.base * (1 if session.fixed else 2 ** min(2, self.idle // 3))


def read(url):
    context = ssl.create_default_context()
    context.set_alpn_protocols(["http/1.1"])
    if tls12:
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
    proxy = ProxyHandler({}) if direct else ProxyHandler()
    opener = build_opener(proxy, HTTPSHandler(context=context))
    headers = {"User-Agent": "NBA-Text-CLI/2.0"}
    if "/max_sid/" not in url:
        headers["Accept-Encoding"] = "gzip"
    with session.lock:
        cached = session.cache.get(url)
        session.requests += 1
    if cached:
        headers.update(cached[0])
    try:
        response = opener.open(Request(url, headers=headers), timeout=10)
    except HTTPError as exc:
        with exc:
            if exc.code != 304 or not cached:
                raise
            with session.lock:
                session.hits += 1
            return cached[1]
    with response:
        try:
            raw = response.read()
        except IncompleteRead as exc:
            with session.lock:
                session.size += len(exc.partial)
            raise
        with session.lock:
            session.size += len(raw)
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
                raise ValueError("压缩数据不完整") from exc
        body = raw.decode("utf-8-sig")
        validators = {key: response.headers[name] for name, key in
                      (("ETag", "If-None-Match"), ("Last-Modified", "If-Modified-Since"))
                      if response.headers.get(name)}
        with session.lock:
            session.cache.pop(url, None)
            if (validators and len(raw) <= 512 * 1024
                    and "no-store" not in response.headers.get("Cache-Control", "").lower()):
                session.cache[url] = validators, body
                if len(session.cache) > 4:
                    session.cache.popitem(last=False)
        return body


UPDATE_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError)


def fetch(url):
    for attempt in range(2):
        try:
            return read(url)
        except (OSError, IncompleteRead) as exc:
            reason = getattr(exc, "reason", exc)
            if not isinstance(reason, (ssl.SSLEOFError, ConnectionResetError,
                                       RemoteDisconnected, IncompleteRead)):
                raise
            if attempt or session.remaining(0.6) < 0.6:
                raise OSError("连接连续两次提前中断，请运行 python nbafish.py --doctor") from exc
            time.sleep(0.6)
        except HTTPException as exc:
            # 单源、赛程和配对入口统一沿用现有的网络失败处理。
            raise OSError(f"{type(exc).__name__}: {clean(exc)}") from exc


def doctor():
    print("Python", sys.version.split()[0], ssl.OPENSSL_VERSION)
    print("检测到 HTTPS 代理配置" if getproxies().get("https") else "未检测到 HTTPS 代理配置")
    print("禁用 urllib 代理" if direct else "系统默认网络", "TLS 1.2" if tls12 else "TLS 自动")
    failed = False
    for url in ("https://www.zhibo8.com/", "https://nba.hupu.com/games",
                "https://dingshi4pc.qiumibao.com/livetext/data/cache/max_sid/2144047/0.htm",
                "https://nba.hupu.com/games/playbyplay/169223"):
        try:
            print(url, "HTTPS 成功", len(read(url)), "字符")
        except (OSError, HTTPException, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            print(url, type(reason).__name__, getattr(reason, "reason", ""),
                  getattr(exc, "code", ""))
            failed = True
    return int(failed)


def clean(value):
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text).split())


