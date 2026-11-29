# -*- coding: utf-8 -*-
# 影探4K 融合版（鱼壳 webhtv 站点注入用 Python Spider）— 优化修复版
#
# 本版在"融合版"基础上做了实测驱动的修复（2026-11-28 逐项跑通验证）：
#
# 【搜索】本次重点修复
#   1) 搜索接口只返回一页（实测最多 20 条、忽略 pg/limit 参数），
#      旧版的 paginated() 在接口不给 pagecount 时会"凭空造"总页数，
#      导致 App 里第 2 页起永远是同一批结果、还能无限下拉。
#      → 搜索改为单页语义（page=1, pagecount=1），并跨页去重。
#   2) 关键词带空格/括号/·等符号时接口直接 0 结果（实测"庆 余年"、"庆余年(第二季)"=0），
#      → 增加归一化重试（全角转半角、去空白与标点）。
#   3) 接口搜不到时不再直接给空列表，
#      → 最后一级兜底：本地索引（首页推荐 + 各分类首页）按片名模糊匹配，
#        并把"完全匹配 > 前缀匹配 > 包含匹配"排序，能搜到接口搜不出的小众片。
#   4) 搜索异常时不再把异常抛给壳子（表现为"搜索失败"弹窗），改为吞掉并走兜底。
#
# 【其余修复】
#   5) CMS 请求最坏 3 次重试 × 12s × 5 域名 = 3 分钟卡死 → 加总预算 16s、重试降为 2 次。
#   6) 4K/网页解析源对 HTTP 500 的 pid（实测 1~4、12）每次都白等 → 一次即熔断，
#      且 500 不再被误判成"接口域名死亡"（域名在应答，只是该 pid 不适配这条链）。
#   7) pid 健康度改为落盘记忆：重启后不再从 pid1 重新扫（热启动 0.3s，冷启动 4~5s）。
#   8) 探活增加 Content-Type 判断：失效链常返回 200 + HTML"地址已失效"，
#      旧版只认 403/404，会把死链当活链缓存。
#   9) 缓存落盘改为临时文件 + 原子替换，避免进程被杀时把 JSON 写坏导致下次全丢。
#  10) init(extend) 支持配置：extend 可填 JSON（cms_domains/parse_apis/pid_min…），
#      或直接填一个 CMS 域名，换域名不用改文件。
#  11) 首页分类名里的垃圾名（如"②""③"）显示成"分类53"，不再污染筛选栏。
#
# 【本次新增：自主修复（Self-Repair）】
#  12) 自检：能主动体检 CMS 连通性 / 首页 / 解析源 / 缓存（self_diagnose）。
#  13) 自修：解析全败、CMS 全域名失败、定时自检失败时，自动解除熔断、撤销域名冷却、
#      清掉坏缓存、重置域名记忆，然后重试一次——不需要你手改文件或重启壳子。
#  14) 修复日志：每次修复的时间、触发原因、动作都写进 .yingtan4k_hosts.json，
#      用 health_report() 或 Spider.selfRepair() 随时查看。
#  15) 修复不会无限循环：一次播放只修一次、同类故障 60s 内不重复修；
#      只有"解析全败"才多花一次约 10s 的重试预算，正常播放不受影响。
#      手动入口：Spider.selfRepair()（强制修一次）、Spider.diagnose()（体检报告）。
#
# 【两层自愈：本文件只负责第一层】
#  L1（本文件）：规则自愈——解熔断、清坏缓存、重置域名记忆、重试一次，0 成本、当场完成。
#  L2（外挂代理）：L1 仍失败才升级——写 level=2 日志 + L1 现场快照，
#      由电脑/NAS 上的「影探4K-外挂自修代理.py」调模型出补丁、五道校验、回写文件，
#      成功后写 .repair_agent_ack.json 回执，同一指纹不再重复升级。
#      升级入口 _escalate()；等不及定时任务可把 LOCAL_AGENT_WAKE 改 True 就地唤醒代理。
#  注：L1 是规则化自愈，不调用大模型；只动缓存/熔断/域名状态，不删你的文件。
#
# 【两版融合（2026-11-28）】本版 = 强化融合版底座 + 简版的两项优点：
#   A) 解析并发竞速：可用 pid（含熔断半开复测）同时并发请求，
#      谁先返回有效播放地址用谁，冷启动最坏耗时从串行 18s 预算降到约 5s；
#      健康度记账仍在主线程完成，线程只做纯请求。
#   B) 4K 长缓存：云盘签名链有效期长，4K 解析结果缓存 24 小时，
#      每次播放前仍用 1 字节探活（含 Content-Type HTML 识别），失效立即重新换链；
#      网页临时链维持 5 秒短缓存不变。
#   另：热路径（解析/探活/CMS）改用全局 requests.Session 复用连接。
# 用法：把本文件放到手机 /sdcard/py/影探4K.py
#       站点配置 api 填 file:///sdcard/py/影探4K.py
import base64
import json
import os
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

try:
    from base.spider import Spider
except ImportError:
    import sys
    sys.path.append('..')
    from base.spider import Spider

KEY = 'yingtan4k'
HOST = 'http://cms.lyyytv.cn'
CMS_KEY = 'wP5bvxoc3yv7FoBQENFZuAF0EUYr4LTy'

# ---------------------------------------------------------------------------
# 解析接口（fys.lyyytv.cn 放映室）
#
# 历史 pid 变迁：3(亡) → 5/6(亡) → 7/8(亡) → 6/9 → 2026-11-28 实测 7(网页) / 9(4K) 可用
#   7 = 网页线路（腾讯/爱奇艺/芒果/优酷/B站 页面地址 → m3u8 临时链）
#   9 = 4K 直链（ym4kjx 下的 mp4/mkv → 联通云盘 / 华为云 / 天翼云直链）
# 1~4、12 号现在固定还 500，属于"不适配"，会一次就熔断，不再反复拖时间。
# 服务商换编号时池内自发现，所以仍然不写死。
# ---------------------------------------------------------------------------
PARSE_API = 'http://fys.lyyytv.cn/api/index?appid=10001&videoUrl='
PARSE_ID_MIN = 1
PARSE_ID_MAX = 20

# ---------------------------------------------------------------------------
# 备用域名池（防"换域名"）
# ---------------------------------------------------------------------------
CMS_DOMAINS = (HOST,)
PARSE_APIS = (PARSE_API,)
HOST_TRY_LIMIT = 5
HOST_FAIL_THRESHOLD = 2
HOST_COOLDOWN = 300

# 单源请求超时（秒）：坏源快速跳过
PARSE_TIMEOUT = 5
# 解析并发数：同时只发 2 个请求，避免触发服务商限流封 IP（热启动时命中健康源，仍很快）
PARSE_CONCURRENCY = 2
# 单次解析总预算（秒）
PARSE_BUDGET = 18
# 失败后的短退避（秒）
PARSE_BACKOFF = 0.15

# CMS 请求：单次超时 / 重试次数 / 整体预算（旧版没有总预算，最坏能卡 3 分钟）
CMS_TIMEOUT = 10
CMS_RETRIES = 2
CMS_BUDGET = 16

HEADERS = {'User-Agent': 'okhttp/4.12.0'}
# 解析请求/回源头：对齐 JS 的 PH，避免 gzip 花屏
PARSE_HEADERS = {'User-Agent': 'okhttp/4.12.0', 'Accept-Encoding': 'identity'}
# 全局 Session：复用 TCP 连接，解析竞速/探活/CMS 明显提速（urllib3 连接池线程安全）
SESSION = requests.Session()

# baidu.con 前缀加密常量（对齐 yt4k.js）
DEC_PREFIX = 'https://baidu.con/'

# ---------------------------------------------------------------------------
# 分级缓存 TTL（秒）
#   网页线路：临时 m3u8，TTL 必须比它短（实测 5s 内仍可播，60s 后已"地址已失效"）
#   4K 直链：云盘签名链有效期长 → 24 小时缓存 + 每次播放前探活（失效自动重新换链）
#   直链 HLS：短暂缓存
#   兜底链：短缓存
# ---------------------------------------------------------------------------
WEB_TTL = 5
K4_TTL = 24 * 3600
STREAM_TTL = 10
FALLBACK_TTL = 60
PROBE_TIMEOUT = 3
CACHE_MAX_ENTRIES = 500
CACHE_SAVE_INTERVAL = 10

# ---- 可选：远程热修配置（留空则完全使用本地内置值）----
#   {"parse_api": "http://fys.lyyytv.cn/api/index?appid=10001&videoUrl=",
#    "cms_domains": ["http://cms.lyyytv.cn"],
#    "parse_apis": ["http://fys.lyyytv.cn/api/index?appid=10001&videoUrl="],
#    "pid_min": 1, "pid_max": 20, "web_ttl": 5, "k4_ttl": 180, "parse_timeout": 5}
REMOTE_CONFIG_URL = ''
REMOTE_CONFIG_TTL = 600

# ---------------------------------------------------------------------------
# 自主修复（Self-Repair）
#   触发条件：解析全败 / CMS 全部域名失败 / 定时自检失败
#   修复动作：解除 pid 熔断 → 撤销域名冷却 → 清坏缓存与过期缓存 → 重置域名记忆
#   节流：两次修复至少隔 60 秒，单次进程最多 30 次，防止网络长时间故障时反复重试
# ---------------------------------------------------------------------------
REPAIR_MIN_INTERVAL = 60
REPAIR_LOG_MAX = 20
REPAIR_MAX_PER_SESSION = 30
REPAIR_RETRY_BUDGET = 10   # 修复后重试解析的预算（秒），不占用正常的 18s 预算
LOCAL_AGENT_WAKE = False   # 桌面/NAS 上想省掉定时任务时可改 True：L1 失败即就地唤醒外挂代理
SELF_CHECK_INTERVAL = 1800  # 定时自检间隔（秒），30 分钟
DIAG_TIMEOUT = 6

PAGE_LIMIT = 20
FILTER_NAMES = {
    'class': '类型', 'area': '地区', 'lang': '语言', 'year': '年份',
    'letter': '字母', 'by': '排序', 'sort': '顺序',
}
HOME_CACHE_TTL = 6 * 3600
LOCAL_INDEX_TTL = 6 * 3600

_BASE64_RE = re.compile(r'(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?')
_LDMAX_RE = re.compile(r'^https?://ldmax\.cooom/', re.I)
_MEDIA_RE = re.compile(r'\.(?:mp4|m3u8?|flv|avi|mkv|ts|mov|wmv|webm|m4v|mpd)$', re.I)
_STREAM_RE = re.compile(r'\.(?:m3u8?|mpd)$', re.I)
_4K_HOST_RE = re.compile(r'(?:^|\.)(?:ym4kjx|hd4kjx|sd4kjx|mm4kjx|mv4kjx|vk4kjx)\.lyyytv\.cn$', re.I)
# 归一化用：空格、全角空格与常见中英文标点
_PUNCT_RE = re.compile(r'[\s\u3000·・:：,，、。．.！!？?（）()【】\[\]{}<>《》"\'~～—\-_/|]+')
# 有实际信息量的字符（中文/字母/数字）
_WORD_RE = re.compile(u'[A-Za-z0-9\u4e00-\u9fff]')

_home_cache = {}
_play_cache = {}
_last_cache_save = 0.0
_local_index = {'exp': 0.0, 'items': []}
# 自主修复用：最近一次解析请求的样本（给自检拿去试探解析源）
_probe_sample = {'raw': '', 'kind': ''}
_repair_state = {'last': 0.0, 'count': 0}
_repair_log = []
_last_self_check = time.time()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def text(value):
    return '' if value is None else str(value).strip()


def page_of(value):
    m = re.match(r'\s*[+-]?\d+', '' if value is None else str(value))
    n = int(m.group(0)) if m else 0
    return max(1, n) if n else 1


def list_of(value):
    return value if isinstance(value, list) else []


