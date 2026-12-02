# coding=utf-8
# 电影侠 TVBox 源脚本（修复版）
# 修复要点：
#   1. 站点已启用 cdndefend 浏览器校验（HTTP 850 + JS 挑战页），原版直接取到挑战页导致全部解析为空。
#      本版在 _get 内识别挑战页，按页面内嵌算法算出 cookie 后自动重试。
#   2. 原版分类（电影/连续剧/动漫/综艺纪录/短剧）依赖 vcache 签名接口做频道归类，该接口现已 429 限流，
#      且失败结果会被缓存 24 小时，导致分类全空。本版改为直接解析 /channel/N.html。
#   3. 取消对 pycryptodome、/sdcard 缓存文件的依赖，改为内存缓存，盒子端更稳。
import sys
import re
import time
import hashlib
import threading
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
import requests

sys.path.append('..')
try:
    from base.spider import Spider
except ImportError:
    class Spider(object):
        def fetch(self, url, headers=None, **kw):
            t = kw.pop('timeout', 20)
            r = requests.get(url, headers=headers, timeout=t, verify=False, **kw)
            r.encoding = 'utf-8'
            return r

_COOKIE_NAME = 'cdndefend_js_cookie'


def _solve_challenge(txt):
    """cdndefend 校验：找最小 i 使 sha1(c+i) 十六进制串在 2*int(c[0],16) 位起等于 b00b"""
    keys = re.findall(r"'([0-9A-Fa-f]{40})'", txt or '')
    for c in keys:
        try:
            pos = int(c[0], 16) * 2
        except ValueError:
            continue
        i = 0
        while i < 4000000:
            h = hashlib.sha1((c + str(i)).encode()).hexdigest()
            if h[pos:pos + 4] == 'b00b':
                return c + str(i), i
            i += 1
    return '', 0


_PIC_HOSTS = ('https://vres.jzxjlj.com', 'https://103.39.111.180:51050')
_PIC_CHECKER = 'https://vf.jzxjlj.com/vod_pc_static_dyxia/js/resourceDomainChecker.js'


