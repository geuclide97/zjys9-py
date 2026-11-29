# -*- coding: utf-8 -*-
"""看客 4.0 → TVBox / 影视仓 / 影视猫 Python 源（单文件，纯标准库）

━━ 上一版错在哪（关键）
  看客的 /api.php/localhost/vod/ **返回的不是 JSON，是 hex 编码的 RC4 密文**。
  我当成 JSON 解析 → 拿到空 → 分类回退成内置表、列表全空，就是你看到的「有目录没数据」。
  RC4 密钥 = 520720ygq（取自同平台服务的 ?action=rc4key，实测能解开全部列表/详情响应）。
  详情接口还不稳定：有时明文 JSON、有时 hex，两种都要处理。

━━ 接口（实测）
  列表  {host}/api.php/localhost/vod/?ac=list&class=tvplay&page=1&tt=<时间戳>
  详情  {host}/api.php/localhost/vod/?ac=detail&ids=631969&tt=<时间戳>
  搜索  {host}/api.php/localhost/vod/?ac=list&wd=关键词&page=1&tt=<时间戳>
  筛选项 {host}/api.php/localhost/vod/?&ac=flitter

  列表字段 title / pic / state / nextlink(?ac=detail&ids=xxx)
  详情字段 id / title / img_url / trunk / intro / actor / director / area / pubtime
          videolist{线路: [{title, url(hex)}]} / player(hex → 线路排序+中文线路名)

━━ ext
  {"host":"http://43.248.128.215:1122"}                              指定节点
  {"hosts":["http://a","http://b"], "rc4key":"520720ygq"}             多节点
  {"resolver":"http://你的php/resolve.php"}                           播放地址还原（可选）
  ""                                                                 用内置节点

  自检：python3 看客.py --test [host]
"""

import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from base.spider import Spider as _BaseSpider
except Exception:
    _BaseSpider = object

UA = "okhttp/4.12.0"

DEFAULT_HOSTS = [
    "http://43.248.128.215:1122",
    "http://43.248.117.149:1122",
    "http://43.248.117.148:1122",
]
DEFAULT_RC4 = "520720ygq"
# 播放地址还原端口（hex → 真实 m3u8），可换成你自己的 php
DEFAULT_RESOLVER = "http://43.249.195.224:8866/asdasd/smpy/kksm/kksm_server.php?action=decrypt_play"

CLASSES = [
    {"type_name": "电视剧", "type_id": "tvplay"},
    {"type_name": "电影", "type_id": "movie"},
    {"type_name": "综艺", "type_id": "tvshow"},
    {"type_name": "动漫", "type_id": "comic"},
    {"type_name": "海外剧", "type_id": "oumeiju"},
    {"type_name": "4K", "type_id": "hanguoju"},
    {"type_name": "少儿", "type_id": "movie_4k"},
    {"type_name": "短剧", "type_id": "movie_ZB"},
]

TID_ALIAS = {"1": "tvplay", "2": "movie", "3": "tvshow", "4": "comic",
             "5": "oumeiju", "6": "hanguoju", "7": "movie_4k", "8": "movie_ZB"}

LINE_NAMES = {"co": "咖啡", "ffm3u8": "非凡", "xigua": "西瓜", "qq": "腾讯"}
SORTS = [{"n": "综合", "v": ""}, {"n": "最近更新", "v": "updatedesc"},
         {"n": "热度优先", "v": "Hotdesc"}, {"n": "评分最高", "v": "scoredesc"}]

_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE

HEX_RE = re.compile(r"^[0-9a-fA-F]{32,}$")