def object_of(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def norm_key(value):
    """关键词归一化：全角转半角 → 转小写 → 去空白与标点。用于模糊搜索兜底。"""
    s = text(value)
    if not s:
        return ''
    chars = []
    for ch in s:
        code = ord(ch)
        if code == 0x3000:
            chars.append(' ')
        elif 0xFF01 <= code <= 0xFF5E:
            chars.append(chr(code - 0xFEE0))
        else:
            chars.append(ch)
    s = ''.join(chars).lower()
    return _PUNCT_RE.sub('', s)


def _step_state(updates):
    """把若干键写进同一个状态文件（读-改-写，失败静默）。"""
    path = _state_file_path()
    if not path or not updates:
        return
    try:
        data = {}
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = object_of(f.read()) or {}
            except Exception:
                data = {}
        data.update(updates)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 健康度 + 熔断（内置实现，不依赖外部自愈引擎）
# ---------------------------------------------------------------------------
class EndpointHealth(object):
    """每个解析源一个计分板：成功多的排前面；连续失败到阈值就熔断（冷却）。

    熔断只是"暂时不主动试"，冷却结束后自动参与轮询；
    全部熔断时仍会半开复测一次，避免误杀已恢复的源。
    """

    def __init__(self, endpoints, fail_threshold=2, cooldown=300):
        self.threshold = fail_threshold
        self.cooldown = cooldown
        self._s = {}
        for e in endpoints:
            self._s[e] = {'ok': 0, 'fail': 0, 'open_until': 0.0, 'last_ok': 0.0, 'last_fail': 0.0}

    def _slot(self, pid):
        return self._s.setdefault(
            pid, {'ok': 0, 'fail': 0, 'open_until': 0.0, 'last_ok': 0.0, 'last_fail': 0.0})

    def ok(self, pid, latency=0.0):
        s = self._slot(pid)
        s['ok'] += 1
        s['fail'] = 0
        s['open_until'] = 0.0
        s['last_ok'] = time.time()

    def fail(self, pid, weight=1):
        """weight>1 用于"确定不适配"的失败（如 HTTP 5xx），一次就熔断。"""
        s = self._slot(pid)
        s['fail'] += max(1, int(weight))
        s['last_fail'] = time.time()
        if s['fail'] >= self.threshold:
            s['open_until'] = time.time() + self.cooldown

    def available(self):
        now = time.time()
        items = [(pid, s) for pid, s in self._s.items() if s['open_until'] <= now]
        items.sort(key=lambda kv: (-kv[1]['ok'], kv[1]['fail'], -kv[1]['last_ok'], kv[0]))
        return [pid for pid, _ in items]

    def cooling(self):
        now = time.time()
        items = [(pid, s) for pid, s in self._s.items() if s['open_until'] > now]
        items.sort(key=lambda kv: kv[1]['open_until'])
        return [pid for pid, _ in items]

    def report(self):
        lines = []
        for pid in sorted(self._s):
            s = self._s[pid]
            state = ('熔断中(%ds)' % int(max(0, s['open_until'] - time.time()))
                     if s['open_until'] > time.time() else '可用')
            lines.append('pid%-2d ok=%d fail=%d %s' % (pid, s['ok'], s['fail'], state))
        return '\n'.join(lines)

    # --- 持久化：热启动不用再从 pid1 扫 ---
    def export(self):
        return dict((str(pid), {'ok': s['ok'], 'fail': s['fail']})
                    for pid, s in self._s.items())

    def load(self, data):
        if not isinstance(data, dict):
            return
        for key, val in data.items():
            try:
                pid = int(key)
            except (TypeError, ValueError):
                continue
            if not isinstance(val, dict):
                continue
            s = self._slot(pid)
            try:
                s['ok'] = max(s['ok'], int(val.get('ok') or 0))
                s['fail'] = max(s['fail'], int(val.get('fail') or 0))
            except (TypeError, ValueError):
                continue

    def reset(self):
        """自主修复用：解除全部熔断，让冷却中的源重新参与轮询。返回被解除的个数。"""
        now = time.time()
        n = 0
        for s in self._s.values():
            if s['open_until'] > now or s['fail'] >= self.threshold:
                n += 1
            s['open_until'] = 0.0
            s['fail'] = 0
        return n


class RemoteConfig(object):
    """极简远程配置：拿到 JSON 就覆盖默认项，拿不到就静默用本地值。

    注意：不会在 import 时发请求，只在真正取值时（且超过 TTL）才拉一次。
    """

    def __init__(self, url='', defaults=None, ttl=600):
        self.url = text(url)
        self.defaults = dict(defaults or {})
        self.ttl = ttl
        self._cfg = dict(self.defaults)
        self._updated = 0.0

    def refresh(self, force=False):
        if not self.url:
            return False
        now = time.time()
        if not force and now - self._updated < self.ttl:
            return False
        self._updated = now
        try:
            data = SESSION.get(self.url, timeout=8).json()
            if isinstance(data, dict) and data:
                merged = dict(self.defaults)
                merged.update(data)
                self._cfg = merged
                return True
        except Exception:
            pass
        return False

    def set_local(self, key, value):
        """本地覆盖（init 传入的 extend 配置用），同时改当前值与默认值，
        否则默认值只在"现有值里没有该键"时才生效。"""
        self._cfg[key] = value
        self.defaults[key] = value

    def get(self, key, default=None):
        self.refresh()
        if key in self._cfg and self._cfg[key] is not None:
            return self._cfg[key]
        return self.defaults.get(key, default)


_cfg = RemoteConfig(REMOTE_CONFIG_URL, {
    'parse_api': PARSE_API,
    'pid_min': PARSE_ID_MIN,
    'pid_max': PARSE_ID_MAX,
    'parse_timeout': PARSE_TIMEOUT,
    'web_ttl': WEB_TTL,
    'k4_ttl': K4_TTL,
}, ttl=REMOTE_CONFIG_TTL)


def _int_cfg(key, default, low=None, high=None):
    try:
        value = int(_cfg.get(key, default))
    except (TypeError, ValueError):
        return default
    if low is not None and value < low:
        return default
    if high is not None and value > high:
        return default
    return value


def _pid_pool():
    lo = _int_cfg('pid_min', PARSE_ID_MIN, 1, 99)
    hi = _int_cfg('pid_max', PARSE_ID_MAX, 1, 99)
    if hi < lo:
        lo, hi = hi, lo
    return tuple(range(lo, hi + 1))


_health_web = EndpointHealth(_pid_pool(), 2, 300)
_health_4k = EndpointHealth(_pid_pool(), 2, 300)


# ---------------------------------------------------------------------------
# 域名池：记住上次可用的域名优先用，其余按健康度轮换，全挂时派生兜底
# ---------------------------------------------------------------------------
class HostPool(object):
    PREFIXES = ('www', 'api', 'cms', 'fys', 'm', 'v')

    def __init__(self, name, urls, cfg_key='', state_file='', allow_derive=True):
        self.name = name
        self.cfg_key = cfg_key
        self.state_file = state_file
        self.allow_derive = allow_derive
        self._urls = [text(u) for u in urls if text(u)]
        self._s = {}
        self._good = ''

    def add(self, urls):
        """运行时追加候选域名（ini 配置 / 远程配置用）。"""
        for u in list_of(urls):
            u = text(u)
            if u and u not in self._urls:
                self._urls.append(u)

    def _slot(self, url):
        return self._s.setdefault(url, {'ok': 0, 'fail': 0, 'last_ok': 0.0, 'bad_until': 0.0})

    def ok(self, url):
        s = self._slot(url)
        s['ok'] += 1
        s['fail'] = 0
        s['bad_until'] = 0.0
        s['last_ok'] = time.time()
        if url != self._good:
            self._good = url
            self._save_state()

    def fail(self, url):
        s = self._slot(url)
        s['fail'] += 1
        if s['fail'] >= HOST_FAIL_THRESHOLD:
            s['bad_until'] = time.time() + HOST_COOLDOWN
            if url == self._good:
                self._good = ''
                self._save_state()

    def reset_bad(self):
        """自主修复用：撤销所有域名冷却并清零失败计数。返回被撤销的个数。"""
        now = time.time()
        n = 0
        for s in self._s.values():
            if s['bad_until'] > now:
                n += 1
            s['bad_until'] = 0.0
            s['fail'] = 0
        return n

    def forget_good(self):
        """自主修复用：忘掉"上次可用域名"，让候选重新按顺序轮换。"""
        if self._good:
            self._good = ''
            self._save_state()
            return True
        return False

    def good(self):
        return self._good

    def set_good(self, url):
        url = text(url)
        if url.startswith(('http://', 'https://')):
            self._good = url

    def _all(self):
        urls = list(self._urls)
        if self.cfg_key:
            extra = _cfg.get(self.cfg_key, None)
            if isinstance(extra, (list, tuple)):
                for u in extra:
                    u = text(u)
                    if u and u not in urls:
                        urls.append(u)
        return urls

    def _derive(self, sample):
        """从样本域名派生常见子域候选（仅在配置候选全部不可用时兜底）。"""
        try:
            parsed = urllib.parse.urlparse(text(sample))
        except Exception:
            return []
        host = parsed.hostname or ''
        parts = host.split('.')
        if len(parts) < 2:
            return []
        root = '.'.join(parts[-2:])
        out = []
        for pre in self.PREFIXES:
            if pre == parts[0]:
                continue
            url = '%s://%s.%s' % (parsed.scheme or 'http', pre, root)
            if parsed.path and parsed.path != '/':
                url += parsed.path
            if parsed.query:
                url += '?' + parsed.query
            out.append(url)
        return out

    def candidates(self, limit=None):
        base = self._all()
        if not base:
            return []
        now = time.time()
        ordered = []
        if self._good:
            ordered.append(self._good)
        rest = [u for u in base if u != self._good]
        rest.sort(key=lambda u: (self._slot(u)['bad_until'] > now,
                                 -self._slot(u)['ok'],
                                 self._slot(u)['fail'],
                                 -self._slot(u)['last_ok']))
        ordered.extend(rest)
        if self.allow_derive:
            for u in self._derive(base[0]):
                if u not in ordered:
                    ordered.append(u)
        limit = HOST_TRY_LIMIT if limit is None else limit
        return ordered[:max(1, limit)]

    def report(self):
        lines = ['%s（上次可用：%s）' % (self.name, self._good or '无')]
        for url in self._all():
            s = self._slot(url)
            state = '冷却中' if s['bad_until'] > time.time() else '可用'
            lines.append('  %s ok=%d fail=%d %s' % (url, s['ok'], s['fail'], state))
        return '\n'.join(lines)

    def _save_state(self):
        _step_state({'%s_good' % self.name: self._good})

    def load_state(self):
        path = self.state_file
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = object_of(f.read()) or {}
            self.set_good(text(data.get('%s_good' % self.name)))
        except Exception:
            pass


def _state_file_path():
    try:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), '.yingtan4k_hosts.json')
    except Exception:
        return ''


def _fail_log_path():
    base = _state_file_path()
    return os.path.join(os.path.dirname(base), '.yingtan4k_errorlog.jsonl') if base else ''


def _record_failure(where, err, extra=None, level=1):
    """
    结构化失败日志（外挂自修代理读它来判断要不要让模型改代码）。
    一行一个 JSON，字段：t / level / where / msg / tb / ctx。
      level=1 → L1 规则自愈就处理完了，仅供排查；
      level=2 → L1 已尽力仍失败，请外挂代理（模型）接手。
    单文件超过 300KB 自动滚动为 .1 备份，只留一份，避免塞满手机存储。
    """
    path = _fail_log_path()
    if not path:
        return
    try:
        import traceback
        rec = {
            't': int(time.time()),
            'level': int(level),
            'where': text(where)[:40],
            'msg': text(err)[:400],
            'tb': (traceback.format_exc() or '')[-1500:] if err is not None and not isinstance(err, str) else '',
            'ctx': extra if isinstance(extra, dict) else {},
        }
        try:
            if os.path.exists(path) and os.path.getsize(path) > 300 * 1024:
                os.replace(path, path + '.1')
        except Exception:
            pass
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


_cms_hosts = HostPool('cms', CMS_DOMAINS, 'cms_domains', _state_file_path())
_parse_hosts = HostPool('parse', PARSE_APIS, 'parse_apis', _state_file_path())


def _cms_base(url):
    url = text(url)
    if not url:
        return ''
    if not url.startswith(('http://', 'https://')):
        url = 'http://' + url
    return url.rstrip('/')


def _api_base(url):
    url = text(url)
    if not url:
        return ''
    if not url.startswith(('http://', 'https://')):
        url = 'http://' + url
    if 'videoUrl=' in url:
        return url
    return url.rstrip('/') + '/api/index?appid=10001&videoUrl='


# ---------------------------------------------------------------------------
# 缓存：分级 TTL + 落盘（原子写）+ 长 TTL 源的使用前探活
# ---------------------------------------------------------------------------
def _cache_file_path():
    try:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), '.yingtan4k_play_cache.json')
    except Exception:
        return ''


def load_play_cache():
    path = _cache_file_path()
    if not path:
        return
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    now = time.time()
    for key, item in data.items():
        try:
            if isinstance(item, dict):
                exp, url = float(item.get('exp') or 0), text(item.get('url'))
                pid = item.get('pid') if isinstance(item.get('pid'), int) else None
                kind = text(item.get('kind')) or 'web'
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                exp, url = float(item[0]), text(item[1])
                pid = item[2] if len(item) >= 3 and isinstance(item[2], int) else None
                kind = 'web'
            else:
                continue
            if exp > now and url:
                _play_cache[text(key)] = {'exp': exp, 'url': url, 'pid': pid, 'kind': kind}
        except Exception:
            continue


