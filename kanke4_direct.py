# -*- coding: utf-8 -*-
"""
看客 TV (com.kanke.tv) 4.0 直连源
协议还原（2026-12-18 雷电真机 url_data.xml + 实测）：
  列表/详情: {api}/api.php/localhost/vod/?...&tt=<秒级时间戳>
             响应可能是 hex，RC4(key=P) 解密；也可能直接是明文 JSON。
  播放:      {client}/Client/?url=<剧集原始hex>
             响应 hex 用同一 RC4(P) 解，得到 {"code":200,"url":m3u8,"UserAgent":...}
  密钥 P 来自 SP url_data.xml（RC4 解出的 P=520720ygq）。
不依赖任何第三方解密 PHP。节点失效时自动轮换备用 IP；也可用 ext 覆盖：
  {"host":"http://x:1122","client":"http://x:6002"}
"""
import re
import sys
import json
import time
from urllib.parse import quote, unquote

from base.spider import Spider


class Spider(Spider):
    headers = {"User-Agent": "okhttp/4.12.0"}

    # 列表/详情 API 节点（当前主节点 + 备用，失败自动轮换）
    API_HOSTS = [
        "http://43.248.128.215:1122",
        "http://43.248.117.45:1122",
        "http://43.248.149.45:1122",
        "http://43.248.148.45:1122",
    ]
    # 播放代理节点
    CLIENT_HOSTS = [
        "http://43.248.117.45:6002",
        "http://43.248.149.45:6002",
        "http://43.248.148.45:6002",
    ]

    # SP 中 P 字段（RC4 解 url_data.xml 得到）
    PKEY = b"520720ygq"

    TID_ALIAS = {
        "1": "tvplay", "2": "movie", "3": "tvshow", "4": "comic",
        "5": "oumeiju", "6": "hanguoju", "7": "movie_4k", "8": "movie_ZB",
        "tvplay": "tvplay", "movie": "movie", "tvshow": "tvshow",
        "comic": "comic", "oumeiju": "oumeiju", "hanguoju": "hanguoju",
        "movie_4k": "movie_4k", "movie_ZB": "movie_ZB",
    }

    CLASSES = [
        {"type_id": "1", "type_name": "电视剧"},
        {"type_id": "2", "type_name": "电影"},
        {"type_id": "3", "type_name": "综艺"},
        {"type_id": "4", "type_name": "动漫"},
        {"type_id": "5", "type_name": "海外剧"},
        {"type_id": "6", "type_name": "4K"},
        {"type_id": "7", "type_name": "少儿"},
        {"type_id": "8", "type_name": "短剧"},
    ]

    # ---------- 基础工具 ----------
    @staticmethod
    def _rc4(data: bytes, key: bytes) -> bytes:
        S = list(range(256))
        j = 0
        for i in range(256):
            j = (j + S[i] + key[i % len(key)]) & 255
            S[i], S[j] = S[j], S[i]
        i = j = 0
        out = bytearray()
        for b in data:
            i = (i + 1) & 255
            j = (j + S[i]) & 255
            S[i], S[j] = S[j], S[i]
            out.append(b ^ S[(S[i] + S[j]) & 255])
        return bytes(out)

    def _decrypt(self, hexstr: str) -> str:
        try:
            return self._rc4(bytes.fromhex(hexstr.strip()), self.PKEY).decode("utf-8", "replace")
        except Exception:
            return ""

    @staticmethod
    def _is_hex(s) -> bool:
        return bool(s) and bool(re.fullmatch(r"[0-9a-fA-F]{32,}", str(s).strip()))

    @staticmethod
    def _vid_from_link(link: str) -> str:
        m = re.search(r"ids=(\d+)", str(link or ""))
        return m.group(1) if m else ""

    @staticmethod
    def _sort_num(s) -> int:
        m = re.search(r"\d+", str(s or ""))
        return int(m.group(0)) if m else 0

    def init(self, extend=""):
        self.api_hosts = list(self.API_HOSTS)
        self.client_hosts = list(self.CLIENT_HOSTS)
        self._api_idx = 0
        self._client_idx = 0
        self._filters_cache = None
        try:
            ext = json.loads(extend) if extend else {}
            if isinstance(ext, dict):
                if ext.get("host"):
                    self.api_hosts = [str(ext["host"]).rstrip("/")] + self.api_hosts
                if ext.get("client"):
                    self.client_hosts = [str(ext["client"]).rstrip("/")] + self.client_hosts
        except Exception:
            pass

    # ---------- 网络 ----------
    def _http_text(self, url: str, timeout=15):
        try:
            r = self.fetch(url, headers=self.headers, timeout=timeout)
        except TypeError:
            # 部分 TVBox 版本 fetch 不接受 timeout
            r = self.fetch(url, headers=self.headers)
        return (r.text or "").strip()

    def _parse_body(self, txt: str):
        """响应可能是 hex(RC4) 或明文 JSON，统一成 dict/list。"""
        if not txt:
            return None
        if self._is_hex(txt):
            txt = self._decrypt(txt)
            if not txt:
                return None
        try:
            return json.loads(txt)
        except Exception:
            return None

    def _api_get(self, qs: str, retry: int = 1):
        """请求 /api.php/localhost/vod/<qs>，自动加 tt、轮换节点。qs 以 ? 或 & 开头。"""
        qs = qs if qs.startswith("?") else "?" + qs
        last_err = ""
        for _ in range(retry):
            for step in range(len(self.api_hosts)):
                idx = (self._api_idx + step) % len(self.api_hosts)
                host = self.api_hosts[idx]
                tt = int(time.time())
                sep = "&" if "?" in qs else "?"
                url = "%s/api.php/localhost/vod/%s%stt=%d" % (host, qs, sep, tt)
                try:
                    txt = self._http_text(url)
                    data = self._parse_body(txt)
                    if isinstance(data, dict) and data.get("code") in (200, "200", 0, "0"):
                        self._api_idx = idx
                        return data
                    # 有些接口 code 字段缺失但有 data
                    if isinstance(data, dict) and ("data" in data or "videolist" in data):
                        self._api_idx = idx
                        return data
                    last_err = "code=%s body=%s" % (
                        (data or {}).get("code") if isinstance(data, dict) else "?",
                        txt[:120])
                except Exception as e:
                    last_err = str(e)
                time.sleep(0.2)
            time.sleep(0.3)
        print("[kanke4] api_get fail qs=%s err=%s" % (qs[:80], last_err), file=sys.stderr)
        return None

    def _recommend(self):
        for step in range(len(self.api_hosts)):
            idx = (self._api_idx + step) % len(self.api_hosts)
            host = self.api_hosts[idx]
            tt = int(time.time())
            url = "%s/api.php/localhost/recommend?tt=%d&type=1" % (host, tt)
            try:
                data = self._parse_body(self._http_text(url))
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    self._api_idx = idx
                    return data["data"]
            except Exception:
                pass
        return []

    # ---------- 列表条目 ----------
    def _list_item(self, x: dict, tid: str):
        if not isinstance(x, dict):
            return None
        vid = self._vid_from_link(x.get("nextlink", ""))
        if not vid:
            return None
        type_name = ""
        for c in self.CLASSES:
            if c["type_id"] == str(tid):
                type_name = c["type_name"]
                break
        return {
            "vod_id": vid,
            "type_id": tid,
            "vod_name": str(x.get("title") or x.get("vod_name") or ""),
            "vod_pic": str(x.get("pic") or x.get("vod_pic") or ""),
            "vod_remarks": str(x.get("state") or x.get("vod_remarks") or ""),
            "vod_score": str(x.get("score") or x.get("vod_score") or ""),
            "type_name": type_name,
        }

    # ---------- 首页 ----------
    def homeContent(self, filter):
        # flitter 筛选接口在当前节点会挂起超时，且筛选非必需，默认不请求，保证首页秒开。
        # 如需筛选，可把下面 filters 改为 self._get_filters()。
        return {"class": self.CLASSES, "filters": {}}

    def _get_filters(self):
        if self._filters_cache is not None:
            return self._filters_cache
        sort_values = [
            {"n": "综合", "v": ""},
            {"n": "最近更新", "v": "updatedesc"},
            {"n": "热度优先", "v": "Hotdesc"},
            {"n": "评分最高", "v": "scoredesc"},
        ]
        filters = {}
        try:
            data = self._api_get("?ac=flitter")
            for c in self.CLASSES:
                groups = []
                for f in (data or {}).get(c["type_id"], []) or []:
                    vals = [{"n": "全部", "v": ""}] + [
                        {"n": str(v), "v": str(v)} for v in (f.get("values") or []) if v
                    ]
                    if len(vals) > 1:
                        groups.append({
                            "key": str(f.get("field") or ""),
                            "name": str(f.get("name") or ""),
                            "value": vals,
                        })
                groups.append({"key": "sort", "name": "排序", "value": sort_values})
                filters[c["type_id"]] = groups
        except Exception:
            for c in self.CLASSES:
                filters[c["type_id"]] = [{"key": "sort", "name": "排序", "value": sort_values}]
        self._filters_cache = filters
        return filters

    def homeVideoContent(self):
        try:
            vlist = self._recommend()
            out = []
            for v in vlist:
                if not isinstance(v, dict):
                    continue
                v.pop("type", None)
                v.pop("type_1", None)
                if v.get("vod_id") or v.get("id"):
                    out.append(v)
            return {"list": out}
        except Exception:
            return {"list": []}

    # ---------- 分类 ----------
    def categoryContent(self, tid, pg, filter, extend):
        try:
            raw_tid = str(tid)
            tid = self.TID_ALIAS.get(raw_tid, raw_tid)
            pg = int(pg or 1)
            ext = extend or {}
            qs = "?ac=list&class=%s&page=%d" % (tid, pg)
            sort = ext.get("sort", "")
            if sort:
                qs += "&sort=" + quote(str(sort))
            for k in ("type", "area", "year"):
                v = ext.get(k)
                if v:
                    qs += "&%s=%s" % (k, quote(str(v)))
            d = self._api_get(qs) or {}
            rows = d.get("data") or []
            vlist = [v for v in (self._list_item(x, raw_tid) for x in rows) if v]
            return {
                "list": vlist,
                "page": pg,
                "pagecount": int(d.get("totalpage") or 0),
                "total": int(d.get("videonum") or 0),
            }
        except Exception:
            return {"list": [], "page": int(pg or 1), "pagecount": 0, "total": 0}

    # ---------- 搜索 ----------
    def searchContent(self, key, quick, pg="1"):
        try:
            pg = int(pg or 1)
            qs = "?ac=list&wd=%s&page=%d" % (quote(str(key)), pg)
            d = self._api_get(qs) or {}
            rows = d.get("data") or []
            vlist = [v for v in (self._list_item(x, "") for x in rows) if v]
            return {"list": vlist, "page": pg}
        except Exception:
            return {"list": [], "page": 1}

    # ---------- 详情 ----------
    def _line_meta(self, player):
        """player 是 hex，解出 [{show,sort,from}]；返回 from -> (显示名, 排序值)。"""
        meta = {}
        if not isinstance(player, str) or not self._is_hex(player):
            return meta
        try:
            arr = json.loads(self._decrypt(player))
            if not isinstance(arr, list):
                return meta
            for p in arr:
                if not isinstance(p, dict):
                    continue
                frm = str(p.get("from") or "").strip()
                if not frm:
                    continue
                meta[frm] = (str(p.get("show") or frm), self._sort_num(p.get("sort")))
        except Exception:
            pass
        return meta

    def detailContent(self, ids):
        try:
            vid = str(ids[0]) if isinstance(ids, (list, tuple)) else str(ids)
            d = self._api_get("?ac=detail&ids=%s" % vid)
            if not d:
                return {"list": []}
            vl = d.get("videolist") or {}
            meta = self._line_meta(d.get("player"))

            def line_key(k):
                return -meta.get(k, ("", 0))[1]

            lines = sorted(vl.keys(), key=line_key)
            play_from, play_url = [], []
            for line in lines:
                eps = vl.get(line) or []
                if not eps:
                    continue
                show = meta.get(line, (line, 0))[0]
                play_from.append(show)
                segs = []
                for ep in eps:
                    if not isinstance(ep, dict):
                        continue
                    title = str(ep.get("title") or "播放").replace("$", " ").replace("#", " ")
                    addr = str(ep.get("url") or "").strip()
                    if addr:
                        segs.append("%s$%s" % (title, addr))
                play_url.append("#".join(segs))

            def s(v):
                if isinstance(v, list):
                    return ",".join(str(x) for x in v)
                return "" if v is None else str(v)

            vod = {
                "vod_id": str(d.get("id") or vid),
                "vod_name": s(d.get("title")),
                "vod_pic": s(d.get("img_url")),
                "vod_remarks": s(d.get("trunk")),
                "vod_year": s(d.get("pubtime")),
                "vod_area": s(d.get("area")),
                "vod_actor": s(d.get("actor")),
                "vod_director": s(d.get("director")),
                "type_name": s(d.get("type")),
                "vod_content": s(d.get("intro")),
                "vod_play_from": "$$$".join(play_from),
                "vod_play_url": "$$$".join(play_url),
            }
            return {"list": [vod]}
        except Exception:
            return {"list": []}

    # ---------- 播放 ----------
    def _client_resolve(self, hex_url: str):
        """把剧集 hex 发给 Client 代理，解出真实播放地址。返回 dict 或 None。"""
        for step in range(len(self.client_hosts)):
            idx = (self._client_idx + step) % len(self.client_hosts)
            host = self.client_hosts[idx]
            for _attempt in range(2):
                try:
                    url = "%s/Client/?url=%s" % (host, quote(hex_url, safe=""))
                    txt = self._http_text(url, timeout=15)
                    data = self._parse_body(txt)
                    if isinstance(data, dict) and data.get("url"):
                        self._client_idx = idx
                        return data
                except Exception:
                    pass
                time.sleep(0.3)
        return None

    def playerContent(self, flag, video_id, vipFlags):
        empty = {"parse": 0, "jx": 0, "playUrl": "", "url": "", "header": self.headers}
        try:
            vid = unquote(str(video_id or "")).strip()
            # 已是直链
            if re.search(r"\.(m3u8|mp4|flv|ts)(\?|$)", vid, re.I):
                return {"parse": 0, "jx": 0, "playUrl": "", "url": vid, "header": self.headers}
            # 兼容 /Client/?url=hex 形式
            m = re.search(r"[?&]url=([0-9a-fA-F]{32,})", vid)
            if m:
                vid = m.group(1)
            if not self._is_hex(vid):
                return empty
            info = self._client_resolve(vid)
            if not info:
                return empty
            header = dict(self.headers)
            ua = str(info.get("UserAgent") or "").strip()
            if ua:
                header["User-Agent"] = ua
            return {
                "parse": 0,
                "jx": 0,
                "playUrl": "",
                "url": str(info.get("url") or ""),
                "header": header,
            }
        except Exception:
            return empty

    def getName(self):
        pass

    def localProxy(self, param):
        pass

    def isVideoFormat(self, url):
        pass

    def manualVideoCheck(self):
        pass

    def destroy(self):
        pass
