# -*- coding: utf-8 -*-
"""
国内 AI 服务对接（豆包语音 / 腾讯云数智人口型同步 / 火山 MediaKit 预留）。

原则（严格遵守任务书第六条）：
  1. 全部是真实 HTTP 调用，没有任何假数据/模拟成功。
  2. 未配置 Key 时明确返回错误，前端据此显示"待配置"，绝不显示成已启用。
  3. Key 只从服务器环境变量读取（由 app.py 的 /ctl/keys 写入 .env），
     绝不下发到浏览器。
  4. 不修改 OpenMontage 原有后端与核心流程，只是往现有能力表注册新能力。

端点来源（均已查证官方文档）：
  - 豆包/火山语音合成: https://openspeech.bytedance.com/api/v1/tts
  - 豆包声音复刻(创建音色): https://openspeech.bytedance.com/api/v1/tts/clone (appId 维度)
  - 腾讯云数智人视频免训练:
      POST https://vcl.tencentcloudapi.com/v2/ivh/videomaker/broadcastservice/videomakenotrain
      （也支持旧域名 broadcastservice.tencentcloudapi.com，可用 TENCENT_ENDPOINT 覆盖）
      Header: X-AppKey / X-AccessToken（AccessToken 由 SecretKey 生成，见 _tc_access_token）
  - 腾讯云进度查询: /v2/ivh/videomaker/broadcastservice/getvideomakeprogress
  - 火山 MediaKit: https://visual.volcengineapi.com  OpenAPI(Action/Version/签名)，预留可配置。
"""
import os
import re
import time
import uuid
import base64
import hashlib
import hmac
import json
import requests
from pathlib import Path

ROOT = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)
OUT_DIR = ROOT / "capability_outputs"    # 旧公共目录：只在拿不到用户上下文时兜底
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _out_dir() -> Path:
    """当前用户自己的输出目录（/data/www/mp4/<手机号>/outputs）。

    上下文拿不到（后台线程没带过来）时回落到旧的公共目录，绝不写进别人目录。
    """
    try:
        import user_ctx as U
        if U.user_key() != "_shared":
            d = U.out_dir("video")
            d.mkdir(parents=True, exist_ok=True)
            return d
    except Exception:
        pass
    return OUT_DIR

DOUBAO_TTS_URL = os.environ.get("DOUBAO_TTS_URL", "https://openspeech.bytedance.com/api/v1/tts")
DOUBAO_CLONE_URL = os.environ.get("DOUBAO_CLONE_URL", "https://openspeech.bytedance.com/api/v1/tts/clone")
DOUBAO_VOICE_LIST_URL = os.environ.get("DOUBAO_VOICE_LIST_URL", "https://openspeech.bytedance.com/api/v1/voices")
# v3 新版接口（2026 现行官方版本；v1 已陆续停用，克隆旧地址 /api/v1/tts/clone 已 404）
DOUBAO_V3_TTS_URL = os.environ.get("DOUBAO_V3_TTS_URL",
                                   "https://openspeech.bytedance.com/api/v3/tts/unidirectional")
DOUBAO_V3_CLONE_URL = os.environ.get("DOUBAO_V3_CLONE_URL",
                                     "https://openspeech.bytedance.com/api/v3/tts/voice_clone")
DOUBAO_V3_VOICE_URL = os.environ.get("DOUBAO_V3_VOICE_URL",
                                     "https://openspeech.bytedance.com/api/v3/tts/get_voice")
TENCENT_ENDPOINT = os.environ.get("TENCENT_ENDPOINT", "https://gw.tvs.qq.com")
TENCENT_LIPSYNC_PATH = "/v2/ivh/videomaker/broadcastservice/videomakenotrain"
TENCENT_PROGRESS_PATH = "/v2/ivh/videomaker/broadcastservice/getvideomakeprogress"
VOLC_MEDIAKIT_ENDPOINT = os.environ.get("VOLC_MEDIAKIT_ENDPOINT", "https://mediakit.cn-beijing.volces.com")


def _result(ok, data=None, error=None, artifacts=None):
    return {"ok": bool(ok), "data": data or {}, "error": error, "artifacts": artifacts or []}


def _env(name, explicit=None):
    """Key 只从服务器环境变量读，explicit 仅用于内部测试，绝不接受前端传 Key。"""
    return (explicit or os.environ.get(name, "")).strip()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


# ==================== 服务配置状态（供前端显示"待配置/已配置"）====================

def service_status():
    """只返回是否已配置（布尔），绝不返回 Key 明文。
    配置状态统一由后端对接中心 model_providers.py 判定（唯一登记处）。"""
    try:
        import model_providers as MP
        return MP.status()
    except Exception:
        # 兜底：对接文件缺失时退回本地判断，保证服务不受影响
        def has(*names):
            return all(bool(_env(n)) for n in names)
        return {
            "deepseek": has("ANTHROPIC_AUTH_TOKEN"),
            "doubao": has("DOUBAO_API_KEY") or (has("DOUBAO_APP_ID", "DOUBAO_ACCESS_TOKEN")),
            "tencent": has("TENCENT_APPKEY") and (has("TENCENT_SECRETKEY") or has("TENCENT_ACCESS_TOKEN")),
            "volc_mediakit": has("VOLC_ACCESS_KEY_ID", "VOLC_SECRET_ACCESS_KEY"),
            "elevenlabs": has("ELEVENLABS_API_KEY"),
            "fish": has("FISH_AUDIO_API_KEY"),
            "kling": has("KLING_API_KEY"),
        }


# ==================== 1. 豆包语音（火山引擎）====================

DOUBAO_VOICES = [
    {"voice_type": "BV001_streaming", "name": "通用女声", "gender": "女", "style": "标准清晰"},
    {"voice_type": "BV002_streaming", "name": "通用男声", "gender": "男", "style": "标准清晰"},
    {"voice_type": "BV005_streaming", "name": "温柔女声", "gender": "女", "style": "温柔自然"},
    {"voice_type": "BV007_streaming", "name": "专业女播音", "gender": "女", "style": "新闻播报"},
    {"voice_type": "BV011_streaming", "name": "专业男播音", "gender": "男", "style": "新闻播报"},
    {"voice_type": "BV700_streaming", "name": "精品女声", "gender": "女", "style": "自然逼真"},
]

# v3（豆包语音合成大模型 2.0）已实测可用的官方音色；配 X-Api-Key 使用，支持 21+ 国语种。
# 注意：这里只放**确认存在**的 ID，不猜。账号里还有哪些音色，用 voices_from_api() 实时拉，
# 或在页面填「自定义音色 ID」直接使用（控制台里看到什么就能填什么）。
DOUBAO_V3_VOICES = [
    {"voice_type": "zh_female_vv_uranus_bigtts", "name": "Vivi 女声 2.0", "gender": "女", "style": "自然女主播"},
    {"voice_type": "zh_female_xiaohe_uranus_bigtts", "name": "小何 女声 2.0", "gender": "女", "style": "亲切自然"},
    {"voice_type": "zh_female_linjianvhai_uranus_bigtts", "name": "邻家女孩 2.0", "gender": "女", "style": "年轻活力"},
    {"voice_type": "zh_female_tianmeitaozi_uranus_bigtts", "name": "甜美桃子 2.0", "gender": "女", "style": "甜美少女"},
    {"voice_type": "zh_female_gaolengyujie_uranus_bigtts", "name": "高冷御姐 2.0", "gender": "女", "style": "成熟干练"},
    {"voice_type": "zh_male_yangguangqingnian_uranus_bigtts", "name": "阳光青年 2.0", "gender": "男", "style": "清爽男声"},
    {"voice_type": "zh_male_xuanyijieshuo_uranus_bigtts", "name": "悬疑解说 2.0", "gender": "男", "style": "旁白叙述"},
    {"voice_type": "zh_male_shenyeboke_uranus_bigtts", "name": "深夜播客 2.0", "gender": "男", "style": "低沉磁性"},
    {"voice_type": "zh_male_tiancaitongsheng_uranus_bigtts", "name": "天才童声 2.0", "gender": "童", "style": "童声"},
]