def save_play_cache(force=False):
    """写回本地文件：节流 + 只存未过期条目 + 条数上限 + 原子替换。"""
    global _last_cache_save
    now = time.time()
    if not force and now - _last_cache_save < CACHE_SAVE_INTERVAL:
        return
    _last_cache_save = now
    path = _cache_file_path()
    if not path:
        return
    try:
        alive = {}
        for key, item in list(_play_cache.items()):
            if item['exp'] > now and item['url']:
                alive[key] = item
        if len(alive) > CACHE_MAX_ENTRIES:
            ordered = sorted(alive.items(), key=lambda kv: kv[1]['exp'], reverse=True)[:CACHE_MAX_ENTRIES]
            alive = dict(ordered)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(alive, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass
    # 顺手把 pid 健康度落盘，重启后热启动
    try:
        _step_state({
            'pid_web': _health_web.export(),
            'pid_4k': _health_4k.export(),
        })
    except Exception:
        pass


def probe_alive(url):
    """轻量探活：Range 只取 1 字节，3 秒超时。

    失效判定：403/404/405/410，或返回 200 但内容是 HTML（云盘/解析商常见
    "地址已失效"页面，旧版会把这种死链当成活链缓存）。
    探测本身网络异常时视为有效，避免网络抖动误杀好缓存。
    """
    if not is_http_url(url):
        return False
    try:
        rsp = SESSION.get(url, headers=dict(PARSE_HEADERS, Range='bytes=0-1'),
                          timeout=PROBE_TIMEOUT, allow_redirects=True, stream=True)
        code = rsp.status_code
        alive = code not in (403, 404, 405, 410)
        ctype = text(rsp.headers.get('Content-Type')).lower()
        if alive and 'html' in ctype:
            alive = False
        rsp.close()
        return alive
    except Exception:
        return True


def get_cached(key, kind):
    item = _play_cache.get(key)
    if not item:
        return None
    if item['exp'] <= time.time() or not item['url']:
        _play_cache.pop(key, None)
        return None
    if item['kind'] == '4k' and kind == '4k' and not probe_alive(item['url']):
        print('影探4K：4K 缓存直链已失效，作废缓存并重新换链')
        _play_cache.pop(key, None)
        save_play_cache(force=True)
        return None
    return item['url']


def put_cache(key, url, kind, pid=None, ttl=None):
    if not key or not url:
        return
    if ttl is None:
        ttl = {'web': WEB_TTL, '4k': K4_TTL, 'stream': STREAM_TTL, 'fallback': FALLBACK_TTL}.get(kind, WEB_TTL)
    _play_cache[key] = {'exp': time.time() + ttl, 'url': url, 'pid': pid, 'kind': kind}
    save_play_cache()


def purge_cache():
    """清掉内存里已过期的缓存条目，返回清理条数（自主修复用）。"""
    now = time.time()
    dead = [k for k, v in list(_play_cache.items()) if v.get('exp', 0) <= now or not v.get('url')]
    for k in dead:
        _play_cache.pop(k, None)
    if dead:
        save_play_cache(force=True)
    return len(dead)


def drop_cache_for(raw):
    """按原始地址作废单条缓存（自主修复用），返回是否真的删掉了。"""
    if not raw:
        return False
    item = _play_cache.pop(raw, None)
    if item:
        save_play_cache(force=True)
    return bool(item)


# ---------------------------------------------------------------------------
# 网络请求
# ---------------------------------------------------------------------------
def get_json(url, headers=None, timeout=12, retries=CMS_RETRIES):
    """取 JSON：偶发 5xx / 网关空响应时短退避重试，重试次数可配。"""
    headers = HEADERS if headers is None else headers
    last = ''
    for attempt in range(max(1, retries)):
        if attempt:
            time.sleep(0.3 * attempt)
        try:
            rsp = SESSION.get(url, headers=headers, timeout=max(2, timeout), allow_redirects=True)
            if rsp.status_code >= 500:
                last = 'HTTP %s' % rsp.status_code
                continue
            data = object_of(rsp.text)
            if data:
                return data
            last = 'HTTP %s 空响应' % rsp.status_code
        except Exception as e:
            last = '%s: %s' % (e.__class__.__name__, str(e)[:60])
    raise Exception('影探4K：接口未返回有效 JSON（%s）' % last)


def _cms_once(path, query):
    """单轮 CMS 尝试：域名池轮换 + 总预算。

    返回 (data, last_error_text, business_error)。business_error 不为 None 表示
    域名是通的，只是接口回了业务错误码（这种情况不触发自主修复，直接抛给上层）。
    """
    last = ''
    deadline = time.time() + CMS_BUDGET
    for base in _cms_hosts.candidates():
        base = _cms_base(base)
        if not base:
            continue
        remain = deadline - time.time()
        if remain <= 1.5:
            last = last or '预算用尽'
            break
        try:
            data = get_json('%s/api.php/app/%s?%s' % (base, path, query),
                            timeout=min(CMS_TIMEOUT, remain), retries=CMS_RETRIES)
        except Exception as e:
            last = '%s → %s' % (base, str(e)[:70])
            _cms_hosts.fail(base)
            continue
        _cms_hosts.ok(base)
        code = data.get('code')
        if code is not None:
            try:
                ok = int(code) in (1, 200)
            except (TypeError, ValueError):
                ok = False
            if not ok:
                return None, last, Exception('影探4K：CMS 请求失败（code=%s）' % code)
        return data, '', None
    return None, last, None


def cms(path, params=None):
    """CMS 请求：域名池轮换 + 总预算；全部域名失败时自主修复一次再重试。

    只要域名连得上、返回合法 JSON 就算健康；code 业务错误只报错、不拉黑域名。
    """
    params = params or {}
    query = urllib.parse.urlencode(params)
    data, last, err = _cms_once(path, query)
    if data is not None:
        return data
    if err is not None:
        raise err
    if self_repair('CMS 全部域名失败'):
        data, last2, err2 = _cms_once(path, query)
        if data is not None:
            return data
        if err2 is not None:
            raise err2
        last = last2 or last
    _escalate('cms', last, {'path': path, 'query': query})
    raise Exception('影探4K：CMS 域名全部不可用（%s）' % last)


# ---------------------------------------------------------------------------
# 自主修复（Self-Repair）：自检 → 解除熔断/清坏缓存/重置域名记忆 → 重试一次
#   说明：这是规则化自愈，不调用任何大模型；只动运行期状态，不删用户文件。
# ---------------------------------------------------------------------------
def _diag_cms():
    """轻量体检 CMS：直接打一次 nav，返回 (是否正常, 耗时毫秒, 错误)。"""
    t0 = time.time()
    base = _cms_base((_cms_hosts.candidates(1) or [HOST])[0])
    if not base:
        return False, 0, '无可用候选域名'
    try:
        data = get_json('%s/api.php/app/nav?token=' % base, timeout=DIAG_TIMEOUT, retries=1)
    except Exception as e:
        return False, int((time.time() - t0) * 1000), '%s: %s' % (e.__class__.__name__, str(e)[:60])
    if not list_of(data.get('list')):
        return False, int((time.time() - t0) * 1000), '导航为空'
    return True, int((time.time() - t0) * 1000), ''


def _diag_parse():
    """轻量体检解析源：拿最近一次真实播放地址，用当前最优 pid 试一次，返回 (是否可用, 说明)。"""
    sample, kind = _probe_sample.get('raw', ''), _probe_sample.get('kind', '')
    if not sample or kind not in ('web', '4k'):
        return False, '暂无样本（还没播放过）'
    health = _health_4k if kind == '4k' else _health_web
    pids = health.available()[:2]
    for pid in pids:
        api = (_parse_hosts.candidates(1) or [PARSE_API])[0]
        resolved, reason, responded = parse_one(sample, pid, api)
        if resolved:
            return True, 'pid %d 可用' % pid
    return False, 'pid %s 均未解出' % (pids or '无')


def self_diagnose(deep=False):
    """主动体检：CMS、缓存、解析源（deep=True 时用真实样本试探）。返回报告 dict。"""
    report = {}
    ok, ms, err = _diag_cms()
    report['cms'] = {'ok': ok, 'ms': ms, 'err': err}
    now = time.time()
    alive = [v for v in _play_cache.values() if v.get('exp', 0) > now]
    report['cache'] = {
        'total': len(_play_cache),
        'alive': len(alive),
        'expired': len(_play_cache) - len(alive),
        '4k': len([v for v in alive if v.get('kind') == '4k']),
    }
    report['pids'] = {
        'web_ok': sum(1 for s in _health_web._s.values() if s['ok'] > 0),
        '4k_ok': sum(1 for s in _health_4k._s.values() if s['ok'] > 0),
        'web_cooling': len(_health_web.cooling()),
        '4k_cooling': len(_health_4k.cooling()),
    }
    if deep:
        probe_ok, probe_msg = _diag_parse()
        report['parse'] = {'ok': probe_ok, 'msg': probe_msg}
    return report


def _record_repair(trigger, actions):
    global _repair_log
    item = {'t': time.strftime('%Y-%m-%d %H:%M:%S'), 'trigger': text(trigger),
            'actions': list(actions)}
    _repair_log.append(item)
    _repair_log = _repair_log[-REPAIR_LOG_MAX:]
    try:
        _step_state({'repair_log': _repair_log})
    except Exception:
        pass


def self_repair(trigger='auto', raw='', kind='', force=False):
    """自主修复：解除熔断 → 撤销域名冷却 → 清坏缓存/过期缓存 → 重置域名记忆 → 复查。

    返回 True 表示真的执行了修复动作（调用方据此决定是否重试一次）。
    节流：默认 60 秒内只修一次、单进程最多 30 次，避免网络长时间故障时打到接口上。
    """
    now = time.time()
    if not force and now - _repair_state['last'] < REPAIR_MIN_INTERVAL:
        return False
    if not force and _repair_state['count'] >= REPAIR_MAX_PER_SESSION:
        return False
    _repair_state['last'] = now
    _repair_state['count'] += 1

    actions = []
    try:
        n_pid = _health_web.reset() + _health_4k.reset()
        if n_pid:
            actions.append('解除 %d 个解析源熔断' % n_pid)
        n_host = _cms_hosts.reset_bad() + _parse_hosts.reset_bad()
        if n_host:
            actions.append('撤销 %d 个域名冷却' % n_host)
        if raw and kind:
            if drop_cache_for(raw):
                actions.append('清除该链路的坏缓存')
        n_cache = purge_cache()
        if n_cache:
            actions.append('清理 %d 条过期缓存' % n_cache)
        ok, ms, err = _diag_cms()
        if ok:
            actions.append('CMS 复查正常（%dms）' % ms)
        else:
            # 域名确实不可达：忘掉"上次可用域名"，让下一轮重新轮换/派生候选
            if _cms_hosts.forget_good() or _parse_hosts.forget_good():
                actions.append('撤销域名记忆，下一轮重新轮换')
            actions.append('CMS 复查仍失败（%s）' % (err or '未知'))
    except Exception as e:
        actions.append('修复过程中异常：%s' % str(e)[:60])

    _record_repair(trigger, actions)
    print('影探4K 自主修复[%s]：%s' % (trigger, '；'.join(actions) or '无可修复项'))
    return bool(actions)


def repair_report():
    """修复日志的可读输出（配合 health_report 使用）。"""
    if not _repair_log:
        return '暂无自主修复记录'
    lines = ['自主修复记录（近 %d 次，累计触发 %d 次）：' % (len(_repair_log), _repair_state['count'])]
    for item in _repair_log:
        lines.append('  [%s] %s → %s' % (item['t'], item['trigger'], '；'.join(item['actions'])))
    return '\n'.join(lines)


def _note_probe_sample(raw, kind):
    """记录最近一条待解析的真实地址，供自检复用（不落盘）。"""
    if raw and kind in ('web', '4k'):
        _probe_sample['raw'] = raw
        _probe_sample['kind'] = kind


def _maybe_self_check():
    """定时自检：默认 30 分钟一次，发现 CMS 不通就顺手修复。失败不影响播放。"""
    global _last_self_check
    now = time.time()
    if now - _last_self_check < SELF_CHECK_INTERVAL:
        return
    _last_self_check = now
    try:
        ok, ms, err = _diag_cms()
        if not ok:
            self_repair('定时自检失败')
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 第二层自愈：升级到外挂代理（L1 规则修复救不了才走这里）
#   链路：L1 规则自愈 + 重试 → 仍失败 → 带 L1 现场快照写 level=2 日志
#        → 电脑/NAS 上的 repair agent 读日志、调模型出补丁、五道校验、回写
#        → 代理写 .repair_agent_ack.json 回执，脚本下次见到同一指纹就不再重复升级
# ---------------------------------------------------------------------------
def _ack_path():
    base = _state_file_path()
    return os.path.join(os.path.dirname(base), '.repair_agent_ack.json') if base else ''


def _load_ack():
    path = _ack_path()
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = object_of(f.read()) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fail_fingerprint(where, msg):
    """与代理端 fingerprint() 保持一致的算法，决定"同一故障"的判定。"""
    s = re.sub(r'https?://\S+', '<url>', text(msg)[:200])
    s = re.sub(r'\d+', '#', s)
    return '%s|%s' % (text(where), s[:80])


def _l1_snapshot(kind=''):
    """把 L1 的现场交给 L2：模型据此判断"是代码 bug 还是源本身挂了"。"""
    try:
        return {
            'repairs': _repair_state.get('count', 0),
            'last_repair': int(_repair_state.get('last', 0) or 0),
            'pid_web': _health_web.report()[:300],
            'pid_4k': _health_4k.report()[:300],
            'cms_hosts': _cms_hosts.report()[:300],
            'parse_hosts': _parse_hosts.report()[:300],
            'cached': len(_play_cache),
            'kind': kind,
        }
    except Exception:
        return {'kind': kind}


def _escalate(where, err, extra=None, raw='', kind=''):
    """L1 失败后的升级动作：写 level=2 日志给外挂代理。返回是否升级成功。"""
    fp = _fail_fingerprint(where, str(err))
    ack = _load_ack()
    hit = ack.get(fp)
    if hit:
        print('影探4K：该故障已有修复回执（%s），不再重复升级' % (hit.get('ts') or hit.get('version') or '已修'))
        return False
    payload = dict(extra or {})
    payload['level'] = 2
    payload['fp'] = fp
    payload['l1'] = _l1_snapshot(kind)
    payload['raw'] = text(raw)[:300]
    _record_failure(where, err, payload, level=2)
    print('影探4K：已升级到第二层（外挂代理），等待模型修复 → %s' % fp[:50])
    _maybe_wake_agent()
    return True


def _maybe_wake_agent():
    """
    若外挂代理就在同目录、且当前不是手机壳子环境，顺手唤醒它跑一轮（--once）。
    默认关闭：手机端没有 shell，硬调只会报错；桌面/NAS 上想省掉定时任务再打开。
    """
    if not LOCAL_AGENT_WAKE:
        return
    try:
        import subprocess
        base = _state_file_path()
        agent = os.path.join(os.path.dirname(base), '影探4K-外挂自修代理.py')
        if not os.path.exists(agent):
            return
        subprocess.Popen([sys.executable, agent, '--once'],
                         cwd=os.path.dirname(agent),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass



# ---------------------------------------------------------------------------
# 解密
# ---------------------------------------------------------------------------
def decode_base64(value):
    clean = re.sub(r'\s+', '', text(value))
    if not clean or not _BASE64_RE.fullmatch(clean):
        return None
    try:
        return base64.b64decode(clean)
    except Exception:
        return None


def decrypt_lvdou(value):
    """对齐 JS decUrlOne：lvdou+ → 前16 key/后16 iv AES/CBC/PKCS7"""
    original = text(value)
    if not original.startswith('lvdou+'):
        return original
    if not CMS_KEY:
        return original
    try:
        encrypted = decode_base64(original[6:])
        if not encrypted:
            return original
        key = CMS_KEY[:16].encode('utf-8')
        iv = CMS_KEY[16:32].encode('utf-8') if len(CMS_KEY) >= 32 else key
        cipher = AES.new(key, AES.MODE_CBC, iv)
        plain = unpad(cipher.decrypt(encrypted), AES.block_size)
        result = plain.decode('utf-8', errors='replace').strip()
        if result.startswith('http'):
            return result
    except Exception:
        pass
    return original


def is_http_url(value):
    try:
        parsed = urllib.parse.urlparse(text(value))
        return parsed.scheme in ('http', 'https') and bool(parsed.netloc)
    except Exception:
        return False


def is_ldmax_url(value):
    return bool(_LDMAX_RE.match(text(value)))


def decrypt_ldmax(value, depth=0):
    if depth > 5:
        return ''
    url = text(value)
    decoded = decode_base64(url)
    if decoded:
        url = re.sub(r'\s+', '', decoded.decode('utf-8', errors='replace'))
    if not is_ldmax_url(url):
        return url
    path = _LDMAX_RE.sub('', url)
    if len(path) <= 16:
        return ''
    try:
        key = path[:16][::-1].encode('utf-8')
        encrypted = decode_base64(path[16:])
        if not encrypted or len(encrypted) % 16:
            return ''
        cipher = AES.new(key, AES.MODE_CBC, key)
        plain = bytearray(cipher.decrypt(encrypted))
        pad = plain[-1]
        if 0 < pad <= 16:
            del plain[-pad:]
        result = bytes(plain).decode('utf-8', errors='replace').strip()
        return decrypt_ldmax(result, depth + 1) if is_ldmax_url(result) else result
    except Exception:
        return ''


def find_url(value):
    """对齐 JS findUrl：从解析响应 JSON 中挑出 url/playUrl/link/data.url"""
    if not isinstance(value, dict):
        return ''
    for key in ('url', 'playUrl', 'link'):
        v = value.get(key)
        if v:
            return text(v)
    return find_url(value.get('data'))


def resolve_parse(body):
    """
    对齐 JS resolveParse，兼容新旧两种响应：
      新版：{"code":202,"cache":true,"url":"https://baidu.con/密文"}（code 200/202 都算成功）
      旧版：{"data":{"url":...}} 或直接返回密文串
    解密：https://baidu.con/ 前缀 → 前16位当 key=iv，余下 base64 密文 AES/CBC/PKCS7
    """
    body = text(body)
    if not body:
        return ''

    candidate = body
    if body.startswith('{'):
        try:
            parsed = json.loads(body)
            found = find_url(parsed)
            if found:
                candidate = found
        except Exception:
            pass
    # 去掉可能包裹的引号/空白
    candidate = candidate.strip().strip('"\'')

    if candidate.startswith(DEC_PREFIX):
        rest = candidate[len(DEC_PREFIX):]
        if len(rest) <= 16:
            return ''
        key = rest[:16].encode('utf-8')
        cipher_b64 = rest[16:]
        try:
            encrypted = base64.b64decode(cipher_b64, validate=False)
            cipher = AES.new(key, AES.MODE_CBC, key)
            plain = unpad(cipher.decrypt(encrypted), AES.block_size)
            result = plain.decode('utf-8', errors='replace').strip()
            if result.startswith('http'):
                return result
        except Exception:
            pass
        try:
            raw = cipher_b64.encode('latin-1', errors='ignore')
            if raw and len(raw) % 16 == 0:
                cipher = AES.new(key, AES.MODE_CBC, key)
                plain = unpad(cipher.decrypt(raw), AES.block_size)
                result = plain.decode('utf-8', errors='replace').strip()
                if result.startswith('http'):
                    return result
        except Exception:
            pass
        return ''

    return candidate


# ---------------------------------------------------------------------------
# 解析主流程：单源请求 + 健康度级联 + 全源预算
# ---------------------------------------------------------------------------
def parse_one(raw, pid, api=None):
    """单请求单源：返回 (解出的地址, 失败原因, 接口域名是否有应答)。

    第 3 项区分"网络不通/域名死了"与"域名活着但这条 pid 不适配该链"，
    后者不应该把整个域名拉黑。
    """
    api = _api_base(api) if api else _api_base((_parse_hosts.candidates(1) or [PARSE_API])[0])
    if not api:
        api = PARSE_API
    timeout = _int_cfg('parse_timeout', PARSE_TIMEOUT, 2, 30)
    target = '%s%s&parsesId=%d' % (api, urllib.parse.quote(raw, safe="!'()*"), pid)
    try:
        rsp = SESSION.get(target, headers=PARSE_HEADERS, timeout=timeout)
    except Exception as e:
        return '', '%s: %s' % (e.__class__.__name__, str(e)[:60]), False
    # 收到任何 HTTP 状态码都说明域名在应答（500/403 是"该源不适配"，不是域名死亡）
    if rsp.status_code != 200:
        return '', 'HTTP %s' % rsp.status_code, True
    body = text(rsp.text)
    if not body:
        return '', '空响应', True
    try:
        resolved = resolve_parse(body)
    except Exception as e:
        return '', '解码异常 %s' % str(e)[:40], True
    if resolved and resolved.startswith('http'):
        return resolved, '', True
    return '', '响应无效(%s)' % body[:60].replace('\n', ' '), True


def resolve_cascade(raw, kind, budget=None):
    """
    两级级联解析：域名池 × pid 池。
      1) 外层轮换解析接口域名（上次可用的优先），内层按健康度轮换 pid；
      2) 命中即记账（域名 + pid 都加分）并返回；
      3) 某个域名下有应答但 pid 全灭 → 该域名健康，换域名也没用，收手；
      4) 未熔断的 pid 试完仍不行，再半开复测一次熔断中的 pid；
      5) 全程受 PARSE_BUDGET 约束，到点收手并返回逐源失败原因。
    返回 (播放地址, 失败原因列表)；地址为空串表示全败。
    """
    if not raw:
        return '', []
    health = _health_4k if kind == '4k' else _health_web
    for pid in _pid_pool():
        health._slot(pid)

    reasons = []
    deadline = time.time() + (PARSE_BUDGET if budget is None else budget)
    pid_pool = list(_pid_pool())
    api_alive = [False]

    def attempt(pid, api, tag):
        """健康度记账（只在主线程调用，线程函数见 _race_one）。"""
        t0 = time.time()
        resolved, reason, responded = parse_one(raw, pid, api)
        if responded:
            api_alive[0] = True
        if resolved:
            health.ok(pid, time.time() - t0)
            return resolved
        # HTTP 5xx/403 说明这个 pid 对这条链根本不提供服务，一次就熔断，别反复白等
        weight = 2 if reason.startswith(('HTTP 5', 'HTTP 4')) else 1
        health.fail(pid, weight)
        reasons.append('%spid%d:%s' % (tag, pid, reason))
        return ''

    def _race_one(pid, api):
        """线程内纯请求，不碰共享状态。"""
        t0 = time.time()
        resolved, reason, responded = parse_one(raw, pid, api)
        return pid, resolved, reason, responded, time.time() - t0

    apis = _parse_hosts.candidates() or [PARSE_API]
    for index, api in enumerate(apis):
        if time.time() > deadline:
            reasons.append('预算用尽，剩余 %d 个接口域名未试' % (len(apis) - index))
            break
        api = _api_base(api)
        if not api:
            continue
        tag = '' if len(apis) == 1 else '[%s]' % (urllib.parse.urlparse(api).hostname or 'api')
        api_alive[0] = False

        # 可用 pid 优先，熔断中的源排后半开复测；小并发(2)竞速，防服务商限流封 IP
        pids = list(health.available() or pid_pool)
        pids += [p for p in health.cooling() if p not in pids]
        if pids:
            workers = min(len(pids), PARSE_CONCURRENCY)
            pool = ThreadPoolExecutor(max_workers=workers)
            try:
                pending = [(pid, pool.submit(_race_one, pid, api)) for pid in pids]
                # 按健康度优先顺序收结果：前面的先成功就立即返回，不等慢源
                for pid, fut in pending:
                    try:
                        r_pid, resolved, reason, responded, latency = fut.result()
                    except Exception as e:
                        reasons.append('%spid%d:%s: %s' % (tag, pid, e.__class__.__name__, str(e)[:60]))
                        continue
                    if responded:
                        api_alive[0] = True
                    if resolved:
                        health.ok(r_pid, latency)
                        _parse_hosts.ok(api)
                        return resolved, reasons
                    weight = 2 if reason.startswith(('HTTP 5', 'HTTP 4')) else 1
                    health.fail(r_pid, weight)
                    reasons.append('%spid%d:%s' % (tag, r_pid, reason))
            finally:
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)
        if api_alive[0]:
            _parse_hosts.ok(api)
            break
        _parse_hosts.fail(api)

    return '', reasons


def is_media_url(url):
    if not is_http_url(url):
        return False
    return bool(_MEDIA_RE.search(urllib.parse.urlparse(text(url)).path))


def is_stream_url(url):
    if not is_http_url(url):
        return False
    return bool(_STREAM_RE.search(urllib.parse.urlparse(text(url)).path))


def is_4k_source(url):
    """4K 线路：ym4kjx 下的 mp4/mkv 直链（站点本身 404，要走解析换链）。"""
    if not is_http_url(url):
        return False
    host = (urllib.parse.urlparse(text(url)).hostname or '').lower()
    if host and _4K_HOST_RE.search(host):
        return True
    return is_media_url(url) and not is_stream_url(url)


# --------------------------------------------------------------------------------------------------------------------------------------------
# 搜索：单页语义 + 归一化重试 + 本地索引兜底（本版核心修复）
# --------------------------------------------------------------------------------------------------------------------------------------------
def single_page(items, page=1):
    """搜索/兜底结果统一按"只有一页"返回，避免 App 无限下拉重复同一批。"""
    lst = list_of(items)
    return {
        'list': lst,
        'page': 1,
        'pagecount': 1,
        'limit': len(lst) if lst else PAGE_LIMIT,
        'total': len(lst),
    }


def _search_items(wd):
    """打一次 CMS 搜索，返回干净的条目列表（保留字段，去掉冗余的嵌套 type）。"""
    if not wd:
        return []
    data = cms('search', {'text': wd, 'pg': '1'})
    out = []
    for item in list_of(data.get('list')):
        if not isinstance(item, dict) or item.get('vod_id') is None:
            continue
        out.append(dict((k, v) for k, v in item.items() if k != 'type'))
    return out


def _rank_items(items, norm):
    """相关度排序：完全一致 > 前缀 > 包含 > 其他。"""
    def score(item):
        name = norm_key(item.get('vod_name'))
        if name == norm:
            return 0
        if name.startswith(norm):
            return 1
        if norm and norm in name:
            return 2
        return 3
    try:
        return sorted(items, key=score)
    except Exception:
        return items


def _dedupe(items):
    seen = set()
    out = []
    for item in items:
        vid = text(item.get('vod_id'))
        if not vid or vid in seen:
            continue
        seen.add(vid)
        out.append(item)
    return out


def local_index():
    """本地片名索引：首页推荐 + 前若干分类首页（缓存 6 小时，只在搜索失败时用）。"""
    now = time.time()
    if _local_index['exp'] > now:
        return _local_index['items']
    items = []
    try:
        items.extend(list_of(home_vod().get('list')))
    except Exception:
        pass
    try:
        classes = [c.get('type_id') for c in list_of(home('').get('class'))[:8] if c.get('type_id')]
        for tid in classes:
            try:
                data = cms('video', {'tid': str(tid), 'pg': '1', 'limit': str(PAGE_LIMIT)})
                items.extend(list_of(data.get('list')))
            except Exception:
                continue
    except Exception:
        pass
    cleaned = _dedupe([dict((k, v) for k, v in i.items() if k != 'type')
                       for i in list_of(items) if isinstance(i, dict) and i.get('vod_id') is not None])
    _local_index['items'] = cleaned
    _local_index['exp'] = time.time() + LOCAL_INDEX_TTL
    return cleaned


def search(key, pg):
    """搜索：接口优先 → 归一化重试 → 前缀重试 → 本地索引兜底。

    实测该 CMS 搜索接口：
      - 只按片名做子串匹配，忽略 pg/limit，最多返回 20 条；
      - 关键词里有空格/括号/· 时直接 0 结果。
    所以这里不做"翻页"，返回单页即可，避免 App 反复请求同一批。
    """
    wd = text(key)
    page = page_of(pg)
    if not wd:
        return single_page([], page)
    if page > 1:
        # 接口没有真正的分页（实测忽略 pg），返回空比重复同一批更正确
        return single_page([], page)

    items = []
    search_err = None
    try:
        items = _search_items(wd)
    except Exception as e:
        search_err = e
        print('影探4K：CMS 搜索异常，转本地索引（%s）' % str(e)[:60])

    norm = norm_key(wd)
    if not items and norm and norm != wd.lower():
        try:
            items = _search_items(norm)
        except Exception:
            items = []

    if not items and len(norm) > 2:
        # 用较短前缀再搜一次，再在本地按完整词过滤（应对接口只匹配片名前半段的情况）
        prefix = norm[:max(2, len(norm) // 2)]
        try:
            wide = _search_items(prefix)
        except Exception:
            wide = []
        items = [i for i in wide if norm in norm_key(i.get('vod_name'))]

    if not items and norm:
        # 最后一级：本地索引模糊匹配（接口搜不到的小众片也能搜到）
        try:
            items = [i for i in local_index() if norm in norm_key(i.get('vod_name'))]
        except Exception:
            items = []

    # L1：先规则自愈（重置域名记忆/清缓存），再给接口一次机会；仍异常才升级 L2
    if not items and search_err is not None:
        if self_repair('搜索异常', force=False):
            try:
                items = _search_items(wd)
                search_err = None
            except Exception as e2:
                search_err = e2
        if not items and search_err is not None:
            _escalate('search', search_err, {'key': wd, 'pg': pg}, raw=wd)

    items = _rank_items(_dedupe(items), norm)
    return single_page(items, page)


# --------------------------------------------------------------------------------------------------------------------------------------------
# 站点接口
# --------------------------------------------------------------------------------------------------------------------------------------------
def home(extend=''):
    cache_key = '%s_home_%s' % (KEY, text(extend))
    cached = _home_cache.get(cache_key)
    if cached and cached[0] > time.time():
        return cached[1]
    data = cms('nav', {'token': ''})
    classes = []
    filters = {}
    seen_ids = set()
    for item in list_of(data.get('list')):
        if not isinstance(item, dict):
            continue
        if item.get('type_id') is None or not text(item.get('type_name')):
            continue
        tid = text(item['type_id'])
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        name = text(item['type_name'])
        if not _WORD_RE.search(name):
            # "②""③"这类纯符号分类名，显示成"分类53"，别污染筛选栏
            name = '分类%s' % tid
        classes.append({'type_id': tid, 'type_name': name})
        ext = object_of(item.get('type_extend'))
        groups = []
        for key, label in FILTER_NAMES.items():
            values = [v for v in (text(x) for x in text(ext.get(key)).split(',')) if v]
            values = list(dict.fromkeys(values))
            if values:
                groups.append({
                    'key': key,
                    'name': label,
                    'init': '',
                    'value': [{'n': '全部', 'v': ''}] + [{'n': v, 'v': v} for v in values],
                })
        if groups:
            filters[tid] = groups
    result = {'class': classes, 'filters': filters}
    if classes:
        _home_cache[cache_key] = (time.time() + HOME_CACHE_TTL, result)
    return result


def home_vod():
    data = cms('index_video', {'token': ''})
    vlist = []
    for item in list_of(data.get('list')):
        if isinstance(item, dict):
            vlist.extend(list_of(item.get('vlist')))
    return {'list': vlist}


def paginated(data, requested_page):
    """分类分页：接口给了 pagecount 就用；没给也绝不"凭空造"下一页。"""
    lst = list_of(data.get('list'))
    raw_page = data.get('page')
    page = page_of(raw_page if raw_page is not None else requested_page)
    try:
        limit = int(data.get('limit') or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        limit = PAGE_LIMIT
    try:
        raw_pagecount = int(data.get('pagecount') or 0)
    except (TypeError, ValueError):
        raw_pagecount = 0
    has_pagecount = raw_pagecount > 0
    pagecount = raw_pagecount if has_pagecount else page
    try:
        raw_total = data.get('total')
        has_total = raw_total is not None and int(raw_total) >= 0
    except (TypeError, ValueError):
        has_total = False
    if has_pagecount and has_total:
        total = int(data.get('total'))
    else:
        total = (page - 1) * limit + len(lst)
    data['page'] = page
    data['pagecount'] = pagecount
    data['limit'] = limit
    data['total'] = total
    data['list'] = lst
    return data


def category(tid, pg, extend):
    page = page_of(pg)
    tid = text(tid)
    if not tid:
        return paginated({'list': []}, page)
    extend = extend if isinstance(extend, dict) else {}
    # 接口实际按 limit=20 返回（传 18 会被忽略），这里对齐为 20，页码才准
    params = {'tid': tid, 'pg': str(page), 'limit': str(PAGE_LIMIT)}
    for key in FILTER_NAMES:
        value = text(extend.get(key))
        if value and value != 'all':
            params[key] = value
    return paginated(cms('video', params), page)


def playlist(value):
    parts = []
    for entry in text(value).split('#'):
        sep = entry.find('$')
        if sep <= 0 or not text(entry[sep + 1:]):
            continue
        parts.append('%s$%s' % (text(entry[:sep]), decrypt_lvdou(entry[sep + 1:])))
    return '#'.join(parts)


def detail(ids):
    if not isinstance(ids, (list, tuple)):
        ids = [ids]
    lst = []
    for vid in ids:
        vid = text(vid)
        if not vid:
            continue
        data = cms('video_detail', {'id': vid}).get('data')
        if not isinstance(data, dict):
            continue
        players = data.get('vod_url_with_player')
        vod = dict((k, v) for k, v in data.items() if k != 'vod_url_with_player')
        names = text(vod.get('vod_play_from')).split('$$$')
        if isinstance(players, list):
            sources = players
        else:
            sources = [
                {'name': names[i] if i < len(names) else '', 'url': u}
                for i, u in enumerate(text(vod.get('vod_play_url')).split('$$$'))
            ]
        froms = []
        urls = []
        for index, source in enumerate(sources):
            if not isinstance(source, dict):
                continue
            url = playlist(source.get('url'))
            if not url:
                continue
            name = text(source.get('name')) or text(source.get('code')) or '线路%d' % (index + 1)
            froms.append(re.sub(r'[$#]', ' ', name))
            urls.append(url)
        vod['vod_play_from'] = '$$$'.join(froms)
        vod['vod_play_url'] = '$$$'.join(urls)
        lst.append(vod)
    return {'list': lst}


# --------------------------------------------------------------------------------------------------------------------------------------------
# 播放地址解析
# --------------------------------------------------------------------------------------------------------------------------------------------
def play(play_id):
    """
    终端播放入口，分流规则：
      - "集名$地址" 的整串 → 取 $ 后的真实地址
      - lvdou+/ldmax 老前缀 → 本地解密
      - m3u8/mpd 直链 → 原样交播放器，短缓存
      - 4K 直链（ym4kjx 的 mp4/mkv）→ 健康度级联换云盘链，全败退回原直链
      - 网页线路（腾讯/爱奇艺/芒果…）→ 健康度级联解出 m3u8，全败抛明确异常
    """
    original = text(play_id)
    if '$' in original:
        sep = original.find('$')
        tail = original[sep + 1:]
        if 0 < sep < len(original) - 1 and tail.startswith(('http', 'lvdou+')):
            original = tail
    original = decrypt_lvdou(original)
    if not original:
        return {'parse': 0, 'url': '', 'header': dict(PARSE_HEADERS)}

    if is_ldmax_url(original):
        decrypted = decrypt_ldmax(original)
        if decrypted:
            original = decrypted

    kind = '4k' if is_4k_source(original) else ('stream' if is_stream_url(original) else 'web')
    _note_probe_sample(original, kind)
    _maybe_self_check()

    cached_url = get_cached(original, kind)
    if cached_url:
        return {'parse': 0, 'url': cached_url, 'header': dict(PARSE_HEADERS)}

    if kind == 'stream':
        put_cache(original, original, 'stream')
        return {'parse': 0, 'url': original, 'header': dict(PARSE_HEADERS)}

    resolved, reasons = resolve_cascade(original, kind)

    # 全源失败 → 自主修复（解除熔断/清坏缓存/撤销域名冷却）后重试一次
    if not resolved:
        if self_repair('解析全败(%s)' % kind, original, kind):
            retry, more = resolve_cascade(original, kind, budget=REPAIR_RETRY_BUDGET)
            reasons = reasons + more
            resolved = retry

    if resolved:
        ttl = _int_cfg('k4_ttl', K4_TTL, 10, 86400) if kind == '4k' else _int_cfg('web_ttl', WEB_TTL, 3, 600)
        put_cache(original, resolved, kind, ttl=ttl)
        if reasons:
            print('影探4K：%s线路解析成功，跳过 %d 个失败源' % (kind, len(reasons)))
        return {'parse': 0, 'url': resolved, 'header': dict(PARSE_HEADERS)}

    if kind == '4k' and is_media_url(original):
        print('影探4K：4K 换链全败，回退原直链 → %s' % '; '.join(reasons[-3:]))
        put_cache(original, original, 'fallback', pid=None, ttl=FALLBACK_TTL)
        return {'parse': 0, 'url': original, 'header': dict(PARSE_HEADERS)}

    if kind == 'web' and is_media_url(original):
        put_cache(original, original, 'fallback', pid=None, ttl=FALLBACK_TTL)
        return {'parse': 0, 'url': original, 'header': dict(PARSE_HEADERS)}

    summary = '; '.join(reasons[:8]) + (' ...共%d源' % len(reasons) if len(reasons) > 8 else '')
    _escalate('play_%s' % kind, '全部解析源不可用（L1 已尝试 %d 次）' % _repair_state.get('count', 0), {
        'raw': original[:300], 'reasons': reasons[:10], 'repairs': _repair_state.get('count', 0)},
        raw=original, kind=kind)
    raise Exception('影探4K：%s线路全部解析源不可用 → %s' % (kind, summary))


def health_report():
    """调试用：域名池 / 解析源健康度 + 自主修复记录。"""
    return '域名池:\n%s\n\n%s\n\npid 池:\n网页线路:\n%s\n4K线路:\n%s\n\n%s' % (
        _cms_hosts.report(), _parse_hosts.report(),
        _health_web.report(), _health_4k.report(),
        repair_report())


def _apply_extend(raw):
    """init(extend) 支持：JSON 配置，或直接给一个 CMS 域名。换域名免改文件。"""
    raw = text(raw)
    if not raw:
        return
    cfg = {}
    if raw.startswith('{'):
        cfg = object_of(raw)
    elif '://' in raw or raw.startswith(('cms', 'fys', 'api', 'www', 'm.')):
        cfg = {'cms_domains': [raw]}
    if not cfg:
        return
    for key in ('parse_api', 'pid_min', 'pid_max', 'parse_timeout', 'web_ttl', 'k4_ttl'):
        if key in cfg and cfg[key] not in (None, ''):
            _cfg.set_local(key, cfg[key])
    if list_of(cfg.get('cms_domains')):
        _cfg.set_local('cms_domains', cfg['cms_domains'])
        _cms_hosts.add(cfg['cms_domains'])
    if list_of(cfg.get('parse_apis')):
        _cfg.set_local('parse_apis', cfg['parse_apis'])
        _parse_hosts.add(cfg['parse_apis'])
    for pid in _pid_pool():
        _health_web._slot(pid)
        _health_4k._slot(pid)


load_play_cache()
_cms_hosts.load_state()
_parse_hosts.load_state()
try:
    with open(_state_file_path(), 'r', encoding='utf-8') as _f:
        _state = object_of(_f.read()) or {}
    _health_web.load(_state.get('pid_web'))
    _health_4k.load(_state.get('pid_4k'))
    log = _state.get('repair_log')
    if isinstance(log, list):
        _repair_log = [i for i in log if isinstance(i, dict)][-REPAIR_LOG_MAX:]
except Exception:
    _state = {}


class Spider(Spider):
    def getName(self):
        return '🎬 影探4K'

    def init(self, extend=''):
        self.extend = extend or ''
        _apply_extend(self.extend)

    def isVideoFormat(self, url):
        return is_media_url(url)

    def manualVideoCheck(self):
        return False

    def homeContent(self, filter):
        return home(self.extend)

    def homeVideoContent(self):
        return home_vod()

    def categoryContent(self, tid, pg, filter, extend):
        return category(tid, pg, extend)

    def detailContent(self, ids):
        return detail(ids)

    def searchContent(self, key, quick, pg='1'):
        try:
            return search(key, pg)
        except Exception as e:
            # 搜索出错也不要抛给壳子（否则弹"搜索失败"），给空列表更友好
            print('影探4K：搜索失败 → %s' % str(e)[:80])
            _escalate('search', e, {'key': key, 'pg': pg})
            return single_page([], page_of(pg))

    def playerContent(self, flag, id, vipFlags):
        return play(id)

    def localProxy(self, param):
        return None

    # --- 自主修复的人工入口（部分高级壳子/调试脚本会调用）---
    def selfRepair(self, force=True):
        """手动触发一次自主修复，返回可读的修复报告。"""
        self_repair('手动触发', force=bool(force))
        return repair_report()

    def diagnose(self, deep=True):
        """手动体检：返回 CMS / 缓存 / 解析源 的状态报告（字符串）。"""
        report = self_diagnose(deep=deep)
        return '体检结果：%s\n\n%s' % (
            report, health_report())

    def destroy(self):
        save_play_cache(force=True)
        _cms_hosts._save_state()
        _parse_hosts._save_state()
        _step_state({'repair_log': _repair_log[-REPAIR_LOG_MAX:]})

# ============================================================================
# 【追加块 · 咕噜·新咕噜4K 线路】（2026-11-28）
#   本行以上的全部内容与《影探4K顶级融合.py》逐字节相同，一行未改。
#
#   做了什么：
#     1) 原样搬入母文件《01影探聚合》里的咕噜独立客户端（协议工具 + 加解密 + 协议 + 客户端），
#        只把其中的 HOST 改名为 _GL_HOST（原文件的 HOST 是影探 CMS 域名，不能被覆盖）。
#     2) 文件末尾的「咕噜接入层」再包一层 Spider：
#        - 详情页：按片名 + 年份在咕噜找同一部片，只把白名单线路 GL_LINES 挂到该片
#        - 播放  ：该线路由咕噜取流；取不到或探活失败，自动回落同一集的影探原线路
#        - 影探原有线路全部保留、原样可播；首页/分类/搜索/自主修复都走原逻辑
#
#   白名单里的「新咕噜4K」是用 ffprobe 实测出来的 4K（3840 宽），不是按名字挑的。
#   想再挂别的线路：先用 _tools/check4k.py 实测，确认 >=3400 宽后加进 GL_LINES 即可。
#   想让 4K 线不排第一条：把 GL_4K_FIRST 改成 False。
# ============================================================================
import base64
import gzip
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import zlib
from urllib.parse import quote

try:
    import requests as _requests
except Exception:
    _requests = None

API_URL = "http://103.45.132.22:19987/app/bn/v2"
_GL_HOST = "http://103.45.132.22:19987"
USER_AGENT = "Dart/3.10 (dart:io)"
APP_VERSION = "2.2.5"
BUILD_NUMBER = "20109"
APP_SIGNATURE = "32E0AB4FF93A29CE0E6F0BFB01F2F1B788E76262731F3F30F509CB822428ED58"
DEVICE_BUILD = "pangu-build-component-system-513739-s9vkd-rlxnj-p3rhm"
VERSION_GUARD_MARKERS = ("__v99_", "glgl.tv", "111.170.58.215", "shu.jpg")
FALLBACK_PARSERS = {
    28: {"name": "咕噜金牌", "url": "http://111.170.58.215:5499/api.php?id=",
         "mode": "json", "result_key": "url", "server": False},
}


# ============ protobuf 工具 ============

def _varint(value):
    if value < 0:
        raise ValueError("negative protobuf varint")
    output = bytearray()
    while value >= 0x80:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)
    return bytes(output)


def _field_bytes(number, value):
    if isinstance(value, str):
        value = value.encode("utf-8")
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _field_varint(number, value):
    return _varint(number << 3) + _varint(value)


def _read_varint(data, position):
    value = 0
    shift = 0
    while position < len(data) and shift < 70:
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, position
        shift += 7
    raise ValueError("invalid protobuf varint")


def _parse_fields(data):
    fields = []
    position = 0
    while position < len(data):
        key, position = _read_varint(data, position)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise ValueError("invalid protobuf field zero")
        if wire == 0:
            value, position = _read_varint(data, position)
        elif wire == 1:
            value = data[position:position + 8]
            position += 8
        elif wire == 2:
            size, position = _read_varint(data, position)
            value = data[position:position + size]
            position += size
        elif wire == 5:
            value = data[position:position + 4]
            position += 4
        else:
            raise ValueError("unsupported protobuf wire type %d" % wire)
        if position > len(data):
            raise ValueError("truncated protobuf field")
        fields.append((number, wire, value))
    return fields


def _field_values(data, number, wire=None):
    return [v for n, w, v in _parse_fields(data)
            if n == number and (wire is None or w == wire)]


def _field_value(data, number, default=None, wire=None):
    values = _field_values(data, number, wire)
    return values[-1] if values else default


def _text(value, default=""):
    if not isinstance(value, bytes):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return default


def _packed_varints(data):
    values = []
    position = 0
    while position < len(data):
        value, position = _read_varint(data, position)
        values.append(value)
    return values


def _raw_deflate(data):
    compressor = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15,
                                  memLevel=8, strategy=zlib.Z_RLE)
    return compressor.compress(data) + compressor.flush()


# ============ 纯标准库密码学 ============

def g_xtime(a):
    b = a << 1
    if b & 0x100:
        b ^= 0x11B
    return b & 0xFF


def _gf256_mul(a, b):
    result = 0
    while b:
        if b & 1:
            result ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return result


def _build_aes_tables():
    exp = [0] * 256
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x = _gf256_mul(x, 0x03)
    sbox = [0] * 256
    inv_sbox = [0] * 256
    for i in range(256):
        inv = 0 if i == 0 else exp[(255 - log[i]) % 255]
        t = inv
        s = inv
        for _ in range(4):
            s = ((s << 1) | (s >> 7)) & 0xFF
            t ^= s
        sbox[i] = t ^ 0x63
        inv_sbox[sbox[i]] = i
    return bytes(sbox), bytes(inv_sbox)


_SBOX, _INV_SBOX = _build_aes_tables()


def g_expand_key(key):
    rcon = 1
    words = [list(key[i:i + 4]) for i in range(0, 32, 4)]
    while len(words) < 60:
        temp = words[-1][:]
        if len(words) % 8 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= rcon
            rcon = g_xtime(rcon)
        elif len(words) % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[-8][i] ^ temp[i] for i in range(4)])
    return [sum((words[i:i + 4]), []) for i in range(0, 60, 4)]