class Spider(Spider):
    host = 'https://www.dyx00.com'
    pic_cdn = _PIC_HOSTS[0]     # 主站 /vod1/ 有防盗链，封面必须走 vres 图床
    ua = 'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36'
    skip = ('搜索', '百度', '搜狗', '神马', '360', 'baidu', 'google', 'sogou', 'kuaishou', '快手')
    wm = ('kkys', 'kekys', '可可影视')
    classes = [
        {'type_name': '今日更新', 'type_id': 'new'},
        {'type_name': '电影', 'type_id': '1'},
        {'type_name': '连续剧', 'type_id': '2'},
        {'type_name': '动漫', 'type_id': '3'},
        {'type_name': '综艺纪录', 'type_id': '4'},
        {'type_name': '短剧', 'type_id': '6'},
    ]
    filters = {}

    def init(self, extend=''):
        self._token = ''
        self._token_t = 0
        self._cache = {}
        self._dead = {}
        self._lock = threading.Lock()
        self._domain = re.sub(r'^https?://', '', self.host).split('/')[0]
        self._sess = None
        self._cookie = ''

    # ---------- 基础请求 ----------
    def _session(self):
        if self._sess is None:
            with self._lock:
                if self._sess is None:
                    s = requests.Session()
                    s.headers.update({
                        'User-Agent': self.ua,
                        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
                        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                    })
                    if self._cookie:
                        s.cookies.set(_COOKIE_NAME, self._cookie, domain=self._domain, path='/')
                    self._sess = s
        return self._sess

    def _get(self, u, timeout=10):
        h = {'Referer': self.host + '/'}
        s = self._session()
        for _try in range(3):
            try:
                r = s.get(u, headers=h, timeout=timeout, verify=False)
                r.encoding = 'utf-8'
            except Exception:
                time.sleep(0.3)
                continue
            t = r.text or ''
            if r.status_code != 850 and 'cdndefend' not in t[:800]:
                return t
            val, _i = _solve_challenge(t)
            if not val:
                return ''
            self._cookie = val
            s.cookies.set(_COOKIE_NAME, val, domain=self._domain, path='/')
        return ''

    def _clean(self, s):
        return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', unicodedata.normalize('NFKC', s or ''))).strip()

    def _is_wm(self, s):
        t = (s or '').lower()
        return any(w in t for w in self.wm)

    def _pic_host(self):
        """封面图床域名会换，从站点 resourceDomainChecker.js 现取，取不到用内置兜底"""
        hit = self._cache.get('__pic_host__')
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        host = ''
        try:
            js = self._get(_PIC_CHECKER, timeout=6)
            if js:
                m = re.findall(r'"?(https://[a-z0-9.\-]+(?::\d+)?)"?', js)
                if m:
                    host = m[0]
        except Exception:
            host = ''
        if not host:
            host = self.pic_cdn or _PIC_HOSTS[0]
        if host.startswith('http://'):
            host = 'https://' + host[7:]
        self._cache['__pic_host__'] = (time.time(), host.rstrip('/'))
        return host.rstrip('/')

    def _pic(self, p):
        if not p or 'logo_placeholder' in p:
            return ''
        p = p.strip()
        if p.startswith('//'):
            return 'https:' + p
        if p.startswith('http'):
            # 页面偶尔给死域名的绝对地址（如 vres.cyscyy.com），换回可用图床
            for bad in ('vres.cyscyy.com', '103.39.111.180:51050'):
                if bad in p:
                    tail = p.split(bad, 1)[1]
                    return self._pic_host() + tail
            return p
        if not p.startswith('/'):
            p = '/' + p
        return self._pic_host() + p

    def _memo(self, key, fn, ttl=300):
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = fn()
        self._cache[key] = (now, val)
        return val

    # ---------- 列表解析 ----------
    def _parse_items(self, html):
        out, seen = [], set()
        for m in re.finditer(r'<a[^>]*href="(/detail/(\d+)\.html)"[^>]*class="v-item"[^>]*>(.*?)</a>', html or '', re.S):
            vid, inner = m.group(2), m.group(3)
            if vid in seen:
                continue
            title = remark = ''
            for t in re.findall(r'class="v-item-title[^"]*"[^>]*>(.*?)</div>', inner, re.S):
                c = self._clean(t)
                if c and not self._is_wm(c):
                    title = c
                    break
            rb = re.search(r'class="v-item-bottom"[^>]*>(.*?)</div>', inner, re.S)
            if rb:
                remark = self._clean(rb.group(1))
            pic = ''
            for im in re.findall(r'data-original="([^"]+\.(?:jpg|png|webp|jpeg)[^"]*)"', inner):
                pic = self._pic(im)
                if pic:
                    break
            if title and pic:
                seen.add(vid)
                out.append({'vod_id': vid, 'vod_name': title, 'vod_pic': pic, 'vod_remarks': remark})
        return out

    def getName(self):
        return '电影侠'

    def homeContent(self, filter=False):
        # 首页给壳一批推荐位，别只返回空列表（否则首页一片空白）
        try:
            lst = (self.homeVideoContent() or {}).get('list') or []
        except Exception:
            lst = []
        return {'class': self.classes, 'filters': self.filters, 'list': lst[:40]}

    def homeVideoContent(self):
        html = self._get(self.host + '/')
        return {'list': self._parse_items(html) if html else []}

    # ---------- 分类 ----------
    def categoryContent(self, tid, pg=1, filter=False, extend=''):
        pg = int(pg or 1)
        key = str(tid)
        if key == 'new':
            html = self._memo('new_%d' % pg, lambda: self._get('%s/new/%d.html' % (self.host, pg), timeout=15))
            lst = self._parse_items(html) if html else []
            pc = 20 if lst else max(1, pg - 1)
            return {'page': pg, 'pagecount': pc, 'limit': 24, 'total': 24 * pc, 'list': lst}
        html = self._memo('ch_%s' % key, lambda: self._get('%s/channel/%s.html' % (self.host, key), timeout=15))
        lst = self._parse_items(html) if html else []
        return {'page': 1, 'pagecount': 1, 'limit': len(lst) or 48, 'total': len(lst), 'list': lst}

    # ---------- 详情 ----------
    def detailContent(self, ids):
        vid = str(ids[0])
        html = self._get('%s/detail/%s.html' % (self.host, vid), timeout=15)
        if not html:
            return {'list': []}
        vod = {'vod_id': vid}
        ts = re.search(r'class="detail-title"[^>]*>(.*?)</div>', html, re.S)
        parts = []
        if ts:
            for s in re.findall(r'<strong[^>]*>(.*?)</strong>', ts.group(1), re.S):
                c = self._clean(s)
                if c and not self._is_wm(c):
                    parts.append(c)
        vod['vod_name'] = ''.join(parts).strip()
        if not vod['vod_name']:
            m = re.search(r'<title>([^<]+?)(?:-|_|高清|免费)', html)
            vod['vod_name'] = self._clean(m.group(1)) if m else ''
        pic = ''
        for im in re.findall(r'data-original="([^"]+\.(?:jpg|png|webp|jpeg)[^"]*)"', html):
            pic = self._pic(im)
            if pic:
                break
        vod['vod_pic'] = pic
        vod['vod_remarks'] = vod['vod_year'] = vod['vod_area'] = vod['vod_director'] = vod['vod_actor'] = vod['vod_content'] = ''
        for label, content in re.findall(r'class="detail-info-row"[^>]*>.*?class="detail-info-row-side"[^>]*>(.*?)</div>.*?class="detail-info-row-main"[^>]*>(.*?)</div>', html, re.S):
            label = self._clean(label)
            content = self._clean(content)
            if '导演' in label:
                vod['vod_director'] = content
            elif '演员' in label or '主演' in label:
                vod['vod_actor'] = content
            elif '状态' in label:
                vod['vod_remarks'] = content
            elif '地区' in label:
                vod['vod_area'] = content
            elif '年份' in label:
                vod['vod_year'] = content
        dc = re.search(r'<meta\s+name="description"\s+content="([^"]+)"', html)
        vod['vod_content'] = self._clean(dc.group(1)) if dc else ''
        links = list(dict.fromkeys(re.findall(r'href="(/play/%s-\d+-\d+\.html)"' % vid, html)))
        pf, pu = [], []
        if links:
            ph = self._get(self.host + links[0])
            if ph:
                names = []
                for it in re.findall(r'<a[^>]*class="source-item[^"]*"[^>]*>(.*?)</a>', ph, re.S):
                    lb = re.search(r'source-item-label[^>]*>([^<]+)<', it)
                    sb = re.search(r'source-item-sublabel[^>]*>([^<]+)<', it)
                    lb = self._clean(lb.group(1)) if lb else ''
                    sb = self._clean(sb.group(1)) if sb else ''
                    names.append('%s(%s)' % (lb, sb) if lb and sb else (lb or '线路%d' % (len(names) + 1)))
                epl = re.findall(r'<div class="episode-list"[^>]*>(.*?)</div>', ph, re.S)
                lines = []
                for i, el in enumerate(epl[:len(names)]):
                    nm = names[i]
                    if self._is_wm(nm) or any(k in nm.lower() for k in self.skip):
                        continue
                    eps = []
                    for eu, ein in re.findall(r'<a[^>]*href="(/play/\d+-\d+-\d+\.html)"[^>]*>(.*?)</a>', el, re.S):
                        en = self._clean(ein) or '第%d集' % (len(eps) + 1)
                        eps.append('%s$%s' % (en, eu))
                    if eps:
                        lines.append((nm, '#'.join(eps)))
                if lines:
                    # 线路全留（只留「超清2」的话，它一挂整部片就播不了），
                    # 顺序：超清2/4K/蓝光高清优先，WJ线路 默认剔除（只剩它时保留）
                    def _rank(nm):
                        if '超清2' in nm:
                            return 0
                        if '4K' in nm or '蓝光(高清)' in nm:
                            return 1
                        if '蓝光' in nm:
                            return 2
                        if '高清' in nm:
                            return 3
                        return 4
                    lines.sort(key=lambda x: _rank(x[0]))
                    keep = [x for x in lines if 'WJ' not in x[0]] or lines
                    pf = [x[0] for x in keep]
                    pu = [x[1] for x in keep]
        vod['vod_play_from'] = '$$$'.join(pf)
        vod['vod_play_url'] = '$$$'.join(pu)
        return {'list': [vod]}

    # ---------- 搜索 ----------
    def _get_token(self):
        if not self._token or time.time() - self._token_t > 300:
            h = self._get(self.host + '/')
            m = re.search(r'name="t"[^>]*value="([^"]+)"', h or '')
            self._token = m.group(1) if m else ''
            self._token_t = time.time()
        return self._token

    def setToken(self, v):
        self._token = v or ''
        self._token_t = time.time()

    def _search_page(self, key, pg):
        tok = self._get_token()
        if not tok:
            return ''
        url = '%s/search?k=%s&t=%s' % (self.host, urllib.parse.quote(key, safe=''), urllib.parse.quote(tok, safe=''))
        if str(pg) != '1':
            url += '&page=%s' % pg
        return self._get(url, timeout=15)

    def _parse_search(self, html):
        videos, seen = [], set()
        if not html:
            return videos
        for m in re.finditer(r'<a[^>]*href="(/detail/(\d+)\.html)"[^>]*class="search-result-item"[^>]*>(.*?)</a>', html, re.S):
            vid, inner = m.group(2), m.group(3)
            if vid in seen:
                continue
            title = ''
            for attr in ('title', 'alt'):
                tm = re.search(r'%s="([^"]+)"' % attr, inner)
                if tm:
                    c = self._clean(tm.group(1))
                    if c and not self._is_wm(c):
                        title = c
                        break
            if not title:
                for t in re.findall(r'class="[^"]*search-result-item-title[^"]*"[^>]*>(.*?)</div>', inner, re.S):
                    c = self._clean(t)
                    if c and not self._is_wm(c):
                        title = c
                        break
            fb = re.search(r'class="search-result-item-footer"[^>]*>(.*?)</div>', inner, re.S)
            pic = ''
            for im in re.findall(r'data-original="([^"]+\.(?:jpg|png|webp|jpeg)[^"]*)"', inner):
                pic = self._pic(im)
                if pic:
                    break
            if title and pic:
                seen.add(vid)
                videos.append({'vod_id': vid, 'vod_name': title, 'vod_pic': pic, 'vod_remarks': self._clean(fb.group(1)) if fb else ''})
        return videos

    def searchContent(self, key, quick, pg='1'):
        html = self._search_page(key, pg)
        videos = self._parse_search(html)
        if not videos:
            # token 可能已失效，强制刷新后重试一次
            self._token = ''
            self._token_t = 0
            videos = self._parse_search(self._search_page(key, pg))
        return {'list': videos}

    # ---------- 播放 ----------
    def _probe(self, u):
        """直链探活：m3u8 看 EXTINF 头，mp4 看状态码。线路死链很多，必须先验再用"""
        if not u or not u.startswith('http'):
            return False
        now = time.time()
        hit = getattr(self, '_dead', {}).get(u)
        if hit and now - hit[1] < 300:
            return hit[0]
        ok = self._probe_raw(u)
        self._dead = getattr(self, '_dead', {})
        self._dead[u] = (ok, now)
        return ok

    def _probe_raw(self, u):
        try:
            r = self._session().get(u, timeout=3, verify=False)
            body = (r.text or '')[:2048]
            if '.m3u8' in u.split('?')[0].lower() or 'mpegurl' in (r.headers.get('Content-Type') or '').lower():
                return r.status_code == 200 and '#EXTM3U' in body
            return r.status_code in (200, 206)
        except Exception:
            return False

    @staticmethod
    def _src_from(html):
        m = re.search(r'playSource\s*=\s*\{[\s\S]*?src:\s*"([^"]+)"', html or '')
        if not m:
            m = re.search(r'playSource\s*\.\s*src\s*=\s*["\']([^"\']+)["\']', html or '')
        if not m:
            m = re.search(r'src\s*:\s*["\'](https?://[^"\']+\.(?:m3u8|mp4)[^"\']*)["\']', html or '', re.I)
        return (m.group(1).replace('\\/', '/') if m else '')

    def playerContent(self, flag, id, vipFlags=None):
        u = str(id)
        if not u.startswith('http'):
            u = self.host + u
        url = ''
        html = self._get(u)
        src = self._src_from(html)
        if src and self._probe(src):
            url = src
        if not url:
            # 当前线路解析不出或直链已死（如 142.248.* 那批超清2 节点），换同片其他线路
            vm = re.search(r'/play/(\d+)-', u)
            if vm:
                vid = vm.group(1)
                dh = self._get('%s/detail/%s.html' % (self.host, vid))
                cand = [lu for lu in re.findall(r'href="(/play/%s-\d+-\d+\.html)"' % vid, dh or '') if lu not in u]
                cand.sort(key=lambda x: 0 if any(k in x for k in ('-1-', '-2-', '-3-')) else 1)
                cand = cand[:6]
                if cand:
                    def _one(lu):
                        s2 = self._src_from(self._get(self.host + lu))
                        return s2 if (s2 and self._probe(s2)) else ''
                    with ThreadPoolExecutor(max_workers=min(4, len(cand))) as ex:
                        alive = [x for x in ex.map(_one, cand) if x]
                    if alive:
                        url = alive[0]
                    else:
                        # 全都不活时，至少给一个候选，别直接返回空
                        src2 = self._src_from(self._get(self.host + cand[0]))
                        url = src2
        return {'parse': 0, 'url': url, 'header': {'User-Agent': self.ua, 'Referer': self.host + '/'}}