# 从账号实时拉全部音色（豆包控制台里开通的全部音色）。拉不到就返回空，由页面回退内置表。
_VOICE_LIST_PATHS = ("/api/v3/tts/voice/list", "/api/v3/voice/list",
                     "/api/v3/tts/voices", "/api/v3/voice/voices")


def voices_from_api(api_key=None, base_url=None):
    """尝试调用官方音色列表接口，把账号里所有可用音色取出来。
    官方没有稳定公开该接口时返回 (False, 提示)，绝不编造音色。"""
    import requests as _rq
    hdr = _doubao_v3_headers(api_key)
    if not hdr:
        return False, "未配置豆包语音 Key", []
    base = (base_url or _env("DOUBAO_V3_TTS_URL")
            or "https://openspeech.bytedance.com").split("/api/")[0].rstrip("/")
    for path in _VOICE_LIST_PATHS:
        try:
            r = _rq.get(base + path, headers=hdr, timeout=15)
            if r.status_code != 200:
                continue
            d = r.json()
        except Exception:
            continue
        items = None
        for key in ("data", "voices", "voice_list", "result"):
            v = d.get(key)
            if isinstance(v, list):
                items = v
                break
            if isinstance(v, dict):
                for k2 in ("voices", "voice_list", "list"):
                    if isinstance(v.get(k2), list):
                        items = v[k2]
                        break
            if items:
                break
        if items:
            out = []
            for it in items:
                vid = it.get("voice_type") or it.get("voice_id") or it.get("id")
                if not vid:
                    continue
                out.append({"voice_type": vid,
                            "name": it.get("name") or it.get("voice_name") or vid,
                            "gender": it.get("gender") or "",
                            "style": it.get("style") or it.get("description") or "",
                            "lang": it.get("language") or it.get("lang") or "",
                            "source": "api"})
            if out:
                return True, "", out
    return False, "官方未提供音色列表接口（用自定义音色 ID 或内置音色）", []

# 多语种官方音色映射（来源：火山引擎官方「小模型音色列表」，真实 voice_type）。
# BV001 等中文音色只支持中英；外语必须用对应语种的官方音色，否则念不出来。
# language 值统一用 v3 语种代码（es-mx/pt-br/th/vi…），v1 通道内部自动转换（esmx/ptbr/thth/vivn）。
# 多语种音色：BV421 支持跨语种（同一音色念不同语言），其它语种靠 explicit_language 指定
_MULTI = "BV421_streaming"
DOUBAO_LANG_VOICE = {
    "en":    {"voice_type": "BV503_streaming", "name": "活力女声-Ariana（美式英语）", "language": "en"},
    "ja":    {"voice_type": "BV522_streaming", "name": "气质女声（日语）", "language": "ja"},
    "yue":   {"voice_type": "BV026_streaming", "name": "港剧男神（粤语）", "language": None},
    "ko":    {"voice_type": _MULTI, "name": "多语种女声（韩语）", "language": "ko"},
    "es":    {"voice_type": "BV065_streaming", "name": "气质御姐（墨西哥西语）", "language": "es-mx"},
    "pt":    {"voice_type": "BV530_streaming", "name": "活力女声（巴西葡语）", "language": "pt-br"},
    "th":    {"voice_type": _MULTI, "name": "天才少女（泰语）", "language": "th"},
    "vi":    {"voice_type": _MULTI, "name": "天才少女（越南语）", "language": "vi"},
    "id":    {"voice_type": _MULTI, "name": "天才少女（印尼语）", "language": "id"},
    "ms":    {"voice_type": _MULTI, "name": "多语种女声（马来语）", "language": "ms"},
    "fil":   {"voice_type": _MULTI, "name": "多语种女声（菲律宾语）", "language": "fil"},
    "hi":    {"voice_type": _MULTI, "name": "多语种女声（印地语）", "language": "hi"},
    "de":    {"voice_type": _MULTI, "name": "多语种女声（德语）", "language": "de"},
    "fr":    {"voice_type": _MULTI, "name": "多语种女声（法语）", "language": "fr"},
    "it":    {"voice_type": _MULTI, "name": "多语种女声（意大利语）", "language": "it"},
    "ru":    {"voice_type": _MULTI, "name": "多语种女声（俄语）", "language": "ru"},
    "ar":    {"voice_type": _MULTI, "name": "多语种女声（阿拉伯语）", "language": "ar"},
    "tr":    {"voice_type": _MULTI, "name": "多语种女声（土耳其语）", "language": "tr"},
    "pl":    {"voice_type": _MULTI, "name": "多语种女声（波兰语）", "language": "pl"},
    "hu":    {"voice_type": _MULTI, "name": "多语种女声（匈牙利语）", "language": "hu"},
    "nl":    {"voice_type": _MULTI, "name": "多语种女声（荷兰语）", "language": "nl"},
}

# v1 通道的语种参数映射（仅这四个语种码 v1 才认识，其余不传）
_V1_LANG_MAP = {"es-mx": "esmx", "pt-br": "ptbr", "th": "thth", "vi": "vivn"}
# v3 通道合法语种代码（官方 explicit_language 支持集）
_V3_LANG_CODES = {"zh-cn", "en", "ja", "ko", "es-mx", "es-es", "id", "pt-br", "pt", "it", "de",
                  "fr", "th", "vi", "ru", "ar", "hi", "tr", "ms", "fil", "pl", "hu", "nl"}


def _doubao_v3_headers(api_key=None, app_id=None, access_token=None):
    """v3 鉴权头：新版控制台 DOUBAO_API_KEY 优先；旧版控制台 APP ID + Access Token 兼容。"""
    api_key = _env("DOUBAO_API_KEY", api_key)
    if api_key:
        return {"X-Api-Key": api_key}
    app_id = _env("DOUBAO_APP_ID", app_id)
    access_token = _env("DOUBAO_ACCESS_TOKEN", access_token)
    if app_id and access_token:
        return {"X-Api-App-Key": app_id, "X-Api-Access-Key": access_token}
    return None


_VOICE_CACHE = {"ts": 0.0, "api": [], "note": ""}


def _site_voices():
    """站点公共音色：站长自己花钱复刻、开放给所有账号共用。

    配置：.env 里 SITE_VOICES='S_vbDeTbxn2:站长声音'（逗号分隔可配多个）；
    留空字符串则完全不出现。默认就是站长那一个复刻音。
    """
    raw = _env("SITE_VOICES", "S_vbDeTbxn2:站长声音") or ""
    out = []
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        sep = ":" if ":" in part else ("：" if "：" in part else "")
        if sep:
            vid, name = part.split(sep, 1)
        else:
            vid, name = part, "站长声音"
        vid, name = vid.strip(), (name.strip() or "站长声音")
        if not vid:
            continue
        out.append({"voice_type": vid, "name": name, "gender": "",
                    "style": "复刻 · 公共音色", "lang": "zh",
                    "clone": True, "public": True})
    return out


def _ali_voices_for_dropdown():
    """当前账号在「AI 声音中心」创建好、已就绪的阿里云复刻音色。

    带 clone:true 是硬要求：前端和下游靠这个标记判定「不是系统配音员」，
    一旦漏了，选了自己的声音也会被当成官方音色替换掉（用户最在意的串音问题）。
    只有 status=OK 的才进下拉——DEPLOYING 的音色拿去合成必然失败。
    """
    try:
        import voice_center_api as VC
        rows = VC._load_voices()
        return [{"voice_type": r["id"], "name": r.get("name") or "我的声音",
                 "gender": "", "style": "阿里云复刻 · 我的专属声音",
                 "lang": r.get("language") or "zh", "clone": True, "ali": True}
                for r in rows if r.get("status") == "OK" and r.get("id")]
    except Exception:
        return []