def g_shift_rows(state, encrypt=True):
    out = [0] * 16
    for r in range(4):
        for c in range(4):
            out[r + 4 * c] = state[r + 4 * ((c + (r if encrypt else -r)) % 4)]
    return out


def g_mix_columns(state):
    out = state[:]
    for c in range(4):
        a = out[0 + 4 * c]
        b = out[1 + 4 * c]
        d = out[2 + 4 * c]
        e = out[3 + 4 * c]
        t = a ^ b ^ d ^ e
        out[0 + 4 * c] = a ^ t ^ g_xtime(a ^ b)
        out[1 + 4 * c] = b ^ t ^ g_xtime(b ^ d)
        out[2 + 4 * c] = d ^ t ^ g_xtime(d ^ e)
        out[3 + 4 * c] = e ^ t ^ g_xtime(e ^ a)
    return out


def g_mul9(x):
    return g_xtime(g_xtime(g_xtime(x))) ^ x


def g_mul11(x):
    return g_xtime(g_xtime(g_xtime(x))) ^ g_xtime(x) ^ x


def g_mul13(x):
    return g_xtime(g_xtime(g_xtime(x))) ^ g_xtime(g_xtime(x)) ^ x


def g_mul14(x):
    return g_xtime(g_xtime(g_xtime(x))) ^ g_xtime(g_xtime(x)) ^ g_xtime(x)


