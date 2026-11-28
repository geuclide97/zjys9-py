# -*- coding: utf-8 -*-
# 影探直链 - 影视猫/TVBox python 源（type:3，api 指向本 .py）
# 后端：PHP 解密网关 + 4 台 CMS 节点（数据明文，播放地址 hex 现场解密成直链）
import sys
import re
import json
import time
import urllib.parse

sys.path.append('..')

try:
    from base.spider import Spider
except Exception:
    Spider = object

SERVER = 'http://43.249.195.224:8866/asdasd/smpy/kksm/kksm_server.php'
UA = {'User-Agent': 'okhttp/4.12.0'}
HEX_RE = re.compile(r'^[0-9a-fA-F]{32,}')


class Spider(Spider):
    headers = dict(UA)

    def init(self, extend=''):
        self.host = ''
        self.hosts = []
        self.classes = []
        self.line_names = {}
        self._ts = 0
        self._detail_cache = {}
        self._refresh(True)
        print('[影探] init host=%s classes=%d lines=%d' % (self.host, len(self.classes), len(self.line_names)), file=sys.stderr)

    # ── HTTP ────────────────────────────────────────────
    def _get(self, url, headers=None, timeout=25):
        h = dict(self.headers)
        if headers:
            h.update(headers)
        try:
            r = self.fetch(url, headers=h)
            try:
                return r.text
            except Exception:
                pass
            try:
                return r.content.decode('utf-8', 'ignore')
            except Exception:
                return str(r)
        except Exception:
            import urllib.request
            req = urllib.request.Request(url, headers=h)
            return urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'ignore')

    def _gw(self, action, **params):
        qs = urllib.parse.urlencode(dict(action=action, **params))
        try:
            return json.loads(self._get(SERVER + '?' + qs))
        except Exception as e:
            print('[影探] gw %s FAIL %s' % (action, e), file=sys.stderr)
            return {}

    # ── 节点配置（会漂移，定期刷） ──────────────────────
    def _refresh(self, force=False):
        if not force and self.host and time.time() - self._ts < 300:
            return self.host
        d = (self._gw('config') or {}).get('data') or {}
        if not d:
            return self.host
        self.host = str(d.get('host') or '').rstrip('/')
        self.hosts = [str(x).rstrip('/') for x in (d.get('hosts') or [])]
        self.classes = d.get('classes') or self.classes
        self.line_names = d.get('line_names') or self.line_names
        self._ts = time.time()
        return self.host

    def _vod_get(self, qs):
        """多节点轮询 + hex 自动解密，qs 形如 '?ac=list&class=tvplay&page=1'"""
        self._refresh()
        hosts = list(self.hosts) or ([self.host] if self.host else [])
        if self.host in hosts:
            hosts.remove(self.host)
            hosts.insert(0, self.host)
        last = None
        for attempt in range(2):
            for h in hosts:
                try:
                    txt = self._get('%s/api.php/localhost/vod/%s&tt=%d' % (h, qs, int(time.time())), timeout=20).strip()
                    if not txt:
                        raise ValueError('empty')
                    if HEX_RE.match(txt):
                        d = self._gw('decrypt_local', hex=txt).get('data')
                        return d if isinstance(d, dict) else {}
                    return json.loads(txt)
                except Exception as e:
                    last = e
            self._refresh(True)
        print('[影探] vod_get FAIL qs=%s err=%s' % (qs, last), file=sys.stderr)
        return {}

    def _decrypt_play(self, hexs):
        for i in range(2):
            try:
                d = self._gw('decrypt_play', hex=hexs).get('data') or {}
                if d.get('url'):
                    return d
            except Exception as e:
                print('[影探] decrypt_play FAIL %s' % e, file=sys.stderr)
            time.sleep(0.2)
        return {}

    # ── 首页/分类 ───────────────────────────────────────
    def homeContent(self, filter):
        return {'class': [{'type_id': c['type_id'], 'type_name': c['type_name']} for c in self.classes],
                'filters': {}}

    def homeVideoContent(self):
        try:
            d = json.loads(self._get('%s/api.php/localhost/recommend?tt=%d&type=1' % (self.host, int(time.time()))) or '{}')
            return {'list': [self._map_home(v) for v in (d.get('data') or [])][:30]}
        except Exception as e:
            print('[影探] home FAIL %s' % e, file=sys.stderr)
            return {'list': []}

    @staticmethod
    def _map_home(x):
        return {'vod_id': str(x.get('vod_id') or ''), 'vod_name': str(x.get('vod_name') or ''),
                'vod_pic': str(x.get('vod_pic') or ''), 'vod_remarks': str(x.get('vod_remarks') or '')}

    def categoryContent(self, tid, pg, filter, extend):
        try:
            d = self._vod_get('?ac=list&class=%s&page=%s' % (tid, pg))
            lst = [self._map_item(x, tid) for x in (d.get('data') or [])]
            lst = [x for x in lst if x]
            print('[影探] category %s p%s -> %d' % (tid, pg, len(lst)), file=sys.stderr)
            return {'list': lst, 'page': int(pg), 'pagecount': int(d.get('totalpage') or 1),
                    'limit': 20, 'total': int(d.get('videonum') or 0)}
        except Exception as e:
            print('[影探] category FAIL %s' % e, file=sys.stderr)
            return {'list': [], 'page': int(pg), 'pagecount': 0, 'limit': 20, 'total': 0}

    def _map_item(self, x, tid):
        m = re.search(r'ids=(\d+)', str(x.get('nextlink') or ''))
        if not m:
            return None
        return {'vod_id': m.group(1), 'vod_name': str(x.get('title') or ''),
                'vod_pic': str(x.get('pic') or ''), 'vod_remarks': str(x.get('state') or ''),
                'type_id': tid}

    # ── 搜索 ────────────────────────────────────────────
    def searchContent(self, key, quick, pg='1'):
        try:
            d = self._vod_get('?ac=list&wd=%s&page=%s' % (urllib.parse.quote(str(key)), pg))
            lst = [x for x in (self._map_item(v, '') for v in (d.get('data') or [])) if x]
            print('[影探] search %s -> %d' % (key, len(lst)), file=sys.stderr)
            return {'list': lst, 'page': int(pg)}
        except Exception as e:
            print('[影探] search FAIL %s' % e, file=sys.stderr)
            return {'list': [], 'page': int(pg)}

    # ── 详情 ────────────────────────────────────────────
    def detailContent(self, array):
        try:
            vid = str(array[0] if isinstance(array, (list, tuple)) else array).split('@')[0]
            hit = self._detail_cache.get(vid)
            if hit and time.time() - hit[0] < 600:
                return hit[1]
            d = self._vod_get('?ac=detail&ids=%s' % vid)
            if not d:
                return {'list': []}
            vl = d.get('videolist') or {}
            lines = sorted(vl.keys(), key=lambda k: -len(vl[k]))
            froms, urls = [], []
            for line in lines:
                eps = vl[line] or []
                froms.append(self.line_names.get(line, line))
                segs = []
                for i, ep in enumerate(eps):
                    title = str(ep.get('title') or '第%d集' % (i + 1))
                    segs.append('%s$%s@%s@%d' % (title, vid, line, i))
                urls.append('#'.join(segs))

            def s(v):
                return ','.join(str(i) for i in v) if isinstance(v, list) else ('' if v is None else str(v))

            vod = {'vod_id': str(d.get('id') or vid), 'vod_name': s(d.get('title')),
                   'vod_pic': s(d.get('img_url')), 'vod_remarks': s(d.get('trunk')),
                   'vod_year': s(d.get('pubtime')), 'vod_area': s(d.get('area')),
                   'vod_actor': s(d.get('actor')), 'vod_director': s(d.get('director')),
                   'vod_score': s(d.get('season_num')), 'type_name': s(d.get('type')),
                   'vod_content': s(d.get('intro')),
                   'vod_play_from': '$$$'.join(froms), 'vod_play_url': '$$$'.join(urls)}
            res = {'list': [vod]}
            self._detail_cache[vid] = (time.time(), res)
            print('[影探] detail %s lines=%d' % (vid, len(froms)), file=sys.stderr)
            return res
        except Exception as e:
            print('[影探] detail FAIL %s' % e, file=sys.stderr)
            return {'list': []}

    # ── 播放：vid@line@ep -> 现场解密成直链 ───────────────
    def playerContent(self, flag, id, vipFlags):
        vid = line = ''
        ep = 0
        try:
            parts = str(id).split('@')
            if len(parts) >= 3:
                vid, line, ep = parts[0], parts[1], int(parts[2])
            else:
                # 兜底：只给了集号，用第一线路
                vid = parts[0]
                d = self._vod_get('?ac=detail&ids=%s' % vid)
                vl = d.get('videolist') or {}
                line = sorted(vl.keys(), key=lambda k: -len(vl[k]))[0]
                ep = int(parts[1]) if len(parts) > 1 else 0
            d = self._vod_get('?ac=detail&ids=%s' % vid)
            eps = ((d.get('videolist') or {}).get(line) or [])
            if ep >= len(eps):
                ep = 0
            info = self._decrypt_play(eps[ep].get('url'))
            url = info.get('url') or ''
            header = dict(self.headers)
            hd = info.get('headers')
            if isinstance(hd, dict):
                header.update({k: v for k, v in hd.items() if v})
            if url:
                print('[影探] play %s@%s@%d -> %s' % (vid, line, ep, url[:60]), file=sys.stderr)
                return {'parse': 0, 'jx': 0, 'playUrl': '', 'url': url, 'header': header}
        except Exception as e:
            print('[影探] play FAIL %s' % e, file=sys.stderr)
        return {'parse': 0, 'jx': 0, 'playUrl': '', 'url': '', 'header': self.headers}

    def getName(self):
        return '影探直链'

    def isVideoFormat(self, url):
        return bool(re.search(r'\.(m3u8|mp4|flv|ts)(\?|$)', url or '', re.I))

    def manualVideoCheck(self):
        return False

    def localProxy(self, param):
        return None

    def destroy(self):
        pass
