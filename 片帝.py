# -*- coding: utf-8 -*-
# 懂片帝 - TVBox / 追剧影视 通用 Python 爬虫
# 站点：https://dongpian17.com
# 接口：/v1/* REST API（HMAC-SHA256 请求签名，换行分隔）
# 分类：大家都在看（全部/电影/剧集/短剧/动漫/综艺 × 日榜/周榜/月榜/总榜）
import sys
import json
import time
import hmac
import hashlib
import os
import gzip
import threading
import requests
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

# ↓↓↓ TVBox Python 插件必需：base 包在上一级目录，这一行不能删 ↓↓↓
sys.path.append('..')

try:
    from base.spider import Spider as BaseSpider
except Exception:
    BaseSpider = None

requests.packages.urllib3.disable_warnings()


# ===================== 弹幕（参考红果写法） =====================
# 官方弹幕链路（逆向自 danmaku-segment.worker + native-download-media-type）：
#   1. GET /v1/danmuku/episodes/{episodeId}/source -> {status:"ready", manifestUrl}
#   2. GET manifestUrl -> danmuku.manifest.v1 {segments:[{from_ms,to_ms,url,sha256}]}
#   3. GET segment.url（相对 manifest 文件路径，gzip）-> {items:[[ms,mode,color,size,text,sourceId]]}
# 壳侧与红果一致：本机 HTTP 出 B站XML / JSON，playerContent 挂 danmaku 字符串。
_DM_HOST_CACHE = {}          # danmaku key -> (ts, manifestUrl)
_DM_KEYS = {}                # 播放 token -> [候选弹幕 key]（episodeId 优先）
_DM_LOCK = threading.Lock()
_DM_TTL = 1800
_DM_WAIT = 18                # 弹幕路由最多等取数完成秒数（预取后多数是命中缓存秒回）
_DM_PUSH_LOCAL = False       # 默认关闭：实测 lvdou 壳认 playerContent.danmaku，
                             # 再推 9978 会触发它重载弹幕(走必败的云通道)把弹幕清掉
_DM_PUSHED = set()
_DM_HIT = {}                 # token -> 壳最近一次来取弹幕的时间戳（用于跳过重复推送）
_DM_HIT_GRACE = 60           # 壳取过弹幕后 N 秒内不再推 9978，避免触发重载把弹幕清掉
_DM_PORT = 0
_DM_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"


def _dm_remember_episode(token, episode_id):
    """登记一集的候选弹幕 key。

    官网弹幕按“集内容”加载（与播放来源无关），接口 key 是 episodeId；
    播放 token 有时命中、有时不命中（如谷雨第 5 集），两个都存，episodeId 优先。
    """
    token = str(token or "").strip()
    episode_id = str(episode_id or "").strip()
    if not token:
        return
    with _DM_LOCK:
        lst = _DM_KEYS.setdefault(token, [])
        for one in (episode_id, token):
            if one and one not in lst:
                lst.append(one)


def _dm_episode_of(token):
    with _DM_LOCK:
        lst = _DM_KEYS.get(str(token or ""))
        return lst[0] if lst else ""


def _dm_candidates(key):
    """按优先级返回该集所有可能的弹幕 key：episodeId → token → 反查到的 token。"""
    key = str(key or "").strip()
    out = []
    if not key:
        return out
    with _DM_LOCK:
        lst = list(_DM_KEYS.get(key) or [])
        reverse = []
        for tok, keys in _DM_KEYS.items():
            if key in keys and tok != key:
                reverse.append(tok)
    for one in lst + [key] + reverse:
        if one and one not in out:
            out.append(one)
    return out


def _dm_manifest_url(key):
    """查 source 拿 manifestUrl（带 TTL 缓存）；查不到返回空串。"""
    key = str(key or "").strip()
    if not key:
        return ""
    with _DM_LOCK:
        hit = _DM_HOST_CACHE.get(key)
    if hit and time.time() - hit[0] < _DM_TTL:
        return hit[1]
    src = _get_danmaku_source(key)
    mu = (src or {}).get("manifestUrl") or ""
    if mu:
        with _DM_LOCK:
            _DM_HOST_CACHE[key] = (time.time(), mu)
    return mu