def g_inv_mix_columns(state):
    out = state[:]
    for c in range(4):
        a = out[0 + 4 * c]
        b = out[1 + 4 * c]
        d = out[2 + 4 * c]
        e = out[3 + 4 * c]
        out[0 + 4 * c] = g_mul14(a) ^ g_mul11(b) ^ g_mul13(d) ^ g_mul9(e)
        out[1 + 4 * c] = g_mul9(a) ^ g_mul14(b) ^ g_mul11(d) ^ g_mul13(e)
        out[2 + 4 * c] = g_mul13(a) ^ g_mul9(b) ^ g_mul14(d) ^ g_mul11(e)
        out[3 + 4 * c] = g_mul11(a) ^ g_mul13(b) ^ g_mul9(d) ^ g_mul14(e)
    return out


def _aes_encrypt_block(block, round_keys):
    state = [s ^ k for s, k in zip(block, round_keys[0])]
    for r in range(1, 14):
        state = [_SBOX[b] for b in state]
        state = g_shift_rows(state, True)
        state = g_mix_columns(state)
        state = [s ^ k for s, k in zip(state, round_keys[r])]
    state = [_SBOX[b] for b in state]
    state = g_shift_rows(state, True)
    return bytes([s ^ k for s, k in zip(state, round_keys[14])])


