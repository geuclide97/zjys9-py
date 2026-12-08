# -*- coding: utf-8 -*-
"""
@header({
  searchable: 1,
  filterable: 1,
  quickSearch: 1,
  title: '瓜子影视',
  lang: 'hipy'
})
"""

# 瓜子影视 https://gz360.tv
# 接口：https://haiwaiapi.1fc8ab0.com/Pc 的 Nuxt 加密 API
# 请求体：{"params": hex(AES-128-CBC(json))}；响应 data 为 hex(AES-128-CBC(json))
# 本版为壳子兼容重写版：不依赖 self.post / requests，全部走 urllib；
# AES 优先 pycryptodome，其次 cryptography，最后内置纯 Python AES-128（无依赖也能跑）。

import html
import json
import math
import re
import ssl
import time
import urllib.error
import urllib.request

try:
    from base.spider import Spider as BaseSpider
except Exception:
    class BaseSpider(object):
        pass

try:
    from Crypto.Cipher import AES as _CryptoAES
except Exception:
    _CryptoAES = None

try:
    from cryptography.hazmat.primitives.ciphers import Cipher as _CfCipher
except Exception:
    _CfCipher = None

API = "https://haiwaiapi.1fc8ab0.com"
PATH = "/Pc"
AES_KEY = b"181cc88340ae5b2b"
AES_IV = b"4423d1e2773476ce"
BRAND = "瓜子影视"
UA = "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"
TIMEOUT = 15
PAGE_SIZE = 24

# 播放中转：瓜子播放 CDN（wjm.eny7kg.com / CDN77）对大陆 IP 返回 403，
# 若部署了中转（Cloudflare Worker 反代），把域名填在这里，例如 "https://guazi.example.workers.dev"
# 留空则直连播放地址。
RELAY = ""

HOME_TTL = 600
LIST_TTL = 120
DETAIL_TTL = 900
PLAY_TTL = 1200

_SKIP_PID = {"62344"}          # 漫剧接口无列表数据
_FALLBACK_CLASS = [
    ("1", "热门"), ("3", "电影"), ("4", "国产剧"), ("5", "动漫"),
    ("6", "综艺"), ("16", "短剧"), ("23656", "海外剧"),
]

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=_SSL_CTX),
)

_CACHE = {}


# ============================ 纯 Python AES-128-CBC ============================
def _build_sbox():
    p = [0] * 256
    l = [0] * 256
    x = 1
    for i in range(255):
        p[i] = x
        l[x] = i
        x ^= (x << 1) ^ (0x11B if x & 0x80 else 0)
        x &= 0xFF
    box = [0] * 256
    for i in range(256):
        inv = p[(255 - l[i]) % 255] if i else 0
        v = inv
        for _ in range(4):
            inv = ((inv << 1) | (inv >> 7)) & 0xFF
            v ^= inv
        box[i] = (v ^ 0x63) & 0xFF
    return box


_SBOX = _build_sbox()
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i


def _mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = ((a << 1) ^ (0x1B if a & 0x80 else 0)) & 0xFF
        b >>= 1
    return r


def _expand(key):
    w = [[0, 0, 0, 0] for _ in range(44)]
    for i in range(4):
        w[i] = list(key[i * 4:i * 4 + 4])
    rcon = 1
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= rcon
            rcon = ((rcon << 1) ^ (0x1B if rcon & 0x80 else 0)) & 0xFF
        w[i] = [w[i - 4][j] ^ t[j] for j in range(4)]
    return w


def _add_round_key(s, w, rnd):
    for c in range(4):
        for r in range(4):
            s[r + 4 * c] ^= w[rnd * 4 + c][r]


def _shift_rows(s):
    t = list(s)
    for r in range(1, 4):
        for c in range(4):
            s[r + 4 * c] = t[r + 4 * ((c + r) % 4)]


def _inv_shift_rows(s):
    t = list(s)
    for r in range(1, 4):
        for c in range(4):
            s[r + 4 * c] = t[r + 4 * ((c - r) % 4)]


def _mix_columns(s):
    for c in range(4):
        a = s[4 * c:4 * c + 4]
        s[4 * c] = _mul(a[0], 2) ^ _mul(a[1], 3) ^ a[2] ^ a[3]
        s[4 * c + 1] = a[0] ^ _mul(a[1], 2) ^ _mul(a[2], 3) ^ a[3]
        s[4 * c + 2] = a[0] ^ a[1] ^ _mul(a[2], 2) ^ _mul(a[3], 3)
        s[4 * c + 3] = _mul(a[0], 3) ^ a[1] ^ a[2] ^ _mul(a[3], 2)