def log(*a):
    try:
        sys.stderr.write("[kanke] " + " ".join(str(x)[:300] for x in a) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def rc4(key, data):
    k = key.encode() if isinstance(key, str) else key
    S = list(range(256))
    j = 0
    for i in range(256):
        j = (j + S[i] + k[i % len(k)]) % 256
        S[i], S[j] = S[j], S[i]
    i = j = 0
    out = bytearray()
    for ch in data:
        i = (i + 1) % 256
        j = (j + S[i]) % 256
        S[i], S[j] = S[j], S[i]
        out.append(ch ^ S[(S[i] + S[j]) % 256])
    return bytes(out)


def http_text(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
        return r.read().decode("utf-8", "ignore").strip()


def maybe_decrypt(txt, key):
    if not txt:
        return None
    if HEX_RE.match(txt):
        try:
            txt = rc4(key, bytes.fromhex(txt)).decode("utf-8", "ignore")
        except Exception as e:
            log("解密失败", e)
            return None
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"[\[{][\s\S]*[\]}]", txt)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None


class Spider(_BaseSpider):
    def __init__(self):
        try:
            super(Spider, self).__init__()
        except Exception:
            pass
        self.ext = {}
        self.host = ""
        self.host_ts = 0
        self.hosts = []
        self.rc4key = DEFAULT_RC4
        self.resolver = ""

    # -------------------------------------------------------------- 基础
    def getName(self):
        return "看客"

    def isVideoFormat(self, url):
        return False

    def manualVideoCheck(self):
        return False

    def destroy(self):
        pass

    def init(self, extend=""):
        self.ext = {}
        try:
            if isinstance(extend, dict):
                self.ext = extend
            elif isinstance(extend, str) and extend.strip().startswith("{"):
                self.ext = json.loads(extend)
        except Exception:
            self.ext = {}
        self.rc4key = str(self.ext.get("rc4key") or DEFAULT_RC4)
        hosts = self.ext.get("hosts")
        if not isinstance(hosts, list) or not hosts:
            hosts = [self.ext.get("host")] if self.ext.get("host") else list(DEFAULT_HOSTS)
        self.hosts = [str(h).rstrip("/") for h in hosts if h]
        self.host = self.hosts[0] if self.hosts else ""
        self.resolver = str(self.ext.get("resolver") or DEFAULT_RESOLVER).strip()
        return self

    def _pick_host(self, force=False):
        if self.host and not force and time.time() - self.host_ts < 300:
            return self.host
        for h in [self.host] + self.hosts:
            if not h:
                continue
            try:
                t = http_text("%s/api.php/localhost/vod/?ac=list&class=movie&page=1&tt=%d"
                              % (h, int(time.time())), 6)
                if t:
                    if h != self.host:
                        log("切节点", self.host, "->", h)
                    self.host, self.host_ts = h, time.time()
                    return h
            except Exception as e:
                log("节点不可用", h, repr(e)[:80])
        return self.host

    # -------------------------------------------------------------- 请求
    def _get(self, qs, timeout=8):
        """qs 形如 '/vod/?ac=list&class=movie&page=1'"""
        for attempt in (0, 1):
            host = self._pick_host(force=attempt > 0)
            if not host:
                continue
            url = "%s/api.php/localhost%s&tt=%d" % (host, qs, int(time.time()))
            try:
                txt = http_text(url, timeout)
                d = maybe_decrypt(txt, self.rc4key)
                if isinstance(d, dict) and (d.get("code") in (200, 1) or d.get("data")):
                    return d
                log("响应不可用", url, (txt or "")[:60])
            except Exception as e:
                log("请求失败", url, repr(e)[:100])
        return {}

    # -------------------------------------------------------------- 首页
    def homeContent(self, filter):
        filters = {}
        if filter:
            fl = self._get("/vod/?&ac=flitter") or {}
            for c in CLASSES:
                groups = []
                for f in (fl.get(c["type_id"]) or []):
                    vals = [{"n": "全部", "v": ""}] + \
                           [{"n": str(v), "v": str(v)} for v in (f.get("values") or []) if v]
                    if len(vals) > 1:
                        groups.append({"key": str(f.get("field")),
                                       "name": str(f.get("name")), "value": vals})
                groups.append({"key": "sort", "name": "排序", "value": SORTS})
                filters[c["type_id"]] = groups
        return {"class": CLASSES, "filters": filters}

    def homeVideoContent(self):
        d = self._get("/vod/?ac=list&class=tvplay&page=1")
        return {"list": [x for x in (self._item(it, "tvplay") for it in (d.get("data") or [])) if x]}

    # -------------------------------------------------------------- 分类
    def categoryContent(self, tid, pg, filter, extend):
        tid = TID_ALIAS.get(str(tid), str(tid))
        qs = "/vod/?ac=list&class=%s&page=%s" % (tid, pg)
        e = extend or {}
        if e.get("sort"):
            qs += "&sort=" + urllib.parse.quote(str(e["sort"]))
        for k in ("type", "area", "year"):
            if e.get(k):
                qs += "&%s=%s" % (k, urllib.parse.quote(str(e[k])))
        d = self._get(qs)
        lst = [x for x in (self._item(it, tid) for it in (d.get("data") or [])) if x]
        log("分类", tid, "pg", pg, "->", len(lst), "条 / 共", d.get("totalpage"), "页")
        return {"list": lst, "page": int(pg or 1),
                "pagecount": int(d.get("totalpage") or 0) or 1,
                "limit": len(lst) or 20, "total": int(d.get("videonum") or 0)}

    # -------------------------------------------------------------- 搜索
    def searchContent(self, key, quick, pg="1"):
        d = self._get("/vod/?ac=list&wd=%s&page=%s" % (urllib.parse.quote(str(key)), pg))
        lst = [x for x in (self._item(it, "") for it in (d.get("data") or [])) if x]
        log("搜索", key, "->", len(lst), "条")
        return {"list": lst, "page": str(pg)}

    # -------------------------------------------------------------- 详情
    def detailContent(self, ids):
        vid = str(ids[0]) if isinstance(ids, (list, tuple)) and ids else str(ids)
        d = self._get("/vod/?ac=detail&ids=%s" % vid, timeout=10)
        if not d or not d.get("title"):
            log("详情空", vid, list(d.keys()) if isinstance(d, dict) else d)
            return {"list": []}

        order = {}
        try:
            p = str(d.get("player") or "")
            if HEX_RE.match(p):
                pl = json.loads(rc4(self.rc4key, bytes.fromhex(p)).decode("utf-8", "ignore"))
                for x in (pl or []):
                    f = str(x.get("from") or "")
                    try:
                        order[f] = float(re.sub(r"[^0-9.]", "", str(x.get("sort") or "0")) or 0)
                    except Exception:
                        order[f] = 0
                    if x.get("show"):
                        LINE_NAMES[f] = str(x.get("show"))
        except Exception as e:
            log("线路排序失败", e)

        vl = d.get("videolist") or {}
        lines = sorted(vl.keys(), key=lambda k: -order.get(k, -1))
        play_from, play_url = [], []
        for line in lines:
            segs = []
            for ep in (vl.get(line) or []):
                t = str(ep.get("title") or "").strip() or "播放"
                segs.append("%s$%s" % (t, str(ep.get("url") or "").strip()))
            if segs:
                play_from.append(LINE_NAMES.get(line, line))
                play_url.append("#".join(segs))

        def s(v):
            if isinstance(v, list):
                return ",".join(str(i) for i in v)
            return "" if v is None else str(v)

        return {"list": [{
            "vod_id": str(d.get("id") or vid),
            "vod_name": s(d.get("title")),
            "vod_pic": s(d.get("img_url")),
            "vod_remarks": s(d.get("trunk")),
            "vod_year": s(d.get("pubtime")),
            "vod_area": s(d.get("area")),
            "vod_score": s(d.get("season_num")),
            "vod_actor": s(d.get("actor")),
            "vod_director": s(d.get("director")),
            "type_name": s(d.get("type")),
            "vod_content": s(d.get("intro")),
            "vod_play_from": "$$$".join(play_from),
            "vod_play_url": "$$$".join(play_url),
        }]}

    # -------------------------------------------------------------- 播放
    def playerContent(self, flag, id, vipFlags=None):
        u = urllib.parse.unquote(str(id or "")).strip()
        if "$" in u:
            u = u.split("$", 1)[1]
        if re.search(r"\.(m3u8|mp4|flv|ts)(\?|$)", u, re.I):
            return {"parse": 0, "jx": 0, "url": u, "header": {"User-Agent": UA}}
        if "/Client/" in u and "url=" in u:
            u = u.split("url=", 1)[1].split("&", 1)[0]
        if not HEX_RE.match(u):
            log("播放标识无法识别", u[:60])
            return {"parse": 0, "jx": 0, "url": ""}

        try:
            tok = rc4(self.rc4key, bytes.fromhex(u)).decode("utf-8", "ignore")
        except Exception as e:
            log("token 解密失败", e)
            return {"parse": 0, "jx": 0, "url": ""}
        if tok.startswith("http"):
            return {"parse": 0, "jx": 0, "url": tok, "header": {"User-Agent": UA}}

        if self.resolver:
            try:
                sep = "&" if "?" in self.resolver else "?"
                r = http_text(self.resolver + sep + "hex=" + urllib.parse.quote(u), 10)
                d = json.loads(r)
                data = d.get("data") if isinstance(d.get("data"), dict) else d
                url = str((data or {}).get("url") or "")
                hdr = {"User-Agent": UA}
                hdr.update({str(k): str(v) for k, v in ((data or {}).get("headers") or {}).items()})
                if url:
                    return {"parse": 0, "jx": 0, "url": url, "header": hdr}
            except Exception as e:
                log("resolver 失败", repr(e)[:100])
        log("播放未还原", tok[:40])
        return {"parse": 0, "jx": 0, "url": ""}

    # -------------------------------------------------------------- 工具
    @staticmethod
    def _item(x, tid):
        if not isinstance(x, dict):
            return None
        m = re.search(r"ids=(\d+)", str(x.get("nextlink") or ""))
        if not m:
            return None
        tn = next((c["type_name"] for c in CLASSES if c["type_id"] == tid), "")
        if not tn:
            tn = LINE_NAMES.get(str(x.get("type") or "").upper(), "")
        return {"vod_id": m.group(1), "type_id": tid,
                "vod_name": str(x.get("title") or ""),
                "vod_pic": str(x.get("pic") or ""),
                "vod_remarks": str(x.get("state") or ""),
                "vod_score": str(x.get("score") or ""),
                "type_name": tn}


spider = Spider


# ---------------------------------------------------------------- 自检
if __name__ == "__main__":
    if "--test" not in sys.argv:
        print("用法: python3 看客.py --test [host]")
        raise SystemExit(0)
    h = next((a for a in sys.argv[1:] if a.startswith("http")), "")
    s = Spider().init({"host": h} if h else "")
    print("节点:", s.host, "| rc4key:", s.rc4key)
    c = s.categoryContent("tvplay", 1, False, {})
    print("电视剧第1页:", len(c["list"]), "条, 共", c["pagecount"], "页")
    if c["list"]:
        print("  示例:", c["list"][0])
        d = s.detailContent([c["list"][0]["vod_id"]])
        if d["list"]:
            v = d["list"][0]
            print("  详情:", v["vod_name"], "| 线路:", v["vod_play_from"][:80])
            first = v["vod_play_url"].split("$$$")[0].split("#")[0]
            print("  首集:", first[:60])
            print("  播放:", str(s.playerContent("", first))[:200])
    print("搜索 两京:", len(s.searchContent("两京十五日", False, "1")["list"]), "条")