def doubao_voices(refresh=False):
    """返回可选音色：内置已实测音色 + 账号里实时拉到的全部音色（缓存 10 分钟）。
    配了新版 API Key（v3 大模型 2.0）→ 2.0 音色；旧版凭据 → BV 音色。
    2026-12-08：合并阿里云百炼复刻的「我的专属声音」，置顶——全站音色下拉自动出现。"""
    builtin = DOUBAO_V3_VOICES if _env("DOUBAO_API_KEY") else DOUBAO_VOICES
    now = time.time()
    if refresh or now - _VOICE_CACHE["ts"] > 600:
        ok, note, lst = voices_from_api()
        _VOICE_CACHE.update({"ts": now, "api": lst if ok else [], "note": note})
    seen = {v["voice_type"] for v in builtin}
    merged = list(builtin) + [v for v in _VOICE_CACHE["api"] if v["voice_type"] not in seen]
    # 站点公共音色（站长复刻，全站共用）排最前，且优先于账号 API 拉回来的同 ID 条目：
    # 必须带 clone 标记，否则前端会把它当系统配音员、一键成片时被拦下。
    _pub = _site_voices()
    # 自己账号的专属声音优先于站点公共音色：选了它就必须用它，绝不能被替换
    _ali = _ali_voices_for_dropdown()
    _pri = _ali + _pub
    _pri_ids = {v["voice_type"] for v in _pri}
    merged = _pri + [v for v in merged if v["voice_type"] not in _pri_ids]
    lang_voices = [{"voice_type": v["voice_type"], "name": v["name"],
                    "gender": "", "style": f"外语·{k}", "lang": k}
                   for k, v in DOUBAO_LANG_VOICE.items()]
    # 只要阿里云复刻链路配好了，配音通路就算"已接通"——豆包欠费不影响专属声音
    _ali_ok = False
    try:
        import ali_voice as AV
        _ali_ok = bool(AV.configured() and _ali)
    except Exception:
        pass
    return _result(True, {"voices": merged, "lang_voices": lang_voices,
                          "api_count": len(_VOICE_CACHE["api"]),
                          "api_note": _VOICE_CACHE["note"],
                          "ali_voice_count": len(_ali),
                          "custom_hint": "控制台里看到的音色 ID 都能直接填到「自定义音色 ID」用",
                          "configured": bool(service_status()["doubao"]) or _ali_ok})


_DOUBAO_RES_CACHE = {"res": ""}

# 各账号在控制台开通的资源名不同，按顺序试；命中后缓存，后续只发一次
# 2026-12-08 用户明确要求「以后不要调用 音色-后付费 模型」：
#   volc.service_type.10029 = 语音合成大模型的**后付费**资源（按量计费，欠费就是它烧出来的），
#   默认从候选里剔除，只走预付费资源包 seed-tts-*。要恢复把 DOUBAO_ALLOW_POSTPAID=1 写进 .env。
#
# 「音色-后付费」在控制台对应的就是 1.0 那批 BV 音色（按音色后付费售卖），
# 所以 v1 分支（BV 小模型）也一并默认关闭，见 _allow_postpaid()。
_PAID_RES = {"volc.service_type.10029"}
_V3_RES_TTS = ["seed-tts-2.0", "volc.service_type.10029", "seed-tts-1.0", ""]
_V3_RES_CLONE = ["seed-icl-2.0", "volc.service_type.10029", "volc.megatts.voiceclone", ""]


def _allow_postpaid():
    """是否允许走后付费语音资源。默认 False（用户要求：不调用 音色-后付费 模型）。"""
    v = str(_env("DOUBAO_ALLOW_POSTPAID") or "0").strip().lower()
    return v in ("1", "true", "yes", "on")


def _allow_clone():
    """是否允许**新发起**声音复刻。默认 False（用户要求：不再产生 138 元/个的复刻费）。

    注意这只拦「再造一个新音色」，跟「用已经复刻好的音色配音」完全无关——
    已存在的 S_xxx 音色照样能合成，按字符几分钱。
    确需新增音色时，在服务器 .env 设 DOUBAO_ALLOW_CLONE=1 再重启。
    """
    v = str(_env("DOUBAO_ALLOW_CLONE") or "0").strip().lower()
    return v in ("1", "true", "yes", "on")


CLONE_BLOCKED_MSG = (
    "已禁用「声音复刻」：每复刻一个音色约 138 元（后付费槽位费，按年可能还有存储费）。"
    "已经复刻好的音色不受影响，照常可以用来配音；"
    "确实要再新增音色，请在服务器 .env 设 DOUBAO_ALLOW_CLONE=1 后重启服务。"
)


def _doubao_res_ids(is_clone=False):
    env = _env("DOUBAO_RESOURCE_ID")
    if env:
        return [env]
    base = list(_V3_RES_CLONE if is_clone else _V3_RES_TTS)
    # 只对「系统音色」收紧：用户要求不要再花后付费的钱。
    # 克隆音（S_ / custom_ / @clone@）走全资源——那是用户花了钱复刻的自己的声音，
    # 绝不能因为省钱开关把它卡住；切掉 10029 会让复刻 1.0 音色直接 403 合成失败。
    if not _allow_postpaid() and not is_clone:
        base = [r for r in base if r not in _PAID_RES]
    cached = _DOUBAO_RES_CACHE.get("res")
    if cached and cached in base:
        return [cached] + [r for r in base if r != cached]
    return base


def _doubao_tts_v3(text, voice_type, speed, volume, format, language, headers, output_path):
    """v3 单向流式合成。resource_id 逐个试（不同账号开通的资源名不一样，
    常见 403 code=3001「requested resource not granted」就是 resource_id 不匹配）。"""
    is_clone = is_clone_voice(voice_type)
    last = None
    for rid in _doubao_res_ids(is_clone):
        r = _doubao_tts_v3_once(text, voice_type, speed, volume, format,
                                language, headers, output_path, rid)
        if r.get("ok"):
            if rid:
                _DOUBAO_RES_CACHE["res"] = rid
            return r
        last = r
        e = str(r.get("error") or "")
        # 只有「资源未授权」才换 resource_id 重试，其它错误直接上报
        if ("3001" in e) or ("not granted" in e) or ("resource_id" in e):
            continue
        return r
    return last or _result(False, error="豆包合成失败")


