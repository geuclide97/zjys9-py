# -*- coding: utf-8 -*-
"""
看客4.0  TVBox Python Spider 源（自动生成）
源 APK : com.kanke.tv  v4.0
生成时间: 2026-12-11 13:00
生成工具: APK2PY（内置神马TV壳逆向结论）

内置修正（避免重复踩坑）：
  * 列表/搜索响应 = base64 + RC4(MD5(主密钥))；detail 为明文
  * 请求必须带 Authorization: Basic + 设备块 + time + key
  * key = RC4(time, time).hex()，固定值会被服务端静默拒绝（返回空）
  * 播放凭证一次性，同一集重复请求返回空，必须重取 detail
  * 上游「直播」分类无数据（videonum=0），已剔除
"""
import base64
import gzip
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from base.spider import Spider as BaseSpider
except Exception:
    class BaseSpider(object):
        pass

sys.path.append('..')

# ============================ 上游常量 ============================
API_BASE = "http://154.64.254.234:91/"
RES_BASE = "http://154.64.254.234:92/"
AUTH_HDR = "Basic c2hlbm1hOnNoZW5tYQ=="
DEV_UA = ("Dalvik/2.1.0 (Linux; U; Android 14; 2509FPN0BC "
          "Build/UQ1A.240205.11251443)")
PLAY_UA = ("Mozilla/5.0 (Linux; Android 9; TV Build/PQ3A.190705.001) "
           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.120 "
           "Safari/537.36")

DEV_BODY = ("data=wjBO%2B0pJGs6v%2BcG2gYZNkja9nV80T%2BZb1gOWrqpuyqtTHnW6jUWbY"
            "%2FYGdSyQM9EX&os=34&sign=cjJ1cjJjclZVVGN3ZlNXSg%3D%3D%0A")

ACCOUNT = "0ca83abaff67f13b"
TOKEN = "7fe17fd76e684b72252d22608458cca5"
EDITION = "9.1"
APP_ID = "10003"

MAIN_KEY = "9DAWg7IYUXIZDx1217EXNwIDAQABsdEOe2he2peIHGpjsFJW"
PLAY_KEY = "089c667345726da5e96ab4a39d938ba1"
RESP_KEY = hashlib.md5(MAIN_KEY.encode("utf-8")).hexdigest()

# type_en 小写 => 中文名
CATS = [
    ("tvplay", "电视剧"),
    ("movie", "电影"),
    ("tvshow", "综艺"),
    ("shaoer", "少儿"),
    ("comic", "动漫"),
    ("haiwaiju", "海外剧"),
    ("duanju", "短剧"),
    ("jilupian", "纪录片"),
    ("erge", "儿歌"),
    ("yiaoyu", "教育"),
]


def _rc4(key, data):
    """标准 RC4，key/data 均为 bytes"""
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray()
    i = j = 0
    for b in data:
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out.append(b ^ s[(s[i] + s[j]) & 0xFF])
    return bytes(out)