def _dm_fetch(key):
    """拉一集弹幕：按候选 key 依次查 source → manifest → 全部分片。

    “有的播放来源有弹幕、有的没有”的根因就在这里：弹幕 key 有两个空间
    （播放 token / episodeId），覆盖不一致。逐个试，第一个有 manifest 的即用。
    """
    mu = ""
    for cand in _dm_candidates(key):
        mu = _dm_manifest_url(cand)
        if mu:
            break
    if not mu:
        return []
    # 2) manifest
    r = requests.get(mu, headers={"User-Agent": _DM_UA}, timeout=15, verify=False)
    r.raise_for_status()
    manifest = r.json()
    segments = manifest.get("segments") or []
    if not segments:
        return []
    # 3) 分片（相对 manifest 文件路径；并发拉）
    from urllib.parse import urljoin
    items = []
    def _load(seg):
        try:
            u = urljoin(mu, seg.get("url") or "")
            if not u:
                return []
            rr = requests.get(u, headers={"User-Agent": _DM_UA}, timeout=20, verify=False)
            if rr.status_code != 200:
                return []
            raw = rr.content
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            body = json.loads(raw.decode("utf-8"))
            out = []
            for it in body.get("items") or []:
                # [timeMs, mode, color, fontSize, text, sourceId?]
                if isinstance(it, (list, tuple)) and len(it) >= 5:
                    out.append({"ms": int(it[0] or 0), "mode": int(it[1] or 1),
                                "color": int(it[2] or 16777215) & 0xFFFFFF,
                                "size": int(it[3] or 25), "text": str(it[4] or "").strip()})
            return out
        except Exception:
            return []
    try:
        from concurrent.futures import ThreadPoolExecutor
        # 段数通常 5~20（每段 5 分钟），8 并发一轮拉完，冷启动 <3s
        with ThreadPoolExecutor(max_workers=12) as pool:
            for part in pool.map(_load, segments):
                items.extend(part)
    except Exception:
        for seg in segments:
            items.extend(_load(seg))
    # 去重 + 排序（同一时间戳同文本只留一条）
    seen = set()
    uniq = []
    for it in items:
        key = (it["ms"] // 500, it["text"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    uniq.sort(key=lambda x: x["ms"])
    return uniq


def _get_danmaku_source(episode_id):
    """GET /v1/danmuku/episodes/{id}/source，需要与其它 /v1 一致的签名头。"""
    try:
        path = "/v1/danmuku/episodes/{}/source".format(episode_id)
        # 走 Spider 的签名请求（无实例上下文时用全局兜底）
        if _DM_SPIDER_REF[0] is not None:
            return _DM_SPIDER_REF[0]._get(path, "") or {}
        return {}
    except Exception:
        return {}


_DM_SPIDER_REF = [None]      # Spider.init 后登记实例，供模块级取数用


# ---------- 弹幕缓存（红果式：取数线程 + 事件通知） ----------
_DM_ITEMS_CACHE = {}         # 播放 token -> (ts, items, ttl)
_DM_EVENTS = {}
_DM_EMPTY_TTL = 60           # 空结果只缓存 60s：网络抖动一次不能把整集弹幕锁死半小时
_DM_PREFETCH_MAX = 8         # 详情页预取前 N 集（够覆盖用户前几集选择，减轻带宽竞争）
_DM_PREFETCH_GIVEUP = 3      # 连续 N 集取不到就判定这剧没弹幕，提前收工


def _dm_cache_fresh(hit):
    if not hit:
        return False
    try:
        ts, items, ttl = hit
    except Exception:
        return False
    return (time.time() - ts) < ttl


def _dm_get(play_token, wait=0):
    """带缓存地取一集弹幕（缓存 key 用播放 token，内部自动挑可用的弹幕 key）。

    结果非空缓存 _DM_TTL（30 分钟），取不到只缓存 _DM_EMPTY_TTL（60 秒）——
    否则一次抖动就让这一集长时间没弹幕，表现为"换集有的有、有的没有"。
    """
    eid = str(play_token or "").strip()
    if not eid:
        return []
    with _DM_LOCK:
        hit = _DM_ITEMS_CACHE.get(eid)
        if _dm_cache_fresh(hit):
            return hit[1]
        ev = _DM_EVENTS.get(eid)
        need = ev is None or ev.is_set()
        if need:
            ev = threading.Event()
            _DM_EVENTS[eid] = ev
    if need:
        def _run():
            try:
                items = _dm_fetch(eid)
            except Exception:
                items = []
            ttl = _DM_TTL if items else _DM_EMPTY_TTL
            with _DM_LOCK:
                _DM_ITEMS_CACHE[eid] = (time.time(), items, ttl)
            ev.set()
        threading.Thread(target=_run, daemon=True).start()
    if wait > 0:
        try:
            ev.wait(wait)
        except Exception:
            pass
        with _DM_LOCK:
            hit = _DM_ITEMS_CACHE.get(eid)
            return hit[1] if hit else []
    return []


# ---------- B站 XML / JSON 输出（与红果同构） ----------
_DM_XML_CACHE = {}          # episodeId -> (ts, bytes)：2.6万条拼 XML 要 1s+，结果缓存后二次秒回


def _dm_xml_escape(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _dm_to_xml(items):
    body = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<i><chatserver>dongpiandi</chatserver><chatid>0</chatid><mission>0</mission>'
        '<maxlimit>99999</maxlimit><state>0</state><real_name>0</real_name><source>k-v</source>',
    ]
    for row in items or []:
        # mode: 1=滚动 4=底部 5=顶部（B站规范），红果固定 1；这里透传官方 mode
        mode = row.get("mode") or 1
        if mode not in (1, 4, 5):
            mode = 1
        body.append('<d p="%.2f,%d,25,%06X,0,0,0,0">%s</d>'
                    % (row["ms"] / 1000.0, mode, row.get("color", 0xFFFFFF),
                       _dm_xml_escape(row.get("text", ""))))
    body.append("</i>")
    return "".join(body).encode("utf-8")


_DM_MAX_ITEMS = 6000         # 单集弹幕上限：2.6 万条 XML 有 1.6MB，壳解析/渲染都吃力，
                             # 均匀采样到 6000 条（45分钟≈每分钟133条）观感不变、体积降 4 倍


def _dm_sample(items):
    """超过上限时按时间均匀采样，保留整片的时间分布。"""
    n = len(items)
    if n <= _DM_MAX_ITEMS:
        return items
    step = n / float(_DM_MAX_ITEMS)
    return [items[int(i * step)] for i in range(_DM_MAX_ITEMS)]


def _dm_xml_of(eid, items):
    """XML 结果缓存：取数完成后的第一跳转换也省掉。

    只有非空结果才缓存：空 XML 一旦被缓存 30 分钟，这一集就"永远"没弹幕了，
    这正是换集时有时无的另一个根源。
    """
    if not items:
        return _dm_to_xml(items)
    with _DM_LOCK:
        hit = _DM_XML_CACHE.get(eid)
        if hit and time.time() - hit[0] < _DM_TTL:
            return hit[1]
    data = _dm_to_xml(_dm_sample(items))
    with _DM_LOCK:
        if len(_DM_XML_CACHE) > 8:
            _DM_XML_CACHE.clear()
        _DM_XML_CACHE[eid] = (time.time(), data)
    return data


def _dm_to_json(items):
    rows = []
    for row in items or []:
        mode = row.get("mode") or 1
        if mode not in (1, 4, 5):
            mode = 1
        rows.append({"time": round(row["ms"] / 100) / 10.0, "type": mode,
                     "color": "%06X" % (row.get("color", 0xFFFFFF) & 0xFFFFFF),
                     "text": row.get("text", "")})
    return json.dumps({"code": 0, "data": rows}, ensure_ascii=False).encode("utf-8")


# ---------- 本机 HTTP 服务（/dpd_dm?ep=..&fmt=xml|json） ----------
class _DmHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return None

    def do_GET(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/dpd_dm"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        query = parse_qs(parsed.query)
        ep = (query.get("ep") or query.get("token") or [""])[0]
        fmt = ((query.get("fmt") or ["xml"])[0] or "xml").lower()
        if not ep:
            self._fail(400, b"missing ep")
            return
        # 直接用播放 token 取数；_dm_fetch 内部会按 episodeId→token 依次试 key
        try:
            _DM_HIT[ep] = time.time()   # 记下壳来取过弹幕，之后不再推 9978 免得触发重载
        except Exception:
            pass
        items = _dm_get(ep, wait=_DM_WAIT)
        if fmt == "json":
            data = _dm_to_json(items)
        else:
            data = _dm_xml_of(ep, items)   # XML 走结果缓存（2.6万条拼接 ~1s，二次秒回）
        self.send_response(200)
        self.send_header("Content-Type",
                         "application/json; charset=utf-8" if fmt == "json" else "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def _fail(self, code, msg):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(msg)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(msg)
        except OSError:
            pass


def _dm_start_server():
    """起本机弹幕服务（10040-10060 探测，避开红果的 10010-10030）。"""
    global _DM_PORT
    with _DM_LOCK:
        if _DM_PORT:
            return _DM_PORT
    for port in range(10040, 10061):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), _DmHandler)
        except OSError:
            continue
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with _DM_LOCK:
            _DM_PORT = port
        return port
    return 0


def _dm_push_local(url, ep):
    """老壳兜底：用壳的 127.0.0.1:9978/action 推一次弹幕地址。

    但必须防重复推送：这个壳（lvdou）收到 refresh 会清空现有弹幕后重新加载，
    而重载走的是它自己的云通道（必然失败），结果是弹幕显示一两秒就被清掉——
    这就是"弹幕出来 1 秒立马消失"的根因。壳已经自己来取过弹幕就绝不推。
    """
    if not _DM_PUSH_LOCAL or not url:
        return
    key = str(ep)
    with _DM_LOCK:
        if key in _DM_PUSHED:
            return
        _DM_PUSHED.add(key)

    def _run():
        try:
            time.sleep(2.5)
            # 壳已经取过弹幕 → 说明它认 playerContent.danmaku，绝不能推 9978
            if _DM_HIT.get(key, 0) > time.time() - _DM_HIT_GRACE:
                return
            from urllib.parse import quote as _q
            target = "http://127.0.0.1:9978/action?do=refresh&type=danmaku&path=" + _q(url, safe="")
            requests.get(target, timeout=3)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


if BaseSpider is None:
    class BaseSpider(object):
        def __init__(self):
            self.extend = ''

        def init(self, extend=""):
            pass

        def getName(self):
            return ""

        def isVideoFormat(self, url):
            return False

        def manualVideoCheck(self):
            return False

        def destroy(self):
            pass

        def localProxy(self, param):
            return None

        def fetch(self, url, params=None, headers=None, cookies=None,
                  timeout=15, verify=False, encoding="utf-8", **kwargs):
            resp = requests.get(url, params=params, headers=headers,
                                cookies=cookies, timeout=timeout,
                                verify=verify, **kwargs)
            resp.encoding = encoding
            return resp


class Spider(BaseSpider):

    # 请求签名密钥（硬编码于前端 movie-card-runtime，HMAC-SHA256，消息为 方法\n路径+查询\n时间戳\n随机数）
    SIGN_KEY = "8b9a908a05eac640e1ee06f52acaa741bfe4ba9e004eeffdbeb635e532e06666"

    # 分类映射：tab名 → kind 参数
    KINDS = [
        ("all", "综合"),
        ("movie", "电影"),
        ("series", "剧集"),
        ("short_drama", "短剧"),
        ("anime", "动漫"),
        ("variety", "综艺"),
    ]

    # 榜单映射
    WINDOWS = [
        ("day", "日榜"),
        ("week", "周榜"),
        ("month", "月榜"),
        ("total", "总榜"),
    ]

    def __init__(self):
        try:
            super().__init__()
        except Exception:
            pass
        self.host = "https://dongpian17.com"
        self.name = "懂片帝"
        self.ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
        self.session = requests.Session()
        self.account = ""
        self.password = ""
        self.cookie_str = ""
        self._logged_in = False
        self._block_list = list(self.BLOCK_LINES)

    def init(self, extend=""):
        try:
            super().init(extend)
        except Exception:
            pass
        try:
            if not extend:
                extend = getattr(self, 'extend', '')
            if isinstance(extend, str):
                try:
                    ext = json.loads(extend) if extend.strip() else {}
                except Exception:
                    ext = {}
            elif isinstance(extend, dict):
                ext = extend
            else:
                ext = {}
            self.host = ext.get("host", self.host).rstrip("/")
            self.name = ext.get("name", self.name)
            self.ua = ext.get("ua", self.ua)
            # 账号配置：官方线路需登录播放，支持 account/password 或直接给 cookie
            self.account = ext.get("account", self.account)
            self.password = ext.get("password", self.password)
            self.cookie_str = ext.get("cookie", self.cookie_str)
            bl = ext.get("block_lines")
            if isinstance(bl, str):
                bl = [x.strip() for x in bl.replace("|", ",").split(",") if x.strip()]
            if isinstance(bl, list):
                self._block_list = [str(x) for x in bl if str(x).strip()]
            else:
                self._block_list = list(self.BLOCK_LINES)
            if self.cookie_str:
                self._apply_cookie(self.cookie_str)
                self._logged_in = True
            _DM_SPIDER_REF[0] = self   # 弹幕取数要用实例的签名请求
            print("懂片帝 init: host={}, name={}".format(self.host, self.name))
        except Exception as e:
            print("懂片帝 init error: {}".format(e))

    # ================= 登录会话 =================

    # 默认屏蔽的线路（站点侧 404 playback_line_unavailable，选了必卡）
    BLOCK_LINES = ["官方R"]

    def _blocked(self, ln):
        try:
            lbl = str(ln.get("label") or ln.get("play_from") or "")
        except Exception:
            return False
        for b in self._block_list:
            if b and b in lbl:
                return True
        return False

    def _apply_cookie(self, cookie_str):
        try:
            for kv in cookie_str.split(";"):
                kv = kv.strip()
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    self.session.cookies.set(k.strip(), v.strip())
        except Exception as e:
            print("懂片帝 apply cookie error: {}".format(e))

    def _login(self):
        """账号密码登录，成功后会话cookie保存在 session 中"""
        if not self.account or not self.password:
            return False
        try:
            path = "/v1/users/password/login"
            headers = self._headers("POST", path, "")
            headers["Content-Type"] = "application/json"
            resp = self.session.post(self.host + path, headers=headers,
                                     json={"account": self.account, "password": self.password},
                                     timeout=15, verify=False)
            data = json.loads(resp.text)
            if resp.status_code == 200 and not data.get("error"):
                self._logged_in = True
                print("懂片帝 login ok: {}".format(self.account))
                return True
            print("懂片帝 login fail: {}".format(resp.text[:200]))
        except Exception as e:
            print("懂片帝 login error: {}".format(e))
        return False

    def _anonymous_login(self):
        """注册匿名(游客)会话：POST /v1/users/anonymous，服务端种 ai_movie_session cookie。
        官方线路按游客账号配额计费，有游客会话即可免登录播放。"""
        try:
            import uuid
            path = "/v1/users/anonymous"
            headers = self._headers("POST", path, "")
            headers["Content-Type"] = "application/json"
            anon_id = "web_{}".format(uuid.uuid4())
            resp = self.session.post(self.host + path, headers=headers,
                                     json={"anonymous_id": anon_id},
                                     timeout=15, verify=False)
            if resp.status_code in (200, 201):
                self._logged_in = True
                print("懂片帝 anonymous session ok: {}".format(anon_id))
                return True
            print("懂片帝 anonymous fail: {} {}".format(resp.status_code, resp.text[:200]))
        except Exception as e:
            print("懂片帝 anonymous error: {}".format(e))
        return False

    def _ensure_login(self):
        if self._logged_in:
            return True
        # 优先账号密码登录（配额更高），否则注册匿名游客会话
        if self.account and self.password:
            return self._login()
        return self._anonymous_login()

    # ================= 签名请求 =================

    def _headers(self, method, path, search):
        ts = str(int(time.time() * 1000))
        nonce = os.urandom(16).hex()
        msg = "{}\n{}{}\n{}\n{}".format(method, path, search, ts, nonce)
        sign = hmac.new(self.SIGN_KEY.encode(), msg.encode(), hashlib.sha256).hexdigest()
        return {
            "User-Agent": self.ua,
            "Accept": "application/json",
            "x-ai-movie-client-name": "movie-search-frontend",
            "x-ai-movie-client-version": "1.0.0",
            "x-ai-movie-build-version": "dongpiandi-v2026.10.04.1-episode-resume-efd9a7f2e87e-web",
            "x-ai-movie-protocol-version": "2026-07-05.library-v2.playback-v1",
            "x-ai-movie-timestamp": ts,
            "x-ai-movie-nonce": nonce,
            "x-ai-movie-signature": sign,
        }

    def _get(self, path, search="", timeout=15):
        try:
            resp = self.session.get(self.host + path + search,
                                    headers=self._headers("GET", path, search),
                                    timeout=timeout, verify=False)
            return json.loads(resp.text)
        except Exception as e:
            print("懂片帝 _get error {}: {}".format(path, e))
            return {}

    def _post(self, path, search, body, timeout=15):
        try:
            headers = self._headers("POST", path, search)
            headers["Content-Type"] = "application/json"
            resp = self.session.post(self.host + path + search, headers=headers,
                                     json=body, timeout=timeout, verify=False)
            return json.loads(resp.text)
        except Exception as e:
            print("懂片帝 _post error {}: {}".format(path, e))
            return {}

    def _resolve_line(self, ticket, retried=False):
        """resolve-line 二次解析（结果短缓存），遇登录要求时自动登录重试一次"""
        ticket = str(ticket or "")
        with _DM_LOCK:
            hit = self._LINE_CACHE.get(ticket)
        if hit and time.time() - hit[0] < self._LINE_TTL:
            return hit[1]
        d2 = self._post("/v1/playback/resolve-line", "?view=compact", {"ticket": ticket}, timeout=8)
        if d2.get("code") == "playback_user_session_required" and not retried:
            if self._ensure_login():
                d2 = self._post("/v1/playback/resolve-line", "?view=compact", {"ticket": ticket}, timeout=8)
        line = d2.get("line", {}) or {}
        if line.get("url"):
            with _DM_LOCK:
                if len(self._LINE_CACHE) > 300:
                    self._LINE_CACHE.clear()
                self._LINE_CACHE[ticket] = (time.time(), line)
        return line

    # ================= TVBox 接口 =================

    def homeContent(self, filter):
        classes = []
        for tid, tname in self.KINDS:
            classes.append({"type_id": tid, "type_name": tname})

        filters = {}
        if filter:
            window_values = [{"n": n, "v": v} for v, n in self.WINDOWS]
            for tid, _ in self.KINDS:
                filters[tid] = [{
                    "key": "window",
                    "name": "榜单",
                    "value": window_values,
                }]
        return {"class": classes, "filters": filters}

    def homeVideoContent(self):
        # 首页推荐：大家都在看（日榜快照）
        data = self._get("/v1/feed/home", "?scope=public&mode=preview&sections=3&cards=12")
        videos = []
        for sec in data.get("sections", []):
            if sec.get("id") == "feed_sec_everyone_watching" or sec.get("type") == "trend":
                for card in sec.get("cards", []):
                    videos.append(self._parse_card(card))
                break
        if not videos:
            for sec in data.get("sections", []):
                for card in sec.get("cards", []):
                    videos.append(self._parse_card(card))
                if videos:
                    break
        return {"list": videos}

    def categoryContent(self, tid, pg, filter, extend):
        # extend 有的壳传 dict、有的传 JSON 字符串，统一成 dict 再取
        ext = {}
        if isinstance(extend, dict):
            ext = extend
        elif isinstance(extend, str) and extend.strip().startswith("{"):
            try:
                ext = json.loads(extend)
            except Exception:
                ext = {}
        elif isinstance(filter, dict):
            ext = filter
        window = ext.get("window") or "day"

        try:
            page = max(1, int(pg))
        except Exception:
            page = 1
        search = "?sort=trending&window={}&page={}&limit=20".format(window, page)
        if tid and tid != "all":
            search += "&kind=" + tid

        data = self._get("/v1/browse/catalog", search)

        videos = []
        for card in data.get("cards", []):
            videos.append(self._parse_card(card))

        pagination = data.get("pagination", {}) or {}
        has_more = bool(pagination.get("has_more"))
        pagecount = page + 1 if has_more else page

        return {
            "page": page,
            "pagecount": pagecount,
            "limit": 20,
            "total": pagecount * 20,
            "list": videos,
        }

    def detailContent(self, ids):
        # 空 ids / 非列表都要扛住（部分壳偶尔传空，崩了整页就白屏）
        if isinstance(ids, (list, tuple)):
            vid = str(ids[0]) if ids else ""
        else:
            vid = str(ids or "")
        if not vid:
            return {"list": []}
        data = self._get("/v1/catalog/" + vid)
        card = data.get("card", data) if isinstance(data, dict) else {}

        episodes = card.get("episodes") or []
        # 详情内嵌剧集不全时，走剧集分页接口补齐
        episode_count = card.get("episode_count") or len(episodes)
        if episode_count > len(episodes):
            episodes = self._fetch_all_episodes(vid, episodes)

        play_urls = []
        for ep in episodes:
            title = ep.get("title") or ep.get("display_name") or "第{}集".format(ep.get("number", ""))
            token = ep.get("token", "")
            if token:
                play_urls.append("{}${}".format(title, token))
                # 弹幕映射：token -> episodeId（playerContent 只拿得到 token）
                _dm_remember_episode(token, ep.get("id") or ep.get("episode_id") or "")

        vod = self._parse_card(card)
        vod["vod_id"] = vid

        # 用第1集 token 拉取线路列表，把官方线路写到播放来源，可切换播放
        lines = []
        if episodes:
            first_token = episodes[0].get("token", "")
            if first_token:
                rdata = self._get("/v1/playback/resolve/" + first_token, "?view=compact")
                lines = rdata.get("line_options", []) or []
        # 只保留官方线路，屏蔽普通资源站线路与已失效线路
        all_lines = list(lines)
        lines = [ln for ln in all_lines if self._is_official_line(ln) and not self._blocked(ln)]
        if not lines:  # 官方线路全被屏蔽时，退回可用线路，避免整部剧不可播
            lines = [ln for ln in all_lines if not self._blocked(ln)]
        # 4K线路排到最前面（稳定排序，其余保持接口返回顺序）
        lines.sort(key=lambda ln: 0 if "4K" in (ln.get("label") or "").upper() else 1)

        if lines and play_urls:
            froms = []
            urls_per_line = []
            used_names = {}
            for ln in lines:
                line_id = ln.get("id", "")
                if not line_id:
                    continue
                label = ln.get("label") or ln.get("play_from") or ln.get("provider_id") or "线路"
                label = self._short_line_name(label)
                # 同名线路去重（加序号）
                if label in used_names:
                    used_names[label] += 1
                    label = "{}{}".format(label, used_names[label])
                else:
                    used_names[label] = 1
                froms.append(label)
                eps_urls = []
                for pu in play_urls:
                    title, token = pu.split("$", 1)
                    eps_urls.append("{}${}@@{}".format(title, token, line_id))
                urls_per_line.append("#".join(eps_urls))
            if froms:
                vod["vod_play_from"] = "$$$".join(froms)
                vod["vod_play_url"] = "$$$".join(urls_per_line)
            else:
                vod["vod_play_from"] = self.name
                vod["vod_play_url"] = "#".join(play_urls)
        else:
            vod["vod_play_from"] = self.name
            vod["vod_play_url"] = "#".join(play_urls)
        # 预取全剧弹幕：用户进详情页到真正点集有几秒，后台把每集弹幕都拉好，
        # 之后切任何一集都是缓存命中——根治"换集有的出有的不出"。
        try:
            self._dm_prefetch([ep.get("token") for ep in episodes if ep.get("token")])
        except Exception:
            pass
        return {"list": [vod]}

    def _dm_prefetch(self, tokens):
        """后台预取整剧弹幕（顺序拉，别把带宽和上游压满）。

        只预取前 _DM_PREFETCH_MAX 集：长剧动辄上百集，全预取要十几分钟且大概率
        没人点到后面；连续 _DM_PREFETCH_GIVEUP 集取不到就提前收工（这剧多半没弹幕）。
        """
        tokens = [str(t) for t in (tokens or []) if t][:_DM_PREFETCH_MAX]
        if not tokens:
            return

        def _run():
            empty_streak = 0
            for tok in tokens:
                try:
                    # 让路：用户正在播放（最近有弹幕请求）时放慢预取，别抢带宽拖慢起播
                    with _DM_LOCK:
                        busy = any(t > time.time() - 8 for t in _DM_HIT.values())
                    if busy:
                        time.sleep(3.0)
                    with _DM_LOCK:
                        hit = _DM_ITEMS_CACHE.get(tok)
                    if _dm_cache_fresh(hit):
                        empty_streak = 0 if hit[1] else empty_streak + 1
                        if empty_streak >= _DM_PREFETCH_GIVEUP:
                            break
                        continue
                    items = _dm_get(tok, wait=_DM_WAIT)
                    empty_streak = 0 if items else empty_streak + 1
                    if empty_streak >= _DM_PREFETCH_GIVEUP:
                        break
                except Exception:
                    empty_streak += 1
                    if empty_streak >= _DM_PREFETCH_GIVEUP:
                        break
                time.sleep(0.2)
        try:
            threading.Thread(target=_run, daemon=True).start()
        except Exception:
            pass

    def searchContent(self, key, quick, pg="1"):
        """标准三参签名（部分壳会传 pg，少一个参数会 TypeError）。"""
        try:
            from urllib.parse import quote
            q = quote(key)
        except Exception:
            q = key
        try:
            page = max(1, int(pg))
        except Exception:
            page = 1
        data = self._get("/v1/browse/catalog", "?q={}&page={}&limit=20".format(q, page))
        videos = []
        for card in data.get("cards", []):
            videos.append(self._parse_card(card))
        return {"list": videos}

    # 解析结果短缓存：切线路/重播同一集时直接复用，省掉一次 resolve 往返
    _RESOLVE_CACHE = {}       # token -> (ts, data)
    _RESOLVE_TTL = 120
    _LINE_CACHE = {}          # ticket -> (ts, line)
    _LINE_TTL = 300

    def playerContent(self, flag, id, vipFlags):
        token = id
        line_id = ""
        # 详情页写入的格式：token@@线路ID（用于切换播放来源）
        if "@@" in id:
            token, line_id = id.split("@@", 1)

        # resolve 结果缓存：切线路/重播同一集时省掉一次往返（解析优先提速）
        data = None
        with _DM_LOCK:
            hit = self._RESOLVE_CACHE.get(token)
        if hit and time.time() - hit[0] < self._RESOLVE_TTL:
            data = hit[1]
        if not data:
            # 解析优先：resolve 单独用短超时，站点抖动时快速失败好过让用户干等
            data = self._get("/v1/playback/resolve/" + token, "?view=compact", timeout=8)
            if isinstance(data, dict) and data.get("line_options"):
                with _DM_LOCK:
                    if len(self._RESOLVE_CACHE) > 200:
                        self._RESOLVE_CACHE.clear()
                    self._RESOLVE_CACHE[token] = (time.time(), data)
        lines = (data or {}).get("line_options", []) or []
        # 弹幕 key 自行补全：resolve 响应自带 current_episode（含 episodeId 与 token），
        # 不依赖 detailContent 先跑（详情页网络抖动/壳缓存都会让映射缺席）。
        try:
            ce = data.get("current_episode") or {}
            if isinstance(ce, dict):
                _dm_remember_episode(token, ce.get("id") or ce.get("episode_id") or "")
                if ce.get("token"):
                    _dm_remember_episode(str(ce.get("token")), ce.get("id") or "")
        except Exception:
            pass

        play_url = ""
        url_kind = ""

        # 指定线路：按 line_id（或 flag 匹配 label）精确选中
        target = None
        if line_id:
            for ln in lines:
                if ln.get("id") == line_id:
                    target = ln
                    break
        if target is None and flag and flag != self.name:
            for ln in lines:
                if (ln.get("label") or "") == flag or (ln.get("play_from") or "") == flag \
                        or self._short_line_name(ln.get("label") or "") == flag:
                    target = ln
                    break

        if target is not None and self._blocked(target):
            print("懂片帝 跳过已失效线路: {}".format(target.get("label")))
            target = None
        if target is not None:
            if target.get("url_kind") == "m3u8" and not target.get("resolve_required") and target.get("url"):
                play_url = target["url"]
                url_kind = "m3u8"
            else:
                ticket = (target.get("url") or "").replace("resolve://", "")
                if ticket:
                    line = self._resolve_line(ticket)
                    if line.get("url"):
                        play_url = line["url"]
                        url_kind = line.get("url_kind", "")

        # 回退候选：官方线路优先，全部失败才轮到普通线路（保证能播）；黑名单线路一律跳过
        official_lines = [ln for ln in lines if self._is_official_line(ln) and not self._blocked(ln)]
        fallback_lines = official_lines + [ln for ln in lines if ln not in official_lines]

        # 未指定线路或指定线路失败：先试官方线路 resolve-line 二次解析
        if not play_url:
            candidates = [ln for ln in fallback_lines if ln.get("selected")] or fallback_lines
            for ln in candidates:
                ticket = (ln.get("url") or "").replace("resolve://", "")
                if not ticket:
                    continue
                line = self._resolve_line(ticket)
                if line.get("url"):
                    play_url = line["url"]
                    url_kind = line.get("url_kind", "")
                    break

        # 最后兜底：免解析的 m3u8 直链线路（普通线路，按返回顺序）
        if not play_url:
            for ln in fallback_lines:
                if ln.get("url_kind") == "m3u8" and not ln.get("resolve_required") and ln.get("url"):
                    play_url = ln["url"]
                    url_kind = "m3u8"
                    break

        result = {
            "parse": 0,
            "playUrl": "",
            "url": play_url,
            "header": {"User-Agent": self.ua},
        }
        if not play_url:
            # 所有线路都没解析出地址：不能交空 url（壳的 Url.replace 会对空列表取 [0]
            # 直接 IndexOutOfBounds 崩掉）。交站点首页 + parse=1，让壳去嗅探/提示。
            result["url"] = self.host + "/"
            result["parse"] = 1
        # 弹幕：只挂地址，零等待，绝不拖慢解析
        try:
            result.update(self._dm_payload_only(token))
        except Exception:
            pass
        return result

    def _dm_payload_only(self, token):
        """只挂弹幕地址，绝不阻塞解析。

        解析优先级最高：缓存热就顺带挂上，缓存冷就纯后台预热，playerContent
        立刻返回。壳拿到播放地址后还要缓冲视频(1~3s)，这段时间弹幕在后台拉；
        播放器真正来 GET /dpd_dm 时由 handler 侧等待兜底。
        """
        token = str(token or "").strip()
        if not token:
            return {}
        port = _dm_start_server()
        if not port:
            return {}
        url = "http://127.0.0.1:%d/dpd_dm?ep=%s&fmt=xml" % (port, quote(token, safe=""))
        try:
            _DM_HIT[token] = time.time()   # 标记播放中：预取线程据此让路
        except Exception:
            pass

        # 纯后台预热，零等待
        def _warm():
            try:
                _dm_get(token, wait=0)
            except Exception:
                pass
        try:
            threading.Thread(target=_warm, daemon=True).start()
        except Exception:
            pass
        return {"danmaku": url}

    # ↓↓↓ TVBox 框架 base.spider 抽象方法必须实现，缺失会导致实例化失败 ↓↓↓
    def getName(self):
        return self.name

    def localProxy(self, param):
        pass

    def isVideoFormat(self, url):
        u = str(url or "").lower()
        return (".mp4" in u) or (".m3u8" in u) or ("video" in u)

    def manualVideoCheck(self):
        return False

    def destroy(self):
        pass

    # ================= 工具方法 =================

    def _short_line_name(self, label):
        """线路显示名简化：'1080P-官方Z · 普通话' -> '官方Z'；
        含4K的保留4K前缀以区分（'4K海外-官方C' -> '4K官方C'）；其他原样返回"""
        if "官方" in label:
            base = label.split("·")[0].strip()
            for seg in reversed(base.split("-")):
                if "官方" in seg:
                    name = seg.strip()
                    if "4K" in base.upper() and not name.upper().startswith("4K"):
                        name = "4K" + name
                    return name
        return label

    def _is_official_line(self, ln):
        """官方线路：label含"官方"，或 provider_id 为 official-*/bytevod-*"""
        label = ln.get("label") or ""
        provider = (ln.get("provider_id") or "").lower()
        if "官方" in label:
            return True
        if provider.startswith("official") or provider.startswith("bytevod"):
            return True
        return False

    def _fetch_all_episodes(self, vid, inline_eps):
        episodes = list(inline_eps)
        try:
            offset = len(episodes)
            while True:
                data = self._get("/v1/catalog/{}/episodes".format(vid),
                                 "?limit=48&offset={}".format(offset))
                eps = data.get("episodes", []) or []
                if not eps:
                    break
                episodes.extend(eps)
                page_info = data.get("episode_pagination", {}) or {}
                if not page_info.get("has_more"):
                    break
                offset += len(eps)
        except Exception as e:
            print("懂片帝 fetch episodes error: {}".format(e))
        return episodes

    def _parse_card(self, card):
        remarks = card.get("remarks", "") or ""
        heat = card.get("heat_value")
        return {
            "vod_id": str(card.get("id", "")),
            "vod_name": card.get("title", "") or card.get("normalized_title", ""),
            "vod_pic": card.get("poster_url", "") or card.get("backdrop_url", ""),
            "vod_remarks": remarks,
            "vod_year": str(card.get("year", "") or ""),
            "vod_area": card.get("area", "") or "",
            "vod_director": "、".join(card.get("directors", []) or []),
            "vod_actor": "、".join(card.get("actors", []) or []),
            "vod_content": card.get("content", "") or card.get("description", "") or card.get("blurb", ""),
        }