def _doubao_tts_v3_once(text, voice_type, speed, volume, format, language,
                        headers, output_path, resource_id=""):
    """按指定 resource_id 发一次 v3 合成请求（空串表示不带该头，走服务端默认）。"""
    try:
        h = dict(headers)
        h["Content-Type"] = "application/json"
        h["X-Api-Request-Id"] = str(uuid.uuid4())
        if resource_id:
            h["X-Api-Resource-Id"] = resource_id
        ap = {"format": format, "sample_rate": 24000}
        try:
            sr = int(round((float(speed) - 1) * 100))
            if sr:
                ap["speech_rate"] = max(-50, min(100, sr))
            lr = int(round((float(volume) - 1) * 100))
            if lr:
                ap["loudness_rate"] = max(-50, min(100, lr))
        except Exception:
            pass
        rp = {"text": text, "speaker": voice_type, "audio_params": ap}
        lang = (language or "").strip()
        if lang and lang in _V3_LANG_CODES:
            rp["explicit_language"] = lang
        resp = requests.post(DOUBAO_V3_TTS_URL, headers=h,
                             json={"user": {"uid": "workbench"}, "req_params": rp},
                             stream=True, timeout=180)
        if resp.status_code != 200:
            return _result(False, error=f"豆包合成 HTTP {resp.status_code}: {resp.text[:300]}")
        buf = bytearray()
        last_err = None
        for line in resp.iter_lines(decode_unicode=True):
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            code = ev.get("code", 0)
            if code == 20000000:      # 合成完成事件，不是报错
                break
            if code == 0 and ev.get("data"):
                buf.extend(base64.b64decode(ev["data"]))
            elif code != 0:
                last_err = f"{code} {ev.get('message') or ''}"
        if not buf:
            return _result(False, error="豆包合成失败: " + str(last_err or "服务端未返回音频"))
        out = Path(output_path or (_out_dir() / f"doubao_tts_{int(time.time())}.{format}"))
        out.write_bytes(bytes(buf))
        return _result(True, {"output": str(out), "size": len(buf),
                              "voice_type": voice_type}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def _doubao_tts_v1(text, voice_type, speed, volume, pitch, emotion, app, token,
                   output_path, format, language):
    """旧版 v1 合成（小模型 BV 音色，老控制台凭据）。"""
    try:
        audio_cfg = {"voice_type": voice_type, "encoding": format,
                     "speed_ratio": float(speed), "volume_ratio": float(volume),
                     "pitch_ratio": float(pitch), "emotion": emotion}
        v1lang = _V1_LANG_MAP.get((language or "").strip())
        if v1lang:
            audio_cfg["language"] = v1lang
        payload = {
            "app": {"appid": app, "token": "access_token", "cluster": "volcano_tts"},
            "user": {"uid": "workbench"},
            "audio": audio_cfg,
            "request": {"reqid": str(uuid.uuid4()), "text": text,
                        "text_type": "plain", "operation": "query"},
        }
        headers = {"Authorization": f"Bearer;{token}", "Content-Type": "application/json"}
        r = requests.post(DOUBAO_TTS_URL, json=payload, headers=headers, timeout=180)
        if r.status_code != 200:
            return _result(False, error=f"豆包 HTTP {r.status_code}: {r.text[:300]}")
        j = r.json()
        # 成功码 3000；data 为 base64 音频
        if str(j.get("code")) != "3000" or not j.get("data"):
            return _result(False, error=f"豆包合成失败: {j.get('message') or j.get('code')} {str(j)[:300]}")
        raw = base64.b64decode(j["data"])
        out = Path(output_path or (_out_dir() / f"doubao_tts_{int(time.time())}.{format}"))
        out.write_bytes(raw)
        return _result(True, {"output": str(out), "size": len(raw),
                              "voice_type": voice_type, "duration": j.get("duration")},
                       artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


_V1_STATE = {"granted": None}   # None=未探测 / True=v1 可用 / False=v1 未开通（只走 v3）

# ---- 克隆音色统一标识 ----
# 豆包返回的克隆 speaker_id 格式不固定（可能是数字/字母/其它前缀），靠 startswith("custom_")
# 猜会漏判 → 一旦漏判，合成失败时就会被兜底换成系统配音员 Vivi，用户选的克隆音就失效了。
# 所以给所有克隆音色在存储/传输时统一加 @clone@ 前缀（豆包合法音色 ID 绝不含 @），
# 合成前再剥离还原成真实 speaker_id 传给豆包。这样 100% 认得出克隆音，绝不误换系统音。
CLONE_PREFIX = "@clone@"

def is_clone_voice(vt):
    """是否为用户专属音色。新记录带 @clone@；兼容历史 custom_/S_/_icl 格式；
    2026-12-08 起 ali: 前缀（阿里云百炼复刻音）也算——它同样绝不能被换成系统配音员。"""
    s = str(vt or "")
    return (s.startswith(CLONE_PREFIX) or s.startswith(("S_", "custom_"))
            or ("_icl" in s) or s.startswith("ali:"))

def clone_real_id(vt):
    """还原成豆包真实 speaker_id（剥离内部标记，合成时要用真实 ID）。
    ali: 前缀必须原样保留——后端分流靠它识别阿里云音色，剥掉就会串到系统配音员。"""
    s = str(vt or "")
    return s[len(CLONE_PREFIX):] if s.startswith(CLONE_PREFIX) else s


def doubao_tts(text, voice_type="zh_female_vv_uranus_bigtts", speed=1.0, volume=1.0,
               pitch=1.0, emotion="happy", app_id=None, access_token=None,
               output_path=None, format="mp3", language=None):
    """豆包语音合成。BV 小模型音色走 v1；2.0 大模型音色走 v3（resource_id 自动试）。
    自适应路由：v1 一旦遇到「资源未开通」就记住，之后 BV 音色直接走 v3（2.0 链路）；
    全部失败时最后兜底换 Vivi 2.0 大模型音色重试，尽量不空手而归。"""
    # 【阿里云复刻音色统一分流】2026-12-08
    # 用户选了「我的专属声音」(ali: 前缀) 时，只走阿里云百炼 CosyVoice，
    # 绝不进豆包链路、绝不退回任何系统配音员。豆包欠费也完全不影响这条链路。
    # 必须在 h3 豆包凭据检查之前分流，否则豆包没配 Key 会把专属声音一起挡掉。
    if str(voice_type or "").startswith("ali:"):
        import ali_voice as AV
        if not text:
            return _result(False, error="文案 text 必填")
        out = Path(output_path or (_out_dir() / f"myvoice_{int(time.time())}.mp3"))
        r = AV.synthesize(text, voice_type, language=language or "zh",
                          speed=speed, out_path=str(out), fmt=format or "mp3")
        if not r.get("ok"):
            return _result(False, error=r.get("error") or "阿里云复刻音色合成失败")
        d = dict(r.get("data") or {})
        return _result(True, d, artifacts=[str(out)])

    app = _env("DOUBAO_APP_ID", app_id)
    token = _env("DOUBAO_ACCESS_TOKEN", access_token)
    h3 = _doubao_v3_headers(app_id, access_token)
    if not text:
        return _result(False, error="文案 text 必填")
    if not h3:
        return _result(False, error="豆包语音未配置：请在后台填 DOUBAO_API_KEY（新版控制台）或 DOUBAO_APP_ID + DOUBAO_ACCESS_TOKEN（旧版）")
    # 合成必须用豆包真实音色 ID：传输层的 @clone@ 内部标记要先剥离。
    _real_vt = clone_real_id(voice_type)
    is_bv = _real_vt.startswith("BV")
    # 克隆音色统一用 is_clone_voice 判定（@clone@ / custom_ / S_ / _icl 全覆盖）。
    # 用户明确「选哪个就用哪个」——克隆音失败就如实失败，绝不换成系统配音员。
    is_clone = is_clone_voice(voice_type)
    # 「音色-后付费」硬开关（2026-12-08 用户要求）：BV 1.0 小模型音色属于按音色后付费计费的
    # 「音色-后付费」商品，默认直接拒绝，不让它再产生费用。克隆声音和 2.0 预付费音色不受影响。
    if is_bv and not _allow_postpaid():
        return _result(False, error="已禁用「音色-后付费」模型（BV 1.0 音色按音色后付费计费）。"
                                    "请改用你自己克隆的声音，或 2.0 大模型音色；"
                                    "确需开启请在服务器 .env 设置 DOUBAO_ALLOW_POSTPAID=1")

    def _no_grant(r):
        blob = str((r or {}).get("error") or "")
        return ("not granted" in blob or "3001" in blob or "403" in blob
                or "resource" in blob.lower() or "grant" in blob.lower())

    # v1 未开通标记：一旦确认没开通，后续 BV 音色不再浪费一次 v1 调用
    v1_ok = (_V1_STATE["granted"] is not False)

    # 一次合成只允许落一个文件：本次固定一个输出路径，所有尝试(v1/v3/兜底)都写它，
    # 后一次覆盖前一次，杜绝重试过程中同一秒堆出多条 doubao_tts_*.mp3。
    import time as _t
    # 内容指纹当文件名：同一段文本 + 同一音色 + 同一参数 = 同一个文件。
    # 已有完整成品就直接复用，不再打豆包接口——重复点按钮、刷新页面、流水线再合成
    # 都不会二次计费（用户几次测试被扣几百块，很大一部分就是这么重复合成出来的）。
    if output_path:
        _final_out = str(Path(output_path))
    else:
        try:
            _sig = "|".join([str(text), str(voice_type), str(speed), str(volume),
                             str(pitch), str(emotion), str(format), str(language or "")])
            _hpath = _out_dir() / f"doubao_tts_{hashlib.md5(_sig.encode('utf-8')).hexdigest()[:16]}.{format}"
            if (_hpath.exists() and _hpath.stat().st_size > 4096
                    and (_t.time() - _hpath.stat().st_mtime) > 5):
                return _result(True, {"output": str(_hpath), "voice_type": voice_type,
                                      "cached": True, "engine": "doubao"})
            _final_out = str(_hpath)
        except Exception:
            _final_out = str(_out_dir() / f"doubao_tts_{int(_t.time() * 1000)}.{format}")

    # 每日花费护栏（2026-12-08）：当天真实合成量到上限就直接拒绝，
    # 避免「再试一次」把账户刷成欠费。护栏自身异常一律放行，不挡正常业务。
    try:
        import cost_guard as _CG
        _okc, _uc, _lc = _CG.check("tts_chars", len(text))
        if not _okc:
            return _result(False, error=_CG.deny_message("tts_chars", _uc, _lc))
        _okn, _un, _ln = _CG.check("tts_calls", 1)
        if not _okn:
            return _result(False, error=_CG.deny_message("tts_calls", _un, _ln))
        _CG.add("tts_chars", len(text))
        _CG.add("tts_calls", 1)
    except Exception:
        pass

    r1 = r3 = None
    if is_bv and app and token and v1_ok:
        r1 = _doubao_tts_v1(text, _real_vt, speed, volume, pitch, emotion,
                            app, token, _final_out, format, language)
        if r1.get("ok"):
            _V1_STATE["granted"] = True
            return r1
        if _no_grant(r1):
            _V1_STATE["granted"] = False   # 记住：这台账号的 v1 没开通，之后直接走 v3
    r3 = _doubao_tts_v3(text, _real_vt, speed, volume, format, language, h3, _final_out)
    if r3.get("ok"):
        return r3
    if app and token and v1_ok and not is_clone and _allow_postpaid():
        r1b = _doubao_tts_v1(text, _real_vt, speed, volume, pitch, emotion,
                             app, token, _final_out, format, language)
        if r1b.get("ok"):
            return r1b
        if _no_grant(r1b):
            _V1_STATE["granted"] = False
        # 不再提前 return：v1/v3 都失败时继续走下面「换 2.0 配音员」兜底，
        # 否则 BV 音色 403（1.0 未开通）会直接失败，明明 2.0 大模型能发声。
    # 克隆音色失败：如实报错，绝不兜底换成系统配音员（用户「选哪个用哪个」）。
    if is_clone:
        return _result(False, error="你的克隆声音合成失败，请检查该克隆音色是否可用或重新克隆；"
                                    "（本次不会改用系统配音员，保证用的就是你选的声音）")
    # 全部失败：仅 BV/预置音色 → 兜底换 2.0 配音员（Vivi）直走大模型
    if voice_type != "zh_female_vv_uranus_bigtts":
        rf = _doubao_tts_v3(text, "zh_female_vv_uranus_bigtts", speed, volume,
                            format, language, h3, _final_out)
        if rf.get("ok"):
            d = rf.get("data") or {}
            d["fallback_voice"] = "zh_female_vv_uranus_bigtts"
            return rf
        return _result(False, error=_doubao_friendly_error(None, r3, voice_type)
                       + "（已尝试 2.0 配音员兜底仍未成功）")
    return _result(False, error=_doubao_friendly_error(None, r3, voice_type))


def _doubao_friendly_error(r1, r3, voice_type, kind="tts"):
    """把豆包原始报错翻译成一句能照着做的中文。"""
    e1 = str((r1 or {}).get("error") or "")
    e3 = str((r3 or {}).get("error") or "")
    blob = (e1 + " " + e3)
    if "not granted" in blob or "3001" in blob or "resource" in blob.lower():
        _tail = "" if _allow_postpaid() else (
            "（当前已按设置禁用「音色-后付费」资源 volc.service_type.10029；"
            "若账号只开通了该后付费资源，请改开语音合成预付费资源包，"
            "或在 .env 设 DOUBAO_ALLOW_POSTPAID=1 恢复）")
        if kind == "clone":
            return ("豆包声音复刻未开通（403 resource not granted）。"
                    "到豆包语音控制台 → 声音复刻 → 立即开通，再用同一个账号的 API Key 重新保存。")
        if voice_type.startswith("BV"):
            return ("豆包语音未开通该音色所属资源（403 resource not granted）。"
                    "这个 BV 音色是「语音合成 1.0 小模型」，需要到豆包语音控制台开通该服务；"
                    "或者直接换用 2.0 配音员（Vivi / 小何 / 邻家女孩 等）走大模型链路。")
        return ("豆包语音未开通「语音合成大模型」资源（403 resource not granted）。"
                "到豆包语音控制台 → 语音合成大模型 → 立即开通，然后用同一个账号的 API Key 重新保存。"
                + _tail)
    if "load grant" in blob or "grant not found" in blob:
        return "豆包语音凭据无效或已被删除（grant not found）。请重新复制控制台里「语音合成大模型」的 API Key 保存。"
    if "Invalid X-Api-Key" in blob or "45000010" in blob:
        return "豆包 API Key 不对：要用豆包语音控制台「API 管理」里 UUID 格式的 Key，不是方舟的 sk- 开头。"
    if "401" in blob:
        return "豆包鉴权失败（401）：Key 与开通的服务不匹配，请确认 Key 属于已开通的语音合成服务。"
    return (e3 or e1 or "豆包语音合成失败").strip()[:300]


def doubao_clone_voice(name, audio_paths, app_id=None, access_token=None):
    """豆包声音复刻 v3：上传本人声音样本训练克隆音色，返回可用音色 ID。
    官方接口 POST /api/v3/tts/voice_clone（JSON + base64 音频，≤10MB）。
    【硬开关】默认直接拒绝——这条路是 138 元/个的后付费音色槽位费，不经用户明示不得走。"""
    if not _allow_clone():
        return _result(False, error=CLONE_BLOCKED_MSG)
    h = _doubao_v3_headers(app_id, access_token)
    if not h:
        return _result(False, error="豆包声音克隆未配置：请在后台填 DOUBAO_API_KEY（新版控制台）或 DOUBAO_APP_ID + DOUBAO_ACCESS_TOKEN（旧版）")
    files = []
    try:
        import re
        for ap in audio_paths:
            p = Path(ap)
            if not p.exists():
                return _result(False, error=f"声音样本不存在: {ap}")
            files.append(p)
        src = files[0]
        raw = src.read_bytes()
        if len(raw) > 10 * 1024 * 1024:
            return _result(False, error="声音样本超过 10MB 上限，请裁剪到 10-60 秒清晰片段")
        fmt = src.suffix.lower().lstrip(".")
        if fmt == "mpeg":
            fmt = "mp3"
        if fmt not in ("wav", "mp3", "m4a", "aac", "ogg", "opus"):
            return _result(False, error=f"不支持的音频格式: {fmt}（支持 wav/mp3/m4a/aac/ogg）")
        # 生成合规的自定义音色 ID（后付费：首字符字母，8-256 位，字母数字-_）
        base = re.sub(r"[^A-Za-z0-9_-]", "", name or "voice")[:20] or "voice"
        if not re.match(r"^[A-Za-z]", base):
            base = "v" + base
        cid = f"custom_{base}_{int(time.time())}"
        payload = {"speaker_id": "custom_speaker_id", "custom_speaker_id": cid,
                   "audio": {"data": base64.b64encode(raw).decode("ascii"), "format": fmt},
                   "language": 0}
        headers = dict(h)
        headers["Content-Type"] = "application/json"
        headers["X-Api-Request-Id"] = str(uuid.uuid4())
        r = None
        last_err = None
        for rid in _doubao_res_ids(True):
            hh = dict(headers)
            if rid:
                hh["X-Api-Resource-Id"] = rid
            r = requests.post(DOUBAO_V3_CLONE_URL, json=payload, headers=hh, timeout=300)
            if r.status_code == 200:
                if rid:
                    _DOUBAO_RES_CACHE["res"] = rid
                break
            txt = r.text[:300]
            last_err = txt
            if ("3001" in txt) or ("not granted" in txt) or ("resource" in txt.lower()):
                continue  # 资源名不对，换下一个
            break
        if r is None or r.status_code != 200:
            try:
                j = r.json() if r is not None else {}
                return _result(False, error=_doubao_friendly_error(
                    None, {"error": f"豆包克隆失败 {j.get('code')}: {j.get('message') or last_err}"},
                    "", kind="clone"))
            except Exception:
                return _result(False, error=_doubao_friendly_error(
                    None, {"error": f"豆包克隆 HTTP {r.status_code if r is not None else '-'}: {last_err}"},
                    "", kind="clone"))
        j = r.json()
        sid = j.get("speaker_id") or cid
        status = j.get("status")
        if status == 3:
            return _result(False, error=f"豆包克隆训练失败: {j.get('message') or '样本质量不足，请换 10-60 秒清晰人声'}")
        if status not in (1, 2, 4):
            return _result(False, error=f"豆包克隆状态异常 status={status}: {str(j)[:200]}")
        # 统一加内部标记：无论豆包返回的 speaker_id 是什么格式，都能被 is_clone_voice 认出，
        # 合成前由 clone_real_id 剥离还原成真实 ID 传给豆包。杜绝漏判后被换成系统配音员。
        stored_vt = sid if str(sid).startswith(CLONE_PREFIX) else (CLONE_PREFIX + str(sid))
        return _result(True, {"voice_type": stored_vt, "name": name, "status": status,
                              "note": "训练完成" if status in (2, 4) else "训练中，稍后可用"})
    except Exception as e:
        return _result(False, error=str(e))


def doubao_tts_diag():
    """配音自检：逐个 resource_id 发一句 4 字合成，告诉用户到底哪个资源开通了。
    返回 {ok, granted_resource, results:[{resource_id, ok, code, message}]}"""
    h = _doubao_v3_headers()
    if not h:
        return _result(False, error="还没填豆包语音 Key：后台 → 服务配置 → DOUBAO_API_KEY")
    rows = []
    win = ""
    for rid in _doubao_res_ids(False):
        r = _doubao_tts_v3_once("测试", "zh_female_vv_uranus_bigtts", 1.0, 1.0,
                                "mp3", None, h, None, rid)
        err = str(r.get("error") or "")
        code = ""
        for tok in ("3001", "45000010", "401", "403", "404"):
            if tok in err:
                code = tok
                break
        rows.append({"resource_id": rid or "(默认)", "ok": bool(r.get("ok")),
                     "code": code, "message": ("" if r.get("ok") else err[:160])})
        if r.get("ok"):
            win = rid
            if rid:
                _DOUBAO_RES_CACHE["res"] = rid
            break
    return _result(True, {"granted_resource": win or None, "results": rows,
                          "hint": ("已开通可用资源：" + (win or "(默认)")) if win else
                                  "四个资源名都没开通 → 到豆包语音控制台开通「语音合成大模型」后再试"})


# ==================== 2. 腾讯云数智人（视频免训练口型同步）====================

def _tc_access_token(appkey, secretkey):
    """腾讯云数智人 AccessToken（JWT-like，HMAC-SHA256）。"""
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"iss": appkey, "exp": now + 3600, "nbf": now - 30, "jti": str(uuid.uuid4())}
    h = _b64url(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    sign_key = hmac.new(secretkey.encode(), appkey.encode(), hashlib.sha256).digest()
    sig = _b64url(hmac.new(sign_key, f"{h}.{p}".encode(), hashlib.sha256).digest())
    return f"{h}.{p}.{sig}"


def _tc_headers():
    appkey = _env("TENCENT_APPKEY")
    token = _env("TENCENT_ACCESS_TOKEN")
    secret = _env("TENCENT_SECRETKEY")
    if not token and secret:
        token = _tc_access_token(appkey, secret)
    if not appkey or not token:
        return None
    return {"Content-Type": "application/json;charset=utf-8",
            "X-AppKey": appkey, "X-AccessToken": token,
            "AppKey": appkey, "AccessToken": token}


def _tc_signed_url(path):
    """数智人 aPaas 官方鉴权（正式方式）：公共参数放 URL QueryString，
    signature = urlencode(base64(HmacSHA256(签名原文, accesstoken)))。
    签名原文 = 除 signature 外所有参数按字典序 k=v&k=v 拼接。
    官方文档：数智人 aPaas 接口调用方式（gw.tvs.qq.com）。"""
    appkey = _env("TENCENT_APPKEY")
    token = _env("TENCENT_ACCESS_TOKEN")
    secret = _env("TENCENT_SECRETKEY")
    if not token and secret:
        token = _tc_access_token(appkey, secret)
    if not appkey or not token:
        return None
    params = {"appkey": appkey, "timestamp": str(int(time.time()))}
    signing = "&".join(f"{k}={params[k]}" for k in sorted(params))
    sig = base64.b64encode(hmac.new(token.encode(), signing.encode(), hashlib.sha256).digest()).decode()
    from urllib.parse import quote
    host = TENCENT_ENDPOINT.rstrip("/")
    return f"{host}{path}?{signing}&signature={quote(sig, safe='')}"


def tencent_lipsync(ref_video_url, driver="OriginalVoice", audio_url=None,
                    ssml_text=None, timbre_key="female_1", speed=1.0,
                    video_loop=0, mouth_mode="Soft", keep_original_silent=True):
    """腾讯云数智人·视频免训练口型同步。
    driver=OriginalVoice: 用 audio_url 驱动（保留原视频人脸/五官/背景，只动嘴）。
    driver=Text: 用 ssml_text + timbre_key 驱动（男声/女声播音）。
    """
    headers = _tc_headers()
    if headers is None:
        return _result(False, error="腾讯云数智人未配置：请填 TENCENT_APPKEY 和 TENCENT_ACCESS_TOKEN（数智人平台→资源管理中心→基本信息）")
    if not ref_video_url:
        return _result(False, error="原视频 URL 必填（腾讯云要求公网可访问的 URL，本地路径不行）")
    payload = {"Header": {}, "Payload": {"RefVideoUrl": ref_video_url, "DriverType": driver}}
    if driver == "OriginalVoice":
        if not audio_url:
            return _result(False, error="音频驱动模式需要 audio_url")
        payload["Payload"]["InputAudioUrl"] = audio_url
    elif driver == "Text":
        if not ssml_text:
            return _result(False, error="文本驱动模式需要 ssml_text")
        esc = ssml_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        payload["Payload"]["InputSsml"] = esc.replace("\n", "")
        payload["Payload"]["SpeechParam"] = {"TimbreKey": timbre_key, "Speed": float(speed)}
    else:
        return _result(False, error="未知驱动类型: " + str(driver))
    # 保留原视频：输出与输入一致、柔和口型、非说话段保留原状
    payload["Payload"]["VideoLoop"] = int(video_loop)
    payload["Payload"]["VideoParametersConsistent"] = 1
    payload["Payload"]["VideoParam"] = {
        "MouthMode": mouth_mode,
        "DisableIntervals": [],
        "SilentMouthMode": "KeepOriginal" if keep_original_silent else "ForceClosed",
    }
    payload["Payload"]["VideoParam"].pop("SilentMouthMode", None)  # 单人模式该字段在 MultiSpeakerParam 下
    try:
        import requests
        url = _tc_signed_url(TENCENT_LIPSYNC_PATH)
        if not url:
            return _result(False, error="腾讯云数智人未配置：请填 TENCENT_APPKEY 和 TENCENT_ACCESS_TOKEN（数智人平台→资源管理中心→基本信息）")
        r = requests.post(url, json=payload,
                          headers={"Content-Type": "application/json;charset=utf-8"}, timeout=120)
        if r.status_code != 200:
            return _result(False, error=f"腾讯云 HTTP {r.status_code}: {r.text[:400]}")
        j = r.json()
        hdr = j.get("Header", {})
        if str(hdr.get("Code", -1)) != "0":
            return _result(False, error=f"腾讯云返回错误 {hdr.get('Code')}: {hdr.get('Message') or str(j)[:300]}")
        task_id = (j.get("Payload") or {}).get("TaskId")
        if not task_id:
            return _result(False, error=f"腾讯云未返回 TaskId: {str(j)[:300]}")
        return _result(True, {"task_id": task_id, "note": "任务已提交，用 tencent_lipsync_progress 查询进度"})
    except Exception as e:
        return _result(False, error=str(e))


def tencent_lipsync_progress(task_id):
    """查询腾讯云口型同步进度，完成后下载成片到 capability_outputs。"""
    headers = _tc_headers()
    if headers is None:
        return _result(False, error="腾讯云数智人未配置")
    if not task_id:
        return _result(False, error="task_id 必填")
    try:
        import requests
        url = _tc_signed_url(TENCENT_PROGRESS_PATH)
        if not url:
            return _result(False, error="腾讯云数智人未配置：请填 TENCENT_APPKEY 和 TENCENT_ACCESS_TOKEN")
        r = requests.post(url, json={"Header": {}, "Payload": {"TaskId": task_id}},
                          headers={"Content-Type": "application/json;charset=utf-8"}, timeout=60)
        if r.status_code != 200:
            return _result(False, error=f"腾讯云 HTTP {r.status_code}: {r.text[:300]}")
        j = r.json()
        hdr = j.get("Header", {})
        if str(hdr.get("Code", -1)) != "0":
            return _result(False, error=f"查询失败 {hdr.get('Code')}: {hdr.get('Message')}")
        pl = j.get("Payload") or {}
        status = pl.get("Status") or pl.get("TaskStatus")
        # 常见成功态：4 / SUCCESS / finished
        ok_flag = str(status).lower() in ("4", "success", "succeed", "finished", "completed")
        video_url = pl.get("VideoUrl") or pl.get("ResultVideoUrl")
        data = {"status": status, "raw": pl, "progress": pl.get("Progress")}
        artifacts = []
        if ok_flag and video_url:
            out = _out_dir() / f"tencent_lipsync_{task_id}.mp4"
            vr = requests.get(video_url, timeout=300, stream=True)
            with open(out, "wb") as f:
                for chunk in vr.iter_content(1024 * 256):
                    if chunk:
                        f.write(chunk)
            data["output"] = str(out)
            artifacts = [str(out)]
        data["done"] = ok_flag
        return _result(True, data, artifacts=artifacts)
    except Exception as e:
        return _result(False, error=str(e))


# ==================== 3. 火山 AI MediaKit 口型对齐（Bearer API Key，官方现行接口）====================

def volc_mediakit_lipsync(video_url, audio_url=None, text=None, **kwargs):
    """火山 AI MediaKit·视频口型对齐（官方现行接口，Bearer API Key）。
    提交: POST {endpoint}/api/v1/tools/lip-sync -> task_id
    查询: GET  {endpoint}/api/v1/tasks/{task_id} -> result.video_url（24小时有效）
    API Key 在 AI MediaKit 控制台「API Key 管理页」创建：
    https://console.volcengine.com/imp/ai-mediakit/settings
    """
    key = _env("VOLC_MEDIAKIT_API_KEY")
    if not key:
        return _result(False, error="火山 MediaKit 未配置：请填 VOLC_MEDIAKIT_API_KEY（AI MediaKit 控制台 API Key 管理页创建）")
    if not video_url or not audio_url:
        return _result(False, error="video_url 与 audio_url 必填（公网可访问 URL）")
    body = {"video_url": video_url, "audio_url": audio_url}
    if str(kwargs.get("enable_video_loop", "1")).lower() in ("1", "true", "yes"):
        body["enable_video_loop"] = True  # 音频长于视频时镜像循环对齐，避免截断
    try:
        url = VOLC_MEDIAKIT_ENDPOINT.rstrip("/") + "/api/v1/tools/lip-sync"
        r = requests.post(url, json=body, timeout=120,
                          headers={"Authorization": f"Bearer {key}",
                                   "Content-Type": "application/json"})
        if r.status_code != 200:
            return _result(False, error=f"火山 MediaKit HTTP {r.status_code}: {r.text[:400]}")
        j = r.json()
        if not j.get("success"):
            err = (j.get("error") or {})
            return _result(False, error=f"火山 MediaKit 提交失败 {err.get('code')}: {err.get('message') or str(j)[:300]}")
        task_id = j.get("task_id")
        if not task_id:
            return _result(False, error=f"火山未返回 task_id: {str(j)[:300]}")
        return _result(True, {"task_id": task_id, "note": "任务已提交，用 volc_mediakit_progress 查询进度"})
    except Exception as e:
        return _result(False, error=str(e))


def volc_mediakit_progress(task_id):
    """查询火山 MediaKit 口型对齐进度，完成后下载成片到 capability_outputs。"""
    key = _env("VOLC_MEDIAKIT_API_KEY")
    if not key:
        return _result(False, error="火山 MediaKit 未配置")
    if not task_id:
        return _result(False, error="task_id 必填")
    try:
        url = VOLC_MEDIAKIT_ENDPOINT.rstrip("/") + f"/api/v1/tasks/{task_id}"
        r = requests.get(url, timeout=60, headers={"Authorization": f"Bearer {key}"})
        if r.status_code != 200:
            return _result(False, error=f"火山 MediaKit HTTP {r.status_code}: {r.text[:300]}")
        j = r.json()
        if not j.get("success"):
            err = (j.get("error") or {})
            return _result(False, error=f"查询失败 {err.get('code')}: {err.get('message') or str(j)[:300]}")
        status = j.get("status")
        result = j.get("result") or {}
        video_url = result.get("video_url")
        data = {"status": status, "progress": j.get("progress"), "raw": {k: j.get(k) for k in ("status", "progress")}}
        artifacts = []
        if str(status).lower() == "completed" and video_url:
            out = _out_dir() / f"volc_mediakit_{task_id}.mp4"
            vr = requests.get(video_url, timeout=300, stream=True)
            with open(out, "wb") as f:
                for chunk in vr.iter_content(1024 * 256):
                    if chunk:
                        f.write(chunk)
            data["output"] = str(out)
            artifacts = [str(out)]
        data["done"] = str(status).lower() == "completed"
        return _result(True, data, artifacts=artifacts)
    except Exception as e:
        return _result(False, error=str(e))


# ==================== 4. 豆包 Seed Flash（火山方舟 Ark，调度 Agent）====================
# 用途：文案生成 + 翻译 + 多模态理解。OpenAI 兼容端点，真实 HTTP 调用。
# 申请：https://console.volcengine.com/ark （开通模型后拿到 API Key）
ARK_BASE_URL = os.environ.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
ARK_SEED_MODEL = os.environ.get("ARK_SEED_MODEL", "doubao-seed-2-0-lite-260428")
# 说明：模型 ID 以方舟控制台「开通管理」页面显示的为准；不一致时改 .env 里 ARK_SEED_MODEL 即可。


def ark_seed_flash(prompt, system=None, temperature=0.8, max_tokens=4000, api_key=None,
                   images=None, timeout=180):
    """豆包 Seed Flash 真实调用（方舟 Ark /chat/completions，OpenAI 兼容格式）。
    images: 本地图片路径列表，非空时走多模态（视觉理解，doubao-seed-2.0 系列支持看图）。"""
    key = _env("ARK_API_KEY", api_key)
    if not key:
        return _result(False, error="豆包视觉服务未配置，请联系管理员开通")
    try:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        imgs = [Path(p) for p in (images or []) if p and Path(p).exists()]
        if imgs:
            # 多模态：文本 + 图片 base64（OpenAI 兼容 vision 格式）
            content = [{"type": "text", "text": prompt}]
            for p in imgs[:4]:  # 最多 4 帧，控制消耗
                b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                content.append({"type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": "user", "content": prompt})
        r = requests.post(
            f"{ARK_BASE_URL.rstrip('/')}/chat/completions",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            json={"model": ARK_SEED_MODEL, "messages": messages,
                  "temperature": temperature, "max_tokens": max_tokens},
            timeout=timeout,
        )
        if r.status_code != 200:
            return _result(False, error=f"方舟Ark HTTP {r.status_code}: {r.text[:400]}")
        j = r.json()
        text = ((j.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        if not text.strip():
            return _result(False, error="方舟Ark 返回空内容")
        return _result(True, {"text": text, "model": j.get("model", ARK_SEED_MODEL),
                              "usage": j.get("usage", {})})
    except Exception as e:
        return _result(False, error=f"方舟Ark 调用失败: {e}")


# ==================== 5. 讯飞语音（XFYUN，多语种配音）====================
# 用途：豆包语音不可用时的备用配音通道。WebSocket v2 协议，真实调用。
# 申请：https://www.xfyun.cn/services/tts （控制台创建应用拿 APPID/APIKey/APISecret）
XFYUN_TTS_WS = os.environ.get("XFYUN_TTS_WS", "wss://tts-api.xfyun.cn/v2/tts")


def _xfyun_auth_url(api_key, api_secret):
    """按讯飞开放平台规范生成带鉴权参数的 WebSocket URL。"""
    from datetime import datetime, timezone
    from urllib.parse import urlencode
    date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    host = "tts-api.xfyun.cn"
    origin = f"host: {host}\ndate: {date}\nGET /v2/tts HTTP/1.1"
    sig = hmac.new(api_secret.encode(), origin.encode(), hashlib.sha256).digest()
    signature = base64.b64encode(sig).decode()
    auth_origin = (f'api_key="{api_key}", algorithm="hmac-sha256", '
                   f'headers="host date request-line", signature="{signature}"')
    authorization = base64.b64encode(auth_origin.encode()).decode()
    return f"{XFYUN_TTS_WS}?{urlencode({'authorization': authorization, 'date': date, 'host': host})}"


def xfyun_tts(text, voice="xiaoyan", speed=50, volume=50, pitch=50,
              app_id=None, api_key=None, api_secret=None):
    """讯飞在线语音合成（WebSocket v2）。返回 MP3 文件 artifacts。"""
    try:
        import websocket  # websocket-client
    except ImportError:
        return _result(False, error="服务器缺少 websocket-client 库：pip install websocket-client")
    app = _env("XFYUN_APP_ID", app_id)
    key = _env("XFYUN_API_KEY", api_key)
    sec = _env("XFYUN_API_SECRET", api_secret)
    if not (app and key and sec):
        return _result(False, error="讯飞语音未配置，请联系管理员开通")
    if not (text or "").strip():
        return _result(False, error="配音文本不能为空")
    audio = bytearray()
    err = None
    try:
        ws = websocket.create_connection(_xfyun_auth_url(key, sec), timeout=60)
        payload = {
            "common": {"app_id": app},
            "business": {"aue": "lame", "sfl": 1, "vcn": voice, "tte": "UTF8",
                         "speed": speed, "volume": volume, "pitch": pitch},
            "data": {"status": 2, "text": base64.b64encode(text.encode("utf-8")).decode()},
        }
        ws.send(json.dumps(payload))
        while True:
            frame = json.loads(ws.recv())
            code = frame.get("code", 0)
            if code != 0:
                err = f"讯飞错误 {code}: {frame.get('message', '')}"
                break
            d = frame.get("data") or {}
            chunk = d.get("audio")
            if chunk:
                audio.extend(base64.b64decode(chunk))
            if d.get("status") == 2:
                break
        ws.close()
    except Exception as e:
        err = f"讯飞连接失败: {e}"
    if err:
        return _result(False, error=err)
    if not audio:
        return _result(False, error="讯飞未返回音频数据")
    _out_dir().mkdir(parents=True, exist_ok=True)
    out = _out_dir() / f"xfyun_tts_{int(time.time())}.mp3"
    out.write_bytes(bytes(audio))
    return _result(True, {"file": str(out), "bytes": len(audio),
                          "note": "讯飞合成 MP3 已保存"}, artifacts=[str(out)])




# ==================== 6. DeepSeek（深度求索，兜底批量文案）====================
# 用途：Seed Flash 不可用时的兜底文案通道。OpenAI 兼容 HTTP 直连，国内服务器直连，
# 不依赖 claude 命令行（避开 Anthropic 大陆区域 403 拦截问题）。
DEEPSEEK_API_URL = os.environ.get("DEEPSEEK_API_URL", "https://api.deepseek.com/v1/chat/completions")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")


def deepseek_chat(prompt, system=None, temperature=0.8, max_tokens=4000, api_key=None):
    """DeepSeek 官方 OpenAI 兼容接口，真实 HTTP 调用。Key 复用 .env 的 ANTHROPIC_AUTH_TOKEN。"""
    key = _env("DEEPSEEK_API_KEY", api_key) or _env("ANTHROPIC_AUTH_TOKEN", api_key)
    if not key:
        return _result(False, error="文案服务未配置，请联系管理员开通")
    try:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        r = requests.post(
            DEEPSEEK_API_URL,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            json={"model": DEEPSEEK_MODEL, "messages": messages,
                  "temperature": temperature, "max_tokens": max_tokens},
            timeout=180,
        )
        if r.status_code != 200:
            return _result(False, error=f"DeepSeek HTTP {r.status_code}: {r.text[:400]}")
        j = r.json()
        text = ((j.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        if not text.strip():
            return _result(False, error="DeepSeek 返回空内容")
        return _result(True, {"text": text, "model": j.get("model", DEEPSEEK_MODEL),
                              "usage": j.get("usage", {})})
    except Exception as e:
        return _result(False, error=f"DeepSeek 调用失败: {e}")


CAPABILITIES_CN = {
    "doubao_voices": {"name": "豆包音色列表(男/女/播音)", "cat": "AI配音员", "fn": doubao_voices,
        "fields": []},
    "doubao_tts": {"name": "豆包语音合成", "cat": "AI配音员", "fn": doubao_tts,
        "fields": ["text", "voice_type", "speed", "volume", "pitch", "emotion"]},
    "doubao_clone_voice": {"name": "豆包声音克隆(上传样本)", "cat": "AI配音员", "fn": doubao_clone_voice,
        "fields": ["name", "audio_paths"]},
    "tencent_lipsync": {"name": "腾讯云口型同步(真人视频免训练)", "cat": "口型同步", "fn": tencent_lipsync,
        "fields": ["ref_video_url", "driver", "audio_url", "ssml_text", "timbre_key", "speed"]},
    "tencent_lipsync_progress": {"name": "腾讯云口型同步-查进度/下载", "cat": "口型同步", "fn": tencent_lipsync_progress,
        "fields": ["task_id"]},
    "volc_mediakit_lipsync": {"name": "火山MediaKit口型对齐(备用)", "cat": "口型同步", "fn": volc_mediakit_lipsync,
        "fields": ["video_url", "audio_url"]},
    "volc_mediakit_progress": {"name": "火山MediaKit口型对齐-查进度/下载", "cat": "口型同步", "fn": volc_mediakit_progress,
        "fields": ["task_id"]},
    "ark_seed_flash": {"name": "豆包SeedFlash(文案/翻译/多模态)", "cat": "调度Agent", "fn": ark_seed_flash,
        "fields": ["prompt", "system"]},
    "xfyun_tts": {"name": "讯飞语音合成(备用配音)", "cat": "AI配音员", "fn": xfyun_tts,
        "fields": ["text", "voice", "speed", "volume", "pitch"]},
    "deepseek_chat": {"name": "DeepSeek直连(兜底文案)", "cat": "文案", "fn": deepseek_chat,
        "fields": ["prompt", "system"]},
}
