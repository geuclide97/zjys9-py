import re, json, base64, requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

# 影探 CMS 直连蜘蛛（网页线路版 + 内置解析）
# 只保留可被解析的网页线路：腾讯 / BL线路(哔哩哔哩) / 爱奇艺 / 优酷
# 云线路（高码云 / 联通云 / 移动云 / 天翼云）的直链由影探服务端签发、900 秒过期，
# 脚本侧无法自签，因此不再展示，避免点开转圈后播放失败。
#
# 播放方式（改下面 JX_MODE 即可）：
#   'jx'   —— 脚本自己拼解析地址，不依赖宿主内置解析
#   'host' —— 把网页地址交给宿主 App 的解析引擎（默认，原来的 jx:1 写法）
JX_MODE = 'host'
# 注意：2026-11 实测，国内公共解析站（xmflv / aidouer / bljie / iztyy / ldygo 等）已全部关停，
# 因此默认走宿主解析。若你有自己的解析接口，把地址填进来并把 JX_MODE 改回 'jx'。
JX_APIS = []

class Spider:
    host = 'http://cms.lyyytv.cn'
    cmskey = 'wP5bvxoc3yv7FoBQENFZuAF0EUYr4LTy'
    keep_names = ('腾讯', 'BL线路', '哔哩哔哩', 'B站', '爱奇艺', '优酷', '芒果', '腾讯视频')

    def __init__(self):
        self.headers = {'User-Agent': 'okhttp/4.12.0'}

    def init(self, extend=''):
        if not getattr(self, 'headers', None):
            self.headers = {'User-Agent': 'okhttp/4.12.0'}

    # ---------- 通用 ----------
    def get(self, url, timeout=12):
        r = requests.get(url, headers=self.headers, timeout=timeout)
        r.encoding = 'utf-8'
        return r.json() if r.text.strip()[:1] in ('{', '[') else r.text

    def lvdou(self, text):
        if not isinstance(text, str) or not text.startswith('lvdou+'):
            return text
        try:
            c = AES.new(self.cmskey[:16].encode(), AES.MODE_CBC, self.cmskey[-16:].encode())
            return unpad(c.decrypt(base64.b64decode(text[6:])), 16).decode('utf-8')
        except Exception:
            return text

    # ---------- 影视猫接口 ----------
    def homeContent(self, filter=True):
        data = self.get('%s/api.php/app/nav?token=' % self.host)
        classes, filters = [], {}
        keys = ['class', 'area', 'lang', 'year', 'letter', 'by', 'sort']
        for item in data.get('list', []):
            classes.append({'type_id': item['type_id'], 'type_name': item['type_name']})
            ext = item.get('type_extend') or {}
            fs = []
            for k in keys:
                v = (ext.get(k) or '').strip()
                if v:
                    fs.append({'key': k, 'name': k, 'value': [{'n': x.strip(), 'v': x.strip()} for x in v.split(',') if x.strip()]})
            filters[str(item['type_id'])] = fs
        return {'class': classes, 'filters': filters}

    def homeVideoContent(self):
        data = self.get('%s/api.php/app/index_video?token=' % self.host)
        vids = []
        for g in data.get('list', []):
            vids.extend(g.get('vlist', []))
        return {'list': vids}

    def categoryContent(self, tid, pg=1, filter=False, extend=None):
        extend = extend or {}
        q = 'tid=%s&pg=%s&limit=18' % (tid, pg)
        for k in ('class', 'area', 'lang', 'year'):
            if extend.get(k):
                q += '&%s=%s' % (k, extend[k])
        return self.get('%s/api.php/app/video?%s' % (self.host, q))

    def searchContent(self, key, quick=False, pg=1):
        from urllib.parse import quote
        data = self.get('%s/api.php/app/search?text=%s&pg=%s' % (self.host, quote(str(key)), pg))
        for it in data.get('list', []):
            it.pop('type', None)
        return {'list': data.get('list', []), 'page': pg}

    def detailContent(self, ids):
        did = ids[0] if isinstance(ids, (list, tuple)) else ids
        data = self.get('%s/api.php/app/video_detail?id=%s' % (self.host, did))['data']
        shows, urls = [], []
        for line in data.get('vod_url_with_player', []):
            name = (line.get('name') or '').strip()
            if not self.keep_name(name):
                continue
            eps = []
            for seg in (line.get('url') or '').split('#'):
                if not seg:
                    continue
                u = seg.split('$', 0)[0] if '$' not in seg else seg.split('$', 1)[1]
                real = self.lvdou(u)
                if not real:
                    continue
                # 只保留 http(s) 网页地址
                if real.startswith('http') and 'lyyytv.cn/d/file' not in real:
                    eps.append('%s$%s' % (('第%02d集' % (len(eps) + 1)), real))
            if eps:
                shows.append(name)
                urls.append('#'.join(eps))
        data.pop('vod_url_with_player', None)
        data['vod_play_from'] = '$$$'.join(shows)
        data['vod_play_url'] = '$$$'.join(urls)
        return {'list': [data]}

    def keep_name(self, name):
        if not name:
            return False
        for k in self.keep_names:
            if k in name:
                return True
        return False

    def playerContent(self, flag, video_id, vipFlags=None):
        u = (video_id or '').strip()
        # 直链（mp4/m3u8/flv）直接放行
        if re.search(r'\.(mp4|m3u8|flv|mkv)(\?|$)', u, re.I) and self.likely_direct(u):
            return {'parse': 0, 'jx': 0, 'playUrl': '', 'url': u, 'header': self.headers}
        if JX_MODE == 'host':
            # 交给宿主解析引擎
            return {'parse': 0, 'jx': 1, 'playUrl': '', 'url': u, 'header': self.headers}
        # 自己拼解析接口
        from urllib.parse import quote
        jx = JX_APIS[0].format(quote(u, safe=''))
        return {'parse': 1, 'jx': 0, 'playUrl': jx, 'url': jx, 'header': self.headers}

    def likely_direct(self, url):
        # 影探 CMS 的云线路占位地址（ym4kjx.lyyytv.cn/d/file/...）实测 404，直接拦掉
        return 'lyyytv.cn/d/file' not in url

    def getName(self):
        return '影探'

    def isVideoFormat(self, url):
        return bool(re.search(r'\.(mp4|m3u8|flv)(\?|$)', url or ''))

    def manualVideoCheck(self):
        pass

    def localProxy(self, param):
        return None

    def destroy(self):
        pass