def _aes_decrypt_block(block, round_keys):
    state = [s ^ k for s, k in zip(block, round_keys[14])]
    for r in range(13, 0, -1):
        state = g_shift_rows(state, False)
        state = [_INV_SBOX[b] for b in state]
        state = [s ^ k for s, k in zip(state, round_keys[r])]
        state = g_inv_mix_columns(state)
    state = g_shift_rows(state, False)
    state = [_INV_SBOX[b] for b in state]
    return bytes([s ^ k for s, k in zip(state, round_keys[0])])


def _pkcs7_pad(data):
    size = 16 - (len(data) % 16)
    return data + bytes([size] * size)


def _pkcs7_unpad(data):
    if not data:
        raise ValueError("empty plaintext")
    size = data[-1]
    if size < 1 or size > 16 or data[-size:] != bytes([size] * size):
        raise ValueError("invalid PKCS7 padding")
    return data[:-size]


def _aes256_cbc_encrypt(key, iv, data):
    round_keys = g_expand_key(key)
    previous = iv
    out = bytearray()
    data = _pkcs7_pad(data)
    for i in range(0, len(data), 16):
        block = bytes(b ^ p for b, p in zip(data[i:i + 16], previous))
        enc = _aes_encrypt_block(block, round_keys)
        out += enc
        previous = enc
    return bytes(out)


def _aes256_cbc_decrypt(key, iv, data):
    round_keys = g_expand_key(key)
    previous = iv
    out = bytearray()
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        dec = _aes_decrypt_block(block, round_keys)
        out += bytes(b ^ p for b, p in zip(dec, previous))
        previous = block
    return _pkcs7_unpad(bytes(out))


_GCM_REDUCTION = 0xE1000000000000000000000000000000


def g_ghash_mul(x, y):
    z = 0
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= y
        if y & 1:
            y = (y >> 1) ^ _GCM_REDUCTION
        else:
            y >>= 1
    return z


def g_ghash(h, aad, ciphertext):
    y = 0
    for i in range(0, len(aad), 16):
        block = int.from_bytes(aad[i:i + 16].ljust(16, b"\x00"), "big")
        y = g_ghash_mul(y ^ block, h)
    for i in range(0, len(ciphertext), 16):
        block = int.from_bytes(ciphertext[i:i + 16].ljust(16, b"\x00"), "big")
        y = g_ghash_mul(y ^ block, h)
    lengths = (len(aad) * 8).to_bytes(8, "big") + (len(ciphertext) * 8).to_bytes(8, "big")
    return g_ghash_mul(y ^ int.from_bytes(lengths, "big"), h)