def _inv_mix_columns(s):
    for c in range(4):
        a = s[4 * c:4 * c + 4]
        s[4 * c] = _mul(a[0], 14) ^ _mul(a[1], 11) ^ _mul(a[2], 13) ^ _mul(a[3], 9)
        s[4 * c + 1] = _mul(a[0], 9) ^ _mul(a[1], 14) ^ _mul(a[2], 11) ^ _mul(a[3], 13)
        s[4 * c + 2] = _mul(a[0], 13) ^ _mul(a[1], 9) ^ _mul(a[2], 14) ^ _mul(a[3], 11)
        s[4 * c + 3] = _mul(a[0], 11) ^ _mul(a[1], 13) ^ _mul(a[2], 9) ^ _mul(a[3], 14)


def _encrypt_block(w, block):
    s = list(block)
    _add_round_key(s, w, 0)
    for rnd in range(1, 10):
        s = [_SBOX[b] for b in s]
        _shift_rows(s)
        _mix_columns(s)
        _add_round_key(s, w, rnd)
    s = [_SBOX[b] for b in s]
    _shift_rows(s)
    _add_round_key(s, w, 10)
    return s


def _decrypt_block(w, block):
    s = list(block)
    _add_round_key(s, w, 10)
    for rnd in range(9, 0, -1):
        _inv_shift_rows(s)
        s = [_INV_SBOX[b] for b in s]
        _add_round_key(s, w, rnd)
        _inv_mix_columns(s)
    _inv_shift_rows(s)
    s = [_INV_SBOX[b] for b in s]
    _add_round_key(s, w, 0)
    return s


def _py_cbc_encrypt(key, iv, data):
    w = _expand(key)
    out = bytearray()
    prev = list(iv)
    for off in range(0, len(data), 16):
        blk = [data[off + i] ^ prev[i] for i in range(16)]
        enc = _encrypt_block(w, blk)
        out.extend(enc)
        prev = enc
    return bytes(out)


def _py_cbc_decrypt(key, iv, data):
    w = _expand(key)
    out = bytearray()
    prev = list(iv)
    for off in range(0, len(data), 16):
        blk = list(data[off:off + 16])
        dec = _decrypt_block(w, blk)
        out.extend(dec[i] ^ prev[i] for i in range(16))
        prev = blk
    return bytes(out)


def _aes_encrypt_raw(raw):
    pad = 16 - (len(raw) % 16)
    data = raw + bytes([pad]) * pad
    if _CryptoAES is not None:
        return _CryptoAES.new(AES_KEY, _CryptoAES.MODE_CBC, AES_IV).encrypt(data)
    if _CfCipher is not None:
        from cryptography.hazmat.primitives.ciphers import algorithms, modes
        enc = _CfCipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV)).encryptor()
        return enc.update(data) + enc.finalize()
    return _py_cbc_encrypt(AES_KEY, AES_IV, data)


def _aes_decrypt_raw(data):
    if _CryptoAES is not None:
        raw = _CryptoAES.new(AES_KEY, _CryptoAES.MODE_CBC, AES_IV).decrypt(data)
    elif _CfCipher is not None:
        from cryptography.hazmat.primitives.ciphers import algorithms, modes
        dec = _CfCipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV)).decryptor()
        raw = dec.update(data) + dec.finalize()
    else:
        raw = _py_cbc_decrypt(AES_KEY, AES_IV, data)
    if raw:
        pad = raw[-1]
        if 0 < pad <= 16:
            raw = raw[:-pad]
    return raw


# ============================ HTTP / 接口 ============================
def _relay(url):
    """把播放地址换成中转域名，路径原样保留（m3u8 内相对分片会自动跟着走中转）"""
    if not RELAY or not url:
        return url
    try:
        p = urllib.parse.urlparse(str(url))
        tail = p.path + (("?" + p.query) if p.query else "")
        return RELAY.rstrip("/") + tail
    except Exception:
        return url


def _cache_get(key, ttl):
    hit = _CACHE.get(key)
    if hit and (time.time() - hit[0]) < ttl:
        return hit[1]
    return None


def _cache_set(key, value):
    if len(_CACHE) > 240:
        _CACHE.clear()
    _CACHE[key] = (time.time(), value)


def _post_json(path, data, retries=2):
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = json.dumps({"params": _aes_encrypt_raw(raw).hex()}).encode("utf-8")
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(
                API + PATH + path, data=body,
                headers={"Content-Type": "application/json", "User-Agent": UA,
                         "Accept": "application/json, text/plain, */*"},
                method="POST")
            with _OPENER.open(req, timeout=TIMEOUT) as resp:
                text = resp.read().decode("utf-8", "ignore")
            payload = json.loads(text)
            inner = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(inner, str) and inner:
                try:
                    return json.loads(_aes_decrypt_raw(bytes.fromhex(inner)).decode("utf-8"))
                except Exception:
                    return payload
            return payload
        except Exception as e:
            last = e
            time.sleep(0.4)
    raise last