def _http(url, body=None, timeout=20, headers=None):
    h = {"User-Agent": DEV_UA, "Accept-Encoding": "gzip"}
    if body is not None:
        h["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    if headers:
        h.update(headers)
    req = urllib.request.Request(
        url, data=body, method="POST" if body is not None else "GET"
    )
    for k, v in h.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        return raw


class Spider(BaseSpider):

    def __init__(self):
        self._detail_cache = {}   # vid -> (ts, dict)

    # ---------------------------- 基本信息 ----------------------------
    def getName(self):
        return "看客4.0"

    def init(self, extend=""):
        self.host = API_BASE
        self.timeout = 20
        self.headers = {"User-Agent": DEV_UA}

    def isVideoFormat(self, url):
        return bool(re.search(r"(?i)(m3u8|mp4|flv|mov|mkv|mpd)", str(url or "")))

    def manualVideoCheck(self):
        return False

    # ---------------------------- 上游请求 ----------------------------
    def _api(self, path, retry=2):
        """调 91 业务接口：动态签名 + 自动解密，返回 dict 或 None"""
        url = API_BASE + "//api.php/smtv" + path
        for _ in range(max(retry, 1)):
            try:
                t = str(int(time.time()))
                key = _rc4(t.encode(), t.encode()).hex()
                body = (DEV_BODY + "&time=" + t + "&key=" + key).encode()
                raw = _http(url, body, timeout=self.timeout,
                            headers={"Authorization": AUTH_HDR})
            except Exception:
                time.sleep(0.4)
                continue

            text = raw.decode("utf-8", "replace")
            stripped = text.lstrip()
            if stripped[:1] in ("{", "["):
                try:
                    return json.loads(stripped)
                except Exception:
                    pass
            try:
                plain = _rc4(RESP_KEY.encode(), base64.b64decode(raw))
                s = plain.decode("utf-8", "replace")
                return json.loads(s)
            except Exception:
                m = re.search(r"\{.*\}", text, re.S)
                if m:
                    try:
                        return json.loads(m.group(0))
                    except Exception:
                        pass
            time.sleep(0.3)
        return None

    def _detail(self, vid, force=False):
        vid = str(vid).strip()
        now = time.time()
        if not force:
            hit = self._detail_cache.get(vid)
            if hit and now - hit[0] < 180:
                return hit[1]
        d = self._api("/vod/?ac=detail&ids=" + urllib.parse.quote(vid))
        if d and int(d.get("code", 0)) == 200:
            self._detail_cache[vid] = (now, d)
            return d
        return d

    # ---------------------------- 列表转换 ----------------------------
    @staticmethod
    def _vid_from_link(link):
        m = re.search(r"ids=(\d+)", str(link or ""))
        return m.group(1) if m else ""

    def _to_vod(self, it):
        return {
            "vod_id": self._vid_from_link(it.get("nextlink")),
            "vod_name": str(it.get("title", "") or ""),
            "vod_pic": str(it.get("pic", "") or ""),
            "vod_remarks": str(it.get("state", "") or ""),
        }

    # ---------------------------- 首页 ----------------------------
    def homeContent(self, filter):
        classes = [{"type_id": k, "type_name": n} for k, n in CATS]
        try:
            r = self._api("/vod/?ac=list&class=movie&page=1")
            lst = [self._to_vod(x) for x in (r.get("data") or []) if x.get("nextlink")]
            return {"class": classes, "list": lst}
        except Exception as exc:
            return {"class": classes, "list": [], "error": str(exc)}

    def homeVideoContent(self):
        try:
            r = self._api("/vod/?ac=list&class=movie&page=1")
            lst = [self._to_vod(x) for x in (r.get("data") or []) if x.get("nextlink")]
            return {"list": lst}
        except Exception as exc:
            return {"list": [], "error": str(exc)}

    # ---------------------------- 分类 ----------------------------
    def categoryContent(self, tid, pg, filter, extend):
        try:
            page = max(int(pg or 1), 1)
            en = str(tid or "movie").strip().lower()
            if en.isdigit():
                idx = int(en) - 1
                en = CATS[idx][0] if 0 <= idx < len(CATS) else "movie"
            r = self._api("/vod/?ac=list&class=%s&page=%d"
                          % (urllib.parse.quote(en), page)) or {}
            lst = [self._to_vod(x) for x in (r.get("data") or []) if x.get("nextlink")]
            return {
                "page": page,
                "pagecount": int(r.get("totalpage", 1) or 1),
                "limit": len(lst) or 21,
                "total": int(r.get("videonum", 0) or 0),
                "list": lst,
            }
        except Exception as exc:
            return {"page": 1, "pagecount": 1, "limit": 0, "total": 0,
                    "list": [], "error": str(exc)}

    # ---------------------------- 详情 ----------------------------
    def detailContent(self, ids):
        try:
            vid = str(ids[0]).strip() if ids else ""
            if not vid:
                return {"list": []}
            d = self._detail(vid)
            if not d or int(d.get("code", 0)) != 200:
                return {"list": []}

            froms, urls = [], []
            for si, src in enumerate(d.get("video_list") or []):
                eps = src.get("list") or []
                if not eps:
                    continue
                froms.append(str(src.get("name") or src.get("type") or ("源%d" % (si + 1))))
                parts = []
                for ei, ep in enumerate(eps):
                    if not ep.get("url"):
                        continue
                    et = str(ep.get("title") or ("第%d集" % (ei + 1)))
                    parts.append("%s$%s@%d@%d" % (et, vid, si, ei))
                if parts:
                    urls.append("#".join(parts))

            if not froms:
                return {"list": []}

            def _join(v):
                if isinstance(v, (list, tuple)):
                    return ",".join([str(x) for x in v if str(x).strip()])
                return str(v or "")

            intro = re.sub(r"<[^>]+>", "", str(d.get("intro", ""))).strip()
            video = {
                "vod_id": vid,
                "vod_name": str(d.get("title", "") or ""),
                "vod_pic": str(d.get("img_url", "") or ""),
                "vod_remarks": str(d.get("trunk", "") or ""),
                "vod_year": "",
                "vod_area": _join(d.get("area")),
                "vod_lang": "",
                "vod_actor": _join(d.get("actor")),
                "vod_director": _join(d.get("director")),
                "vod_content": intro[:600],
                "vod_play_from": "$$$".join(froms),
                "vod_play_url": "$$$".join(urls),
            }
            return {"list": [video]}
        except Exception as exc:
            return {"list": [], "error": str(exc)}

    # ---------------------------- 搜索 ----------------------------
    def searchContent(self, key, quick, pg="1"):
        return self.searchContentPage(key, quick, pg)

    def searchContentPage(self, key, quick, pg="1"):
        try:
            page = max(int(pg or 1), 1)
            r = self._api("/vod/?ac=list&zm=%s&page=%d"
                          % (urllib.parse.quote(str(key)), page)) or {}
            lst = [self._to_vod(x) for x in (r.get("data") or []) if x.get("nextlink")]
            return {
                "page": page,
                "pagecount": int(r.get("totalpage", 1) or 1),
                "limit": len(lst) or 21,
                "total": int(r.get("videonum", 0) or 0),
                "list": lst,
            }
        except Exception as exc:
            return {"page": 1, "pagecount": 1, "limit": 0, "total": 0,
                    "list": [], "error": str(exc)}

    # ---------------------------- 播放 ----------------------------
    def _resolve(self, vid, si, ei):
        """现场解析真实播放地址；凭证一次性，失败则刷新详情换新凭证"""
        for force in (False, True):
            d = self._detail(vid, force=force)
            if not d:
                continue
            sources = d.get("video_list") or []
            if not sources:
                continue
            order = [si] + [k for k in range(len(sources)) if k != si]
            title = str(d.get("title", "") or "")
            for k in order:
                if k < 0 or k >= len(sources):
                    continue
                src = sources[k]
                eps = src.get("list") or []
                if ei < 0 or ei >= len(eps):
                    continue
                ep = eps[ei]
                hex_url = str(ep.get("url", "") or "")
                if not hex_url:
                    continue
                ep_title = str(ep.get("title", "") or ("第%d集" % (ei + 1)))
                q = urllib.parse.urlencode({
                    "url": hex_url,
                    "app": APP_ID,
                    "account": ACCOUNT,
                    "password": ACCOUNT,
                    "token": TOKEN,
                    "machineid": ACCOUNT,
                    "edition": EDITION,
                    "vodname": "%s-%s" % (title, ep_title),
                    "line": str(src.get("type", "") or ""),
                    "new": "1",
                })
                try:
                    raw = _http(RES_BASE + "//Client/?" + q, None, timeout=25)
                except Exception:
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    m = re.search(r"\{.*\}", raw.decode("utf-8", "replace"), re.S)
                    obj = json.loads(m.group(0)) if m else {}
                enc = str(((obj or {}).get("data") or {}).get("url", "") or "")
                if not enc:
                    continue
                try:
                    play = _rc4(PLAY_KEY.encode(), base64.b64decode(enc)).decode(
                        "utf-8", "replace").strip()
                except Exception:
                    continue
                if play:
                    return play
        return ""

    def playerContent(self, flag, id, vipFlags):
        try:
            raw = str(id or "").strip()
            m = re.match(r"^(\d+)@(\d+)@(\d+)$", raw)
            if not m:
                # 已是直链
                if self.isVideoFormat(raw):
                    return {"parse": 0, "playUrl": "", "url": raw,
                            "header": {"User-Agent": PLAY_UA}}
                return {"parse": 1, "playUrl": "", "url": raw}

            vid, si, ei = m.group(1), int(m.group(2)), int(m.group(3))
            url = self._resolve(vid, si, ei)
            if url:
                return {
                    "parse": 0,
                    "playUrl": "",
                    "url": url,
                    "header": {"User-Agent": PLAY_UA},
                }
            return {"parse": 1, "playUrl": "", "url": ""}
        except Exception as exc:
            return {"parse": 1, "playUrl": "", "url": "", "error": str(exc)}

    def localProxy(self, param):
        return [404, "text/plain", "Not Found"]


if __name__ == "__main__":
    sp = Spider()
    sp.init("")
    print("== home class ==")
    print(json.dumps(sp.homeContent(False).get("class"), ensure_ascii=False))
    print("== home list ==")
    print(json.dumps(sp.homeContent(False).get("list")[:3], ensure_ascii=False))
    print("== category movie p1 ==")
    c = sp.categoryContent("movie", "1", False, {})
    print("total", c.get("total"), "pagecount", c.get("pagecount"), "n", len(c.get("list") or []))
    print(json.dumps((c.get("list") or [])[:2], ensure_ascii=False))
    print("== search 小城 ==")
    s = sp.searchContent("小城", False, "1")
    print("total", s.get("total"), "n", len(s.get("list") or []))
    print("== detail 546777 ==")
    d = sp.detailContent(["546777"])
    v = (d.get("list") or [{}])[0]
    print(v.get("vod_name"), "|", v.get("vod_play_from"))
    pu = str(v.get("vod_play_url", "")).split("$$$")[0].split("#")[0]
    print("首集标识:", pu)
    print("== player 546777@0@0 ==")
    print(json.dumps(sp.playerContent("蓝光MY", "546777@0@0", 0), ensure_ascii=False)[:300])