def _aes256_gcm_encrypt(key, nonce, data, aad=b""):
    round_keys = g_expand_key(key)
    h = int.from_bytes(_aes_encrypt_block(b"\x00" * 16, round_keys), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    counter = int.from_bytes(j0, "big")
    out = bytearray()
    for i in range(0, len(data), 16):
        counter += 1
        keystream = _aes_encrypt_block(counter.to_bytes(16, "big"), round_keys)
        chunk = data[i:i + 16]
        out += bytes(b ^ k for b, k in zip(chunk, keystream))
    ciphertext = bytes(out)
    s = g_ghash(h, aad, ciphertext)
    tag_block = _aes_encrypt_block(j0, round_keys)
    tag = (s ^ int.from_bytes(tag_block, "big")).to_bytes(16, "big")[:16]
    return ciphertext, tag


def _aes256_gcm_decrypt(key, nonce, data, tag, aad=b""):
    round_keys = g_expand_key(key)
    h = int.from_bytes(_aes_encrypt_block(b"\x00" * 16, round_keys), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    s = g_ghash(h, aad, data)
    tag_block = _aes_encrypt_block(j0, round_keys)
    expected = (s ^ int.from_bytes(tag_block, "big")).to_bytes(16, "big")[:16]
    if not hmac.compare_digest(expected, tag):
        raise ValueError("GCM tag mismatch")
    counter = int.from_bytes(j0, "big")
    out = bytearray()
    for i in range(0, len(data), 16):
        counter += 1
        keystream = _aes_encrypt_block(counter.to_bytes(16, "big"), round_keys)
        chunk = data[i:i + 16]
        out += bytes(b ^ k for b, k in zip(chunk, keystream))
    return bytes(out)


# P-256 (secp256r1) 椭圆曲线

g_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
g_P256_A = g_P256_P - 3
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
g_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
g_P256_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
           0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _modinv(a, m):
    if m == 1:
        return 0
    t, newt = 0, 1
    r, newr = m, a % m
    while newr:
        q = r // newr
        t, newt = newt, t - q * newt
        r, newr = newr, r - q * newr
    if r != 1:
        raise ValueError("no modular inverse")
    return t % m


def g_p256_double(point):
    if point is None:
        return None
    x, y = point
    if y == 0:
        return None
    lam = (3 * x * x + g_P256_A) * _modinv(2 * y, g_P256_P) % g_P256_P
    x3 = (lam * lam - 2 * x) % g_P256_P
    y3 = (lam * (x - x3) - y) % g_P256_P
    return (x3, y3)


def g_p256_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % g_P256_P == 0:
            return None
        return g_p256_double(p1)
    lam = (y2 - y1) * _modinv(x2 - x1, g_P256_P) % g_P256_P
    x3 = (lam * lam - x1 - x2) % g_P256_P
    y3 = (lam * (x1 - x3) - y1) % g_P256_P
    return (x3, y3)


def g_p256_mul(k, point):
    result = None
    addend = point
    while k:
        if k & 1:
            result = g_p256_add(result, addend)
        addend = g_p256_double(addend)
        k >>= 1
    return result


def _p256_ecdh_x(private_d, server_point):
    shared = g_p256_mul(private_d, server_point)
    if shared is None:
        raise ValueError("ECDH point at infinity")
    return shared[0].to_bytes(32, "big")


def _sec1_export_public(point):
    return b"\x04" + point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def _sec1_import_public(data):
    raw = bytes(data or b"")
    if len(raw) == 65 and raw[0] == 4:
        x = int.from_bytes(raw[1:33], "big")
        y = int.from_bytes(raw[33:65], "big")
        return (x, y)
    if len(raw) == 33 and raw[0] in (2, 3):
        x = int.from_bytes(raw[1:], "big")
        y2 = (pow(x, 3, g_P256_P) - 3 * x + _P256_B) % g_P256_P
        y = pow(y2, (g_P256_P + 1) // 4, g_P256_P)
        if (y * y) % g_P256_P != y2:
            raise ValueError("point not on curve")
        if (y & 1) != (raw[0] & 1):
            y = g_P256_P - y
        return (x, y)
    raise ValueError("invalid P-256 SEC1 public key")


def _derive_key(session_id, shared_x):
    prk = hmac.new(session_id.encode("ascii"), shared_x, hashlib.sha256).digest()
    return hmac.new(prk, b"v2-session\x01", hashlib.sha256).digest()


# ============ HTTP（纯 urllib） ============

def _http_post(url, body, headers, timeout=15):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        raise RuntimeError("HTTP %s: %s" % (error.code, error.read(200)))
    except urllib.error.URLError as error:
        raise RuntimeError("request failed: %s" % (error.reason,))
    content = response.read()
    encoding = response.headers.get("Content-Encoding", "")
    if "gzip" in encoding.lower() or content[:2] == b"\x1f\x8b":
        try:
            content = gzip.decompress(content)
        except Exception:
            pass
    return content


def _http_get(url, headers, timeout=15):
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        return error.code, error.read(200)
    except urllib.error.URLError as error:
        raise RuntimeError("request failed: %s" % (error.reason,))
    content = response.read()
    encoding = response.headers.get("Content-Encoding", "")
    if "gzip" in encoding.lower() or content[:2] == b"\x1f\x8b":
        try:
            content = gzip.decompress(content)
        except Exception:
            pass
    return response.status, content


# ============ 协议客户端 ============

class _GuluProtocol:
    def __init__(self, timeout=15):
        self.timeout = timeout
        self.session_id = ""
        self.session_key = b""
        self.device_id = secrets.token_hex(8)
        self.request_id = 0
        self.players = {}
        self.parsers = {}
        self.last_detail_error = ""
        self.lock = threading.RLock()

    def _post(self, body, header_name, header_value, extra_headers=None):
        headers = {
            "User-Agent": USER_AGENT, header_name: header_value,
            "Content-Type": "application/x-protobuf", "Accept-Encoding": "gzip",
            "Content-Length": str(len(body)), "Host": "103.45.132.22:19987",
        }
        if extra_headers:
            headers.update(extra_headers)
        return _http_post(API_URL, body, headers, self.timeout)

    def handshake(self):
        private_d = int.from_bytes(secrets.token_bytes(32), "big") % (g_P256_N - 1) + 1
        public_point = g_p256_mul(private_d, g_P256_G)
        public_key = _sec1_export_public(public_point)
        capabilities = _field_varint(1, 1) + _field_varint(2, 0) + _field_varint(3, 1)
        request = (_field_bytes(1, public_key) + _field_bytes(2, b"1.0.0")
                   + _field_bytes(3, capabilities))
        handshake_key = secrets.token_hex(16)
        iv = secrets.token_bytes(16)
        encrypted = base64.b64encode(
            iv + _aes256_cbc_encrypt(handshake_key.encode("ascii"), iv,
                                     zlib.compress(request, 4)))
        content = self._post(encrypted, "x-handshake-key", handshake_key)
        raw = base64.b64decode(content)
        response_cipher_key = handshake_key.encode("ascii")
        plain = zlib.decompress(
            _aes256_cbc_decrypt(response_cipher_key, raw[:16], raw[16:]))
        session_id = _field_value(plain, 1, wire=2)
        server_public = _field_value(plain, 2, wire=2)
        if not session_id or not server_public:
            raise RuntimeError("invalid handshake response")
        self.session_id = session_id.decode("ascii")
        server_point = _sec1_import_public(server_public)
        shared_x = _p256_ecdh_x(private_d, server_point)
        self.session_key = _derive_key(self.session_id, shared_x)
        self.request_id = 0

    def _encrypt(self, data):
        nonce = secrets.token_bytes(12)
        ciphertext, tag = _aes256_gcm_encrypt(self.session_key, nonce, _raw_deflate(data))
        return nonce + ciphertext + tag

    def _decrypt(self, data):
        if len(data) < 28:
            raise ValueError("invalid GCM payload")
        nonce = data[:12]
        ciphertext = data[12:-16]
        tag = data[-16:]
        compressed = _aes256_gcm_decrypt(self.session_key, nonce, ciphertext, tag)
        return zlib.decompress(compressed, -15)

    def request(self, method, payload=b"", scope=3, extra_headers=None):
        with self.lock:
            if not self.session_id:
                self.handshake()
            self.request_id += 1
            request_id = self.request_id
            core = (_field_varint(1, request_id) + _field_varint(2, scope)
                    + _field_varint(3, method) + _field_bytes(4, self.device_id)
                    + _field_bytes(5, b"") + _field_bytes(6, payload)
                    + _field_varint(7, int(time.time() * 1000)))
            body = _field_varint(1, request_id) + _field_bytes(2, self._encrypt(core))
            content = self._post(body, "x-session-id", self.session_id,
                                 extra_headers=extra_headers)
            encrypted = _field_value(content, 2, wire=2)
            if encrypted is None:
                error = _text(_field_value(content, 3, b"", wire=2))
                raise RuntimeError(error or "server rejected request")
            plain = self._decrypt(encrypted)
            status = _text(_field_value(plain, 3, b"", wire=2))
            if status and status not in ("ok", "success"):
                raise RuntimeError(status)
            return plain

    def boot(self):
        now_us = int(time.time() * 1_000_000)
        app = (_field_bytes(1, "咕噜咕噜") + _field_bytes(2, APP_VERSION)
               + _field_bytes(3, b"com.himrsc.viz") + _field_bytes(4, APP_SIGNATURE)
               + _field_bytes(5, BUILD_NUMBER) + _field_varint(6, now_us)
               + _field_varint(7, now_us))
        device = (_field_bytes(1, self.device_id) + _field_varint(2, 1)
                  + _field_bytes(3, b"15") + _field_bytes(4, b"Redmi K50 Ultra")
                  + _field_bytes(5, b"Redmi/diting/diting:15/AQ3A.240912.001/OS2.0.215.0.VOACNXM:user/release-keys")
                  + _field_bytes(6, b"Redmi") + _field_bytes(7, b"qcom")
                  + _field_varint(8, 0) + _field_bytes(9, b"unknown")
                  + _field_bytes(10, DEVICE_BUILD) + _field_varint(11, 0)
                  + _field_varint(12, 35))
        payload = (_field_bytes(1, b"v2") + _field_bytes(2, b"android")
                   + _field_bytes(3, b"gulu") + _field_bytes(4, app)
                   + _field_bytes(5, device))
        response = self.request(0, payload, scope=1)
        config = _field_value(response, 4, b"", wire=2)
        players = {}
        for item in _field_values(config, 4, wire=2):
            code = _text(_field_value(item, 3, b"", wire=2))
            if not code:
                continue
            parser_ids = []
            for packed in _field_values(item, 8, wire=2):
                parser_ids.extend(_packed_varints(packed))
            players[code] = {"id": _field_value(item, 1, 0, wire=0),
                             "name": _text(_field_value(item, 4, b"", wire=2)),
                             "parser_ids": parser_ids}
        parsers = {}
        for item in _field_values(config, 7, wire=2):
            parser_id = _field_value(item, 1, 0, wire=0)
            if parser_id:
                parsers[parser_id] = {
                    "name": _text(_field_value(item, 2, b"", wire=2)),
                    "url": _text(_field_value(item, 3, b"", wire=2)),
                    "mode": _text(_field_value(item, 4, b"", wire=2)),
                    "result_key": _text(_field_value(item, 10, b"url", wire=2)),
                    "server": bool(_field_value(item, 20, 0, wire=0))}
        self.players = players
        self.parsers = parsers

    def search(self, keyword, page=1, limit=21, category_id="", genre="", area="",
               sort="vod_hits_month"):
        sort = str(sort or "vod_hits_month")
        filters = _field_bytes(18, sort.encode("utf-8")) + _field_varint(19, 1)
        category_id = str(category_id or "").strip()
        if category_id:
            filters += _field_bytes(3, category_id) + _field_bytes(4, category_id)
        genre = str(genre or "").strip()
        if genre:
            filters += _field_bytes(8, genre)
        area = str(area or "").strip()
        if area:
            filters += _field_bytes(6, area)
        payload = (_field_bytes(1, keyword) + _field_varint(2, int(page))
                   + _field_varint(3, int(limit)) + _field_bytes(5, filters))
        response = self.request(61, payload)
        data = _field_value(response, 4, b"", wire=2)
        videos = []
        for message in _field_values(data, 1, wire=2):
            videos.append({
                "vod_id": str(_field_value(message, 1, 0, wire=0)),
                "vod_name": _text(_field_value(message, 3, b"", wire=2)),
                "vod_pic": _text(_field_value(message, 6, b"", wire=2)),
                "vod_remarks": _text(_field_value(message, 11, b"", wire=2)),
            })
        page_info = _field_value(data, 2, b"", wire=2)
        return {"videos": videos,
                "page": _field_value(page_info, 1, int(page), wire=0),
                "pagecount": _field_value(page_info, 3, 1, wire=0),
                "limit": _field_value(page_info, 2, int(limit), wire=0),
                "total": _field_value(page_info, 4, len(videos), wire=0)}

    def detail(self, vod_id):
        self.last_detail_error = ""
        payload = (_field_varint(1, int(vod_id)) + _field_bytes(3, APP_VERSION)
                   + _field_bytes(4, b"1") + _field_varint(5, 1))
        response = self.request(62, payload,
                                extra_headers={"x-player-page-protection": "1"})
        data = _field_value(response, 4, b"", wire=2)
        name = _text(_field_value(data, 5, b"", wire=2))
        guard_text = " ".join(
            [_text(_field_value(data, field, b"", wire=2)) for field in (5, 13, 21)]
            + [_text(_field_value(source, 1, b"", wire=2))
               for source in _field_values(data, 75, wire=2)]).lower()
        if any(marker in guard_text for marker in VERSION_GUARD_MARKERS):
            self.last_detail_error = "server_version_guard"
            return None
        if not name or name.startswith("最新版本下载地址") or _field_value(data, 1, 0, wire=0) == 0:
            self.last_detail_error = "invalid_detail"
            return None
        sources = []
        for source in _field_values(data, 75, wire=2):
            code = _text(_field_value(source, 1, b"", wire=2))
            if not code or code.startswith("__v99_"):
                continue
            config = self.players.get(code, {})
            episodes = []
            for episode in _field_values(source, 2, wire=2):
                episode_id = _text(_field_value(episode, 3, b"", wire=2))
                if not episode_id:
                    continue
                episodes.append({
                    "index": _field_value(episode, 1, len(episodes) + 1, wire=0),
                    "id": episode_id,
                    "name": _text(_field_value(episode, 4, b"", wire=2)) or "第%d集" % (len(episodes) + 1)})
            if episodes:
                sources.append({"code": code,
                                "name": config.get("name", code),
                                "parser_id": (config.get("parser_ids") or [0])[0],
                                "episodes": episodes})
        return {"id": str(_field_value(data, 1, vod_id, wire=0)),
                "name": name, "pic": _text(_field_value(data, 13, b"", wire=2)),
                "remarks": _text(_field_value(data, 22, b"", wire=2)),
                "content": _text(_field_value(data, 21, b"", wire=2)),
                "area": _text(_field_value(data, 28, b"", wire=2)),
                "year": _text(_field_value(data, 30, b"", wire=2)),
                "sources": sources}

    def play(self, parser_id, play_id):
        payload = _field_varint(1, int(parser_id)) + _field_bytes(2, play_id)
        response = self.request(69, payload)
        data = _field_value(response, 4, b"", wire=2)
        return _text(_field_value(data, 2, b"", wire=2))

    def reset_session(self):
        self.session_id = ""
        self.session_key = b""
        self.request_id = 0


# ============ T3 接口 ============

class GuluSpider:
    """咕噜咕噜"""

    source_name = "gulu"
    display_name = "咕噜咕噜"

    _GL_HOST = _GL_HOST
    UA = USER_AGENT

    _play_order = [
        "咕噜4K", "菲乐4K", "鲸宝4K", "神话", "臻影4K", "精品2K",
        "鲸宝2K", "短剧2K", "天堂", "☆讯飞☆", "☆奇趣☆", "☆果汁☆",
        "☆酷萌☆", "☆哔哩☆", "咖啡", "量子", "非凡", "暴风", "蚂蚁",
        "小熊", "海外", "花旗",
    ]
    _categories = [("1", "电影"), ("2", "电视剧"), ("3", "综艺"),
                   ("4", "动漫"), ("5", "短剧"), ("60", "直播")]

    # ---- 二级分类（筛选字段经服务器实测：F8=类型，F6=地区，F18=排序） ----
    _filter_genres = ["动作", "喜剧", "爱情", "科幻", "恐怖", "剧情", "战争", "犯罪",
                      "悬疑", "动画", "冒险", "奇幻", "惊悚", "家庭"]
    _filter_areas = ["大陆", "香港", "台湾", "美国", "日本", "韩国", "英国", "法国",
                     "泰国", "印度"]
    _filter_sorts = [("月热门", "vod_hits_month"), ("周热门", "vod_hits_week"),
                     ("日热门", "vod_hits_day"), ("最新", "vod_time"),
                     ("评分", "vod_score")]

    @classmethod
    def _filters_for(cls, tid):
        if str(tid) == "60":
            return []
        def _row(key, pairs):
            return {"key": key, "name": key,
                    "value": [{"n": "全部", "v": ""}] + [{"n": n, "v": v} for n, v in pairs]}
        return [
            _row("类型", [(g, g) for g in cls._filter_genres]),
            _row("地区", [(a, a) for a in cls._filter_areas]),
            _row("排序", list(cls._filter_sorts)),
        ]

    @staticmethod
    def _extend_value(extend, key):
        if not extend:
            return ""
        if isinstance(extend, str):
            try:
                extend = json.loads(extend)
            except Exception:
                return ""
        if isinstance(extend, dict):
            return str(extend.get(key) or "").strip()
        return ""

    def __init__(self) -> None:
        self.protocol = _GuluProtocol()
        self.last_error = ""
        # ---- 蜘蛛框架py 模板契约 ----
        self.header = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-S9080) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
            "Referer": _GL_HOST,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        self.s = self.session = self.sess = _requests.Session() if _requests else None

    def _get(self, url, referer=None):
        h = dict(self.header)
        if referer:
            h["Referer"] = referer
        if self.s is not None:
            try:
                r = self.s.get(url, headers=h, timeout=12, allow_redirects=True)
                if r.status_code < 400:
                    return r.text
            except Exception:
                pass
        try:
            import urllib.request
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=12) as resp:
                return resp.read().decode("utf-8", "ignore")
        except Exception:
            return ""

    def _u(self, u):
        if not u:
            return u
        u = u.strip()
        if u.startswith("//"):
            return "https:" + u
        if u.startswith("http"):
            return u
        if u.startswith("/"):
            m = re.match(r"(https?://[^/]+)", _GL_HOST)
            return (m.group(1) if m else _GL_HOST) + u
        return _GL_HOST.rstrip("/") + "/" + u.lstrip("/")

    def isVideoFormat(self, url):
        if not url:
            return False
        u = str(url).lower()
        return u.endswith((".m3u8", ".mp4", ".flv", ".mkv", ".ts", ".avi")) or "m3u8" in u

    def init(self, extend=""):
        """drpy 空闲刷新钩子：仅复位会话无关状态，不依赖本方法被执行。"""
        return None

    def _ensure_boot(self) -> None:
        try:
            if not self.protocol.session_id:
                self.protocol.handshake()
            if not self.protocol.players:
                self.protocol.boot()
        except Exception as e:
            self.last_error = "%s:%s" % (type(e).__name__, e)

    def _search(self, keyword, page=1, limit=21, category_id="", genre="", area="",
                sort="vod_hits_month"):
        self._ensure_boot()
        try:
            return self.protocol.search(keyword, page, limit, category_id,
                                        genre=genre, area=area, sort=sort)
        except Exception:
            try:
                self.protocol.reset_session()
                self._ensure_boot()
                return self.protocol.search(keyword, page, limit, category_id,
                                            genre=genre, area=area, sort=sort)
            except Exception as e:
                self.last_error = "%s" % e
                return {"videos": [], "page": page, "pagecount": 1,
                        "limit": limit, "total": 0}

    # ---- T3 契约 ----

    def homeContent(self, filter=False):
        classes = [{"type_id": tid, "type_name": nm} for tid, nm in self._categories]
        filters = {tid: self._filters_for(tid) for tid, nm in self._categories}
        cards = []
        try:
            result = self._search("", 1, 21)
            cards = self._cards(result.get("videos", []), 1, 21)[:20]
        except Exception:
            pass
        return {"class": classes, "filters": filters, "list": cards}

    def homeVideoContent(self):
        return self.homeContent()

    def categoryContent(self, tid, pg="1", filter=True, extend=""):
        pg = max(1, int(pg or 1))
        tid = str(tid or "").strip()
        genre = self._extend_value(extend, "类型")
        area = self._extend_value(extend, "地区")
        sort = self._extend_value(extend, "排序") or "vod_hits_month"
        result = self._search("", pg, 21, tid, genre=genre, area=area, sort=sort)
        return {"class": [{"type_id": t, "type_name": nm}
                          for t, nm in self._categories],
                "filters": {t: self._filters_for(t) for t, nm in self._categories},
                "list": self._cards(result.get("videos", []), pg, 21),
                "page": pg, "pagecount": result.get("pagecount", 1),
                "limit": result.get("limit", 21), "total": result.get("total", 0)}

    def detailContent(self, ids, flags=None):
        vod_id = self._detail_id(ids)
        if not vod_id:
            return {"list": []}
        self._ensure_boot()
        try:
            detail = self.protocol.detail(vod_id)
        except Exception:
            self.protocol.reset_session()
            self._ensure_boot()
            detail = self.protocol.detail(vod_id)
        if not detail:
            return {"list": []}

        play_from, play_blocks = [], []
        for source in detail["sources"]:
            episodes = []
            for ep in source["episodes"]:
                idx = ep["index"] or len(episodes) + 1
                encoded = "{}@{}@{}@{}".format(ep["id"], source["parser_id"],
                                               detail["name"], idx)
                episodes.append("%s$%s" % (ep["name"], encoded))
            if episodes:
                play_from.append(self._clean_name(source["name"]))
                play_blocks.append("#".join(episodes))
        paired = list(zip(play_from, play_blocks))
        paired.sort(key=lambda x: self._rank(x[0]))

        vod = {
            "vod_id": detail["id"],
            "vod_name": detail["name"],
            "vod_pic": detail["pic"],
            "vod_year": detail["year"],
            "vod_area": detail["area"],
            "vod_content": detail["content"],
            "vod_remarks": detail["remarks"],
            "vod_play_from": "$$$".join(p[0] for p in paired),
            "vod_play_url": "$$$".join(p[1] for p in paired),
        }
        return {"list": [vod]}

    def searchContent(self, key, quick=False, pg="1"):
        kw = (key or "").strip()
        if not kw:
            return {"list": []}
        pg = max(1, int(pg or 1))
        result = self._search(kw, pg, 21)
        return {"list": self._cards(result.get("videos", []), pg, 21)}

    def playerContent(self, flag, ids, vipFlags=None):
        # TVBox 传 list（如 ["id@parser@name@1"]），CLI 传 str，统一解包
        id = ids[0] if isinstance(ids, (list, tuple)) and ids else ids
        id = str(id or "").strip()
        header = self._play_header(id)
        try:
            raw_id, parser_id, vod_name, episode_index = id.split("@", 3)
            parser_id = int(parser_id or 0)
        except ValueError:
            raw_id, parser_id, vod_name, episode_index = id, 0, "", "1"
        url = raw_id if (isinstance(raw_id, str) and self._is_playable_url(raw_id)) else ""
        if not url and parser_id:
            self._ensure_boot()
            parser = self.protocol.parsers.get(parser_id, {})
            if parser and not parser.get("server", True):
                try:
                    url = self._external_play(parser_id, raw_id)
                except Exception:
                    url = ""
            if not url:
                try:
                    url = self.protocol.play(parser_id, raw_id)
                except Exception:
                    try:
                        self.protocol.reset_session()
                        self._ensure_boot()
                        url = self.protocol.play(parser_id, raw_id)
                    except Exception:
                        url = ""
        return {"parse": 0, "url": url or "", "header": json.dumps(header)}

    # ---- 工具 ----

    _PROMO_MARKS = ("glgl.tv", "下载地址", "版本已失效", "shu.jpg")

    @classmethod
    def _is_promo(cls, name, pic):
        blob = "%s %s" % (name or "", pic or "")
        return any(mk in blob for mk in cls._PROMO_MARKS)

    def _cards(self, videos, page, limit):
        cards = []
        for v in videos:
            if not v.get("vod_id"):
                continue
            name, pic = v.get("vod_name") or "", v.get("vod_pic") or ""
            if self._is_promo(name, pic):
                continue
            cards.append({"vod_id": str(v["vod_id"]), "vod_name": name,
                          "vod_pic": pic,
                          "vod_remarks": v.get("vod_remarks") or ""})
        return cards

    @staticmethod
    def _detail_id(ids) -> str:
        text = str(ids).strip()
        if text.isdigit():
            return text
        m = re.search(r"(?:^|[^0-9])(\d{1,12})(?:$|[^0-9])", text)
        return m.group(1) if m else ""

    @staticmethod
    def _clean_name(name: str) -> str:
        if not name:
            return ""
        c = re.sub(r'[【\[\(（].*?[】\]）)]', '', name)
        c = re.sub(r'\s*(?:HD|VIP|备用|推荐|极速|高清|标清|蓝光|超清|试看|抢先|预告|新版|旧版)\s*$',
                   '', c, flags=re.I)
        return re.sub(r'\s+', ' ', c).strip()

    @classmethod
    def _rank(cls, nm: str) -> int:
        c = cls._clean_name(nm).lower()
        for i, name in enumerate(cls._play_order):
            if c == name.lower() or c.startswith(name.lower()) or name.lower() in c:
                return i
        up = cls._clean_name(nm).upper()
        if "4K" in up:
            return 1000
        if "2K" in up:
            return 2000
        if "☆" in nm:
            return 3000
        return 4000

    def _play_header(self, url: str) -> dict:
        # 多数第三方 CDN 带不带 Referer 都能播；但 picovr / ppvod / quark
        # 带 Referer 反而 403（实测）。动态：这些域名去 Referer。
        _no_ref = ("picovr.com", "ppvod", "drive.quark.cn")
        h = {"User-Agent": USER_AGENT}
        if not (url and any(d in url for d in _no_ref)):
            h["Referer"] = self._GL_HOST + "/"
        return h

    def _is_playable_url(self, value) -> bool:
        if not isinstance(value, str):
            return False
        url = value.strip()
        if not re.match(r"^https?://", url, re.I):
            return False
        return any(m in url.lower() for m in
                   (".m3u8", ".mp4", ".mkv", ".flv", ".ts", "/m.php", "?data="))

    def _external_play(self, parser_id, play_id) -> str:
        parser = self.protocol.parsers.get(parser_id, {})
        api_url = str(parser.get("url") or "").strip()
        if not api_url:
            return ""
        encoded = quote(str(play_id), safe="")
        target = api_url.replace("{url}", encoded) if "{url}" in api_url else api_url + encoded
        try:
            status, body = _http_get(target, {"User-Agent": USER_AGENT}, 15)
            payload = json.loads(body.decode("utf-8", "replace")) if status == 200 else {}
        except Exception:
            payload = {}
        return self._extract_play_url(payload, parser.get("result_key") or "url")

    def _extract_play_url(self, value, preferred_key="url") -> str:
        if isinstance(value, str):
            return value if self._is_playable_url(value) else ""
        if isinstance(value, dict):
            for key in (preferred_key, "url", "play_url", "playUrl", "m3u8", "data"):
                if key in value:
                    found = self._extract_play_url(value[key], preferred_key)
                    if found:
                        return found
            for item in value.values():
                found = self._extract_play_url(item, preferred_key)
                if found:
                    return found
        elif isinstance(value, (list, tuple)):
            for item in value:
                found = self._extract_play_url(item, preferred_key)
                if found:
                    return found
        return ""

    # ---- drpy 兼容辅助 ----

    def getName(self):
        return self.display_name

    def getDependence(self):
        return []

    def localProxy(self, param):
        u = param.get("url", "") if isinstance(param, dict) else ""
        if not u:
            return [403, "text/plain", b"", None]
        h = dict(self.header)
        if self.s is not None:
            try:
                r = self.s.get(u, headers=h, timeout=15)
                return [200, r.headers.get("Content-Type", "application/octet-stream"),
                        r.content, None]
            except Exception:
                pass
        try:
            import urllib.request
            req = urllib.request.Request(u, headers=h)
            with urllib.request.urlopen(req, timeout=15) as resp:
                return [200, resp.headers.get("Content-Type", "application/octet-stream"),
                        resp.read(), None]
        except Exception:
            return [403, "text/plain", b"", None]

    def manualVideoCheck(self):
        return False

    def action(self, action):
        return {}

    def destroy(self):
        return None


# ----------------------------------------------------------------------------
# 咕噜接入层（本次新增的全部逻辑都在这里，影探原有逻辑一行未动）
#   详情页：按片名（+年份校验）在咕噜找同一部片 → 只把白名单线路挂到该片
#   播放  ：线路标识以 gl4k@ 开头的交给咕噜取流；取不到或链已死 → 按同一集回落影探原线路
# ----------------------------------------------------------------------------
GL_LINES = ('新咕噜4K',)          # 白名单：只收 ffprobe 实测宽度 >=3400 的线路（不是按名字挑的）
GL_LABEL_PREFIX = '咕噜·'
GL_4K_FIRST = True               # True = 4K 线排在该片第一条（播放器默认播第一条）
GL_DETAIL_BUDGET = 5.0            # 详情页最多等咕噜几秒；超时先出影探原线路，后台继续查，下次打开就有了
GL_TTL_OK = 6 * 3600              # 匹配成功缓存 6 小时
GL_TTL_MISS = 600                 # 确认没有：缓存 10 分钟
GL_TTL_RETRY = 120                # 咕噜临时没响应：2 分钟后再试（不当成“没有”）
GL_PROBE = True                   # 取到地址后先探活，死链直接回落
GL_DEBUG = False                  # 排障时改 True，会打印匹配过程

import base64 as _gl_b64
import re as _gl_re
import time as _gl_time
from concurrent.futures import TimeoutError as _GL_TIMEOUT

_GL_TOKEN = 'gl4k@'
_GL_MAX_CACHE = 300
_GL_STRIP = ('剧场版', '电影版', '电影', '剧版')
_gl_lock = threading.Lock()
_gl_cache = {}                    # 片名键 -> (线路或 None, 过期时间)
_gl_pending = {}                  # 片名键 -> 正在查的任务
_gl_pool = ThreadPoolExecutor(1)
_gl_box = [None]
_gl_fb = {}                      # 影探片 id -> 各原线路的各集播放地址（回落用）


def _gl_say(*parts):
    if GL_DEBUG:
        print('影探4K·咕噜：%s' % ' '.join(str(p) for p in parts))


def _gl_client():
    with _gl_lock:
        if _gl_box[0] is None:
            _gl_box[0] = GuluSpider()
        return _gl_box[0]


def _gl_warm():
    """后台先握手 + 拉线路表，第一次打开详情页就不用现等。"""
    try:
        _gl_client()._ensure_boot()
    except Exception as e:
        _gl_say('预热失败', e)


def _gl_enc(value):
    return _gl_b64.urlsafe_b64encode(str(value).encode('utf-8')).decode('ascii')


def _gl_dec(value):
    pad = '=' * (-len(value) % 4)
    return _gl_b64.urlsafe_b64decode(value + pad).decode('utf-8', 'replace')


def _gl_year_of(value):
    m = _gl_re.search(r'(19|20)\d{2}', text(value))
    return m.group(0) if m else ''


def _gl_core(value):
    key = norm_key(value)
    for word in _GL_STRIP:
        key = key.replace(word, '')
    return key


def _gl_tier(query, cand):
    """0 = 同名；1 = 一方包含另一方；9 = 不是。"""
    q, c = _gl_core(query), _gl_core(cand)
    if not q or not c:
        return 9
    if q == c:
        return 0
    if q in c or c in q:
        return 1 if min(len(q), len(c)) >= max(len(q), len(c)) * 0.5 else 9
    return 9


def _gl_lookup(name, year):
    """在咕噜里找同一部片并取出白名单线路。
    返回 'ok'（取到）/ 'miss'（真没有）/ 'retry'（咕噜临时没给，很快再试）。"""
    try:
        return _gl_lookup_real(name, year)
    except Exception as e:
        _gl_say('查询出错', e)
        return 'retry', None


def _gl_lookup_real(name, year):
    cl = _gl_client()
    cards = (cl.searchContent(name, False) or {}).get('list') or []
    if not cards:
        _gl_say('「%s」咕噜搜索无结果' % name)
        return 'retry', None
    yq = _gl_year_of(year)
    cands = []
    for i, card in enumerate(cards[:30]):
        cname = text(card.get('vod_name'))
        if not cname or not text(card.get('vod_id')):
            continue
        tier = _gl_tier(name, cname)
        if tier > 1:
            continue
        yc = _gl_year_of(card.get('vod_remarks'))
        if yq and yc and yq != yc:
            continue                     # 年份对不上：续集/旧版，不是同一部
        if tier == 1 and not (yq and yc):
            continue                     # 只是名字包含时，必须有年份能核对才认
        cands.append((tier, i, str(card.get('vod_id'))))
    cands.sort()
    _gl_say('「%s」候选 %d' % (name, len(cands)))
    if not cands:
        return 'miss', None
    got = None
    for tier, i, vid in cands[:4]:
        r = cl.detailContent([vid]) or {}
        vod = (r.get('list') or [{}])[0]
        froms = str(vod.get('vod_play_from') or '').split('$$$')
        urls = str(vod.get('vod_play_url') or '').split('$$$')
        for j, lab in enumerate(froms):
            lab = lab.strip()
            if j < len(urls) and lab in GL_LINES and urls[j].strip():
                _gl_say('「%s」命中 %s' % (name, lab))
                return 'ok', (['%s%s' % (GL_LABEL_PREFIX, lab)], [urls[j]])
        if not r.get('list'):
            got = 'retry'                 # 详情没取回来（多半是咕噜那边临时拒绝），不算真的没有
    _gl_say('「%s」无白名单线路 %s' % (name, got or ''))
    return got or 'miss', None


def _gl_build(name, year):
    key = norm_key(name) + '|' + _gl_year_of(year)
    state, got = _gl_lookup(name, year)
    ttl = {'ok': GL_TTL_OK, 'miss': GL_TTL_MISS}.get(state, GL_TTL_RETRY)
    with _gl_lock:
        _gl_cache[key] = (got, _gl_time.time() + ttl)
        _gl_pending.pop(key, None)
        while len(_gl_cache) > _GL_MAX_CACHE:
            _gl_cache.pop(next(iter(_gl_cache)))
    return got


def _gl_tokenized(block, old_url, vid):
    """把咕噜的剧集串改写成接入层能识别的标识。
    标识 = gl4k@<咕噜编码>@<首条影探线路同一集的地址>@<影探片id>@<第几集>
    影探各原线路的地址另存在内存表里，回落时按同一集逐条试。"""
    table = []
    for line in old_url.split('$$$'):
        table.append([e.split('$', 1)[1] if '$' in e else '' for e in line.split('#')])
    if vid and table:
        with _gl_lock:
            _gl_fb[str(vid)] = table
            while len(_gl_fb) > _GL_MAX_CACHE:
                _gl_fb.pop(next(iter(_gl_fb)))
    first = table[0] if table else []
    out = []
    for i, entry in enumerate(block.split('#')):
        sep = entry.find('$')
        if not entry or sep <= 0 or sep >= len(entry) - 1:
            continue
        fb = first[i] if i < len(first) and first[i] else (first[0] if first and first[0] else '')
        out.append('%s$%s%s@%s@%s@%d' % (entry[:sep], _GL_TOKEN,
                                         _gl_enc(entry[sep + 1:]), _gl_enc(fb),
                                         _gl_enc(vid or ''), i))
    return '#'.join(out)


def _gl_fallback(flag, first_fb, vid, idx, vipFlags):
    """咕噜这条线拿不到能播的地址时：按同一集，依次试影探原线路（最多 3 条）。"""
    cands = []
    table = _gl_fb.get(vid) if vid else None
    if table:
        for line in table:
            if 0 <= idx < len(line) and line[idx]:
                cands.append(line[idx])
        if not cands and table and table[0]:
            pick = table[0][min(idx, len(table[0]) - 1)]
            if pick:
                cands.append(pick)
    if first_fb and first_fb not in cands:
        cands.append(first_fb)
    for cand in cands[:3]:
        try:
            r = play(cand)
        except Exception as e:
            _gl_say('回落线路失败', e)
            continue
        url = text((r or {}).get('url'))
        if url and (not GL_PROBE or probe_alive(url)):
            _gl_say('已回落影探原线路')
            return r
    return {'parse': 0, 'url': '', 'header': dict(PARSE_HEADERS)}


def _gl_attach(vod):
    name = text(vod.get('vod_name'))
    if not name:
        return
    year = vod.get('vod_year')
    key = norm_key(name) + '|' + _gl_year_of(year)
    with _gl_lock:
        item = _gl_cache.get(key)
        if item and item[1] <= _gl_time.time():
            _gl_cache.pop(key, None)
            item = None
        fut = _gl_pending.get(key)
        if item is None and fut is None:
            fut = _gl_pool.submit(_gl_build, name, year)
            _gl_pending[key] = fut
    if item is None:
        try:
            got = fut.result(timeout=GL_DETAIL_BUDGET)
        except _GL_TIMEOUT:
            return
        except Exception as e:
            _gl_say('后台查询失败', e)
            return
    else:
        got = item[0]
    if not got:
        return
    old_from = str(vod.get('vod_play_from') or '')
    old_url = str(vod.get('vod_play_url') or '')
    if GL_LABEL_PREFIX in old_from:
        return
    play = _gl_tokenized(got[1][0], old_url, vod.get('vod_id'))
    if not play:
        return
    pair = [(got[0][0], play)]
    rest = [(old_from, old_url)] if old_from and old_url else []
    pairs = pair + rest if GL_4K_FIRST else rest + pair
    vod['vod_play_from'] = '$$$'.join(p[0] for p in pairs)
    vod['vod_play_url'] = '$$$'.join(p[1] for p in pairs)


# 注意：类体里不能写 Spider.xxx(self) —— 那个名字在调用时已指向本类自己，会无限递归。
#       所以先把上一层 Spider 存进 _GL_BASE，一律通过它调用。
_GL_BASE = Spider


class Spider(_GL_BASE):
    def init(self, extend=''):
        _GL_BASE.init(self, extend)
        _gl_pool.submit(_gl_warm)

    def detailContent(self, ids):
        res = detail(ids)
        for vod in (res or {}).get('list') or []:
            try:
                _gl_attach(vod)
            except Exception as e:
                _gl_say('挂载失败', e)
        return res

    def playerContent(self, flag, id, vipFlags):
        raw = id[0] if isinstance(id, (list, tuple)) and id else id
        raw = text(raw)
        tail = raw.split('$', 1)[1] if '$' in raw else raw
        if not tail.startswith(_GL_TOKEN):
            return _GL_BASE.playerContent(self, flag, id, vipFlags)
        encoded, first_fb, vid, idx = '', '', '', 0
        try:
            parts = tail[len(_GL_TOKEN):].split('@')
            encoded, first_fb, vid = _gl_dec(parts[0]), _gl_dec(parts[1]), _gl_dec(parts[2])
            idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        except Exception as e:
            _gl_say('标识解不开', e)
        url, header = '', {}
        if encoded:
            try:
                r = _gl_client().playerContent(flag, [encoded], vipFlags) or {}
                url = text(r.get('url'))
                header = object_of(r.get('header'))
            except Exception as e:
                _gl_say('取流出错', e)
                url = ''
            if url and GL_PROBE:
                try:
                    if not probe_alive(url):
                        _gl_say('咕噜链已失效，回落影探')
                        url = ''
                except Exception:
                    pass
        if url:
            return {'parse': 0, 'url': url,
                    'header': header or dict(PARSE_HEADERS)}
        return _gl_fallback(flag, first_fb, vid, idx, vipFlags)

    def destroy(self):
        _GL_BASE.destroy(self)
        try:
            _gl_pool.shutdown(wait=False)
        except Exception:
            pass