def _clean(value):
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


def _vod(item):
    return {
        "vod_id": str(item.get("vod_id") or ""),
        "vod_name": _clean(item.get("c_name") or item.get("vod_name")),
        "vod_pic": item.get("c_pic") or item.get("vod_pic") or "",
        "vod_remarks": _clean(item.get("vod_continu") or item.get("new_continue")),
        "vod_score": str(item.get("vod_douban_score") or item.get("vod_scroe") or ""),
    }


# ============================ Spider ============================
class Spider(BaseSpider):
    def getName(self):
        return BRAND

    def getDependence(self):
        return []

    def isVideoFormat(self, url):
        return bool(re.search(r"\.(m3u8|mp4|flv)(\?|$)", str(url or ""), re.I))

    def manualVideoCheck(self):
        return False

    def localProxy(self, params):
        return None

    def destroy(self):
        pass

    def init(self, extend=""):
        self.extend = extend or ""

    # ---------------- 首页 ----------------
    def _classes(self):
        hit = _cache_get("classes", HOME_TTL)
        if hit is not None:
            return hit
        out = []
        try:
            data = _post_json("/Index/indexPid", {"type": 1})
            for item in data or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") not in ("video", "recommend"):
                    continue
                if item.get("is_show_kenny") != 1:
                    continue
                pid = item.get("pid")
                name = _clean(item.get("name"))
                if pid in (None, 0, "", "0") or not name:
                    continue
                if str(pid) in _SKIP_PID:
                    continue
                out.append({"type_id": str(pid), "type_name": name})
        except Exception:
            out = []
        if not out:
            out = [{"type_id": t, "type_name": n} for t, n in _FALLBACK_CLASS]
        _cache_set("classes", out)
        return out

    def homeContent(self, filter=True):
        result = {"class": self._classes(), "filters": {}}
        try:
            result["list"] = self.homeVideoContent().get("list") or []
        except Exception:
            result["list"] = []
        return result

    def homeVideoContent(self):
        hit = _cache_get("home", HOME_TTL)
        if hit is not None:
            return hit
        vods, seen = [], set()
        try:
            data = _post_json("/Resource/IndexShow/ShowOnes", {})
            for section in (data.get("list") or []) if isinstance(data, dict) else []:
                for item in section.get("list") or []:
                    if not isinstance(item, dict):
                        continue
                    vod = _vod(item)
                    if not vod["vod_id"] or vod["vod_id"] in seen:
                        continue
                    seen.add(vod["vod_id"])
                    vods.append(vod)
        except Exception:
            pass
        if not vods:
            try:
                fb = self.categoryContent("1", "1", False, {})
                vods = fb.get("list") or []
            except Exception:
                vods = []
        result = {"list": vods[:60]}
        if result["list"]:
            _cache_set("home", result)
        return result

    # ---------------- 分类 ----------------
    def categoryContent(self, tid, pg, filter=False, extend=None):
        page = max(int(str(pg or "1")[:3]) if str(pg or "1")[:3].isdigit() else 1, 1)
        type_id = str(tid or "1")
        try:
            pid = int(type_id)
        except Exception:
            pid = 1
        key = "list:%d:%d" % (pid, page)
        hit = _cache_get(key, LIST_TTL)
        if hit is not None:
            return hit
        data = None
        for attempt in range(2):
            try:
                data = _post_json("/Category/GetChoiceList",
                                  {"pid": pid, "pageSize": PAGE_SIZE, "page": page})
            except Exception as e:
                if attempt:
                    return {"list": [], "page": page, "pagecount": page, "limit": PAGE_SIZE,
                            "total": 0, "msg": str(e)}
                time.sleep(0.5)
                continue
            if isinstance(data, dict) and data.get("list") is not None:
                break
            time.sleep(0.6)   # 站点偶发 "系统错误"，重试一次
        if not isinstance(data, dict) or data.get("list") is None:
            return {"list": [], "page": page, "pagecount": page, "limit": PAGE_SIZE,
                    "total": 0, "msg": "分类接口无数据"}
        vods = [_vod(it) for it in (data.get("list") or []) if isinstance(it, dict)]
        vods = [v for v in vods if v["vod_id"]]
        total = int(data.get("total") or 0)
        pagecount = max(1, math.ceil(total / float(PAGE_SIZE))) if total else page
        result = {"list": vods, "page": page, "pagecount": pagecount,
                  "limit": PAGE_SIZE, "total": total}
        if vods:
            _cache_set(key, result)
        return result

    # ---------------- 搜索 ----------------
    def searchContent(self, key, quick=False, pg="1"):
        kw = str(key or "").strip()
        page = max(int(str(pg or "1")[:3]) if str(pg or "1")[:3].isdigit() else 1, 1)
        if not kw:
            return {"list": [], "page": 1, "pagecount": 1, "limit": 0, "total": 0}
        try:
            data = _post_json("/Search/GetConditionList", {
                "tid": 0, "area": 0, "year": 0, "sort": "d_id",
                "keywords": kw, "page": page, "pageSize": PAGE_SIZE,
            })
        except Exception as e:
            return {"list": [], "page": page, "pagecount": page, "limit": PAGE_SIZE,
                    "total": 0, "msg": str(e)}
        if not isinstance(data, dict):
            return {"list": [], "page": page, "pagecount": page, "limit": PAGE_SIZE, "total": 0}
        vods = [_vod(it) for it in (data.get("list") or []) if isinstance(it, dict)]
        vods = [v for v in vods if v["vod_id"]]
        # 站点搜索接口在无命中时会回一堆推荐片，这里按片名做客户端兜底过滤
        low = kw.lower()
        matched = [v for v in vods if low in v["vod_name"].lower()]
        if matched:
            vods = matched
        elif vods and not any(low in v["vod_name"].lower() for v in vods):
            vods = []
        total = int(data.get("total") or 0) if vods else 0
        pagecount = max(1, math.ceil(total / float(PAGE_SIZE))) if total else page
        return {"list": vods, "page": page, "pagecount": pagecount,
                "limit": PAGE_SIZE, "total": total}

    # ---------------- 详情 ----------------
    def _playlist(self, vod_id):
        hit = _cache_get("play:" + vod_id, PLAY_TTL)
        if hit is not None:
            return hit
        urls = []
        try:
            play = _post_json("/Resource/GetOnePlayList",
                              {"vod_id": vod_id, "pageSize": 0, "page": 1})
            urls = [u for u in (play.get("urls") or []) if isinstance(u, dict) and u.get("url")]
        except Exception:
            urls = []
        _cache_set("play:" + vod_id, urls)
        return urls

    def detailContent(self, ids):
        vod_id = str(ids[0] if isinstance(ids, (list, tuple)) and ids else ids or "").strip()
        if not vod_id:
            return {"list": []}
        vod_id = re.sub(r"\D", "", vod_id)
        key = "detail:" + vod_id
        hit = _cache_get(key, DETAIL_TTL)
        if hit is not None:
            return {"list": [hit]}
        try:
            info = _post_json("/Resource/GetVodInfo", {"vod_id": vod_id})
        except Exception:
            return {"list": []}
        vi = (info.get("vodInfo") or {}) if isinstance(info, dict) else {}
        urls = self._playlist(vod_id)
        eps = []
        for u in sorted(urls, key=lambda x: x.get("sort") or 0):
            name = _clean(u.get("name") or u.get("resolution") or "正片")
            name = name.replace("$", "").replace("#", "")
            eps.append("%s$%s" % (name or "正片", str(u.get("url")).replace("#", "")))
        if not eps and vi.get("play_url"):
            eps = ["正片$" + str(vi.get("play_url"))]
        vod = {
            "vod_id": vod_id,
            "vod_name": _clean(vi.get("vod_name")) or ("影片 " + vod_id),
            "vod_pic": vi.get("pic") or "",
            "vod_actor": _clean(vi.get("vod_actor")),
            "vod_director": _clean(vi.get("vod_director")),
            "vod_content": _clean(vi.get("vod_use_content") or vi.get("vod_content")),
            "vod_year": str(vi.get("vod_year") or ""),
            "vod_area": _clean(vi.get("vod_area")),
            "vod_remarks": _clean(vi.get("vod_continu") or vi.get("vod_title")),
            "vod_score": str(vi.get("vod_scroe") or ""),
            "vod_play_from": BRAND,
            "vod_play_url": "#".join(eps),
        }
        _cache_set(key, vod)
        return {"list": [vod]}

    # ---------------- 播放 ----------------
    def playerContent(self, flag, id, vipFlags=None):
        url = str(id or "").strip()
        headers = {"User-Agent": UA, "Referer": "https://gz360.tv/"}
        if not url:
            return {"parse": 0, "jx": 0, "playUrl": "", "url": "", "header": headers,
                    "msg": "无播放地址"}
        if not re.match(r"^https?://", url, re.I):
            return {"parse": 0, "jx": 0, "playUrl": "", "url": "", "header": headers,
                    "msg": "无效播放标识"}
        return {"parse": 0, "jx": 0, "playUrl": "", "url": _relay(url), "header": headers}