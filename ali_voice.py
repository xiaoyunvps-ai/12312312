# -*- coding: utf-8 -*-
"""
================================================================================
ali_voice.py —— 阿里云百炼 CosyVoice 声音复刻 / 智能配音 接入层
================================================================================
独立模块：不改动现有豆包 / 讯飞 / 万相任何业务代码，只在配音入口按 ali: 前缀分流。

安全约束（针对此前被乱扣费的经历，全部为硬规则）：
  1. 凭证只从服务器环境变量读，绝不接受前端传 Key、绝不写死、绝不打印明文。
  2. 未配置 DASHSCOPE_API_KEY / ALI_WORKSPACE_ID 时，所有函数直接返回明确错误，
     **绝不联网、绝不发请求、绝不产生任何费用**。
  3. 创建音色官方免费，但音色占用配额（1000/账号）；本模块不主动重复创建，
     同一份录音由 voice_center_api 做幂等，避免一次点击生成多个音色。
  4. 合成失败如实报错，绝不偷偷退回系统配音员（用户「选哪个声音就用哪个」的硬要求）。
  5. 不调用删除接口以外的任何清理动作；录音公开副本用完即删。

音色标识：所有阿里复刻音色在站内统一带前缀 "ali:"（如 ali:uservoice-xxxx），
         与豆包克隆音 @clone@ / S_ / custom_ 完全区分，避免串音。

官方文档核实过的 5 个坑（见 voice_api_test/实施方案_v0.md）：
  - create_voice 是异步的，必须轮询 query_voice 到 status=OK 才能合成
  - 本地录音阿里云够不到，必须公网 URL（本站走 /capfile 投递）
  - 合成是另一个接口 SpeechSynthesizer，返回 output.audio.url 需二次下载
  - input.audio vs input.url 两份官方文档打架 → 双字段自动重试并记录
  - 音色绑定 target_model，不能跨模型使用
================================================================================
"""
from __future__ import annotations

import base64
import os
import time
from pathlib import Path

ALI_PREFIX = "ali:"
DEFAULT_MODEL = "cosyvoice-v3.5-flash"
DEFAULT_REGION = "cn-beijing"

# 官方：支持中/英/德/法/俄/日/韩/葡/泰/印尼/越南 + 中文方言；**不含西班牙语**
SUPPORTED_LANGS = ("zh", "en", "de", "fr", "ru", "ja", "ko", "pt", "th", "id", "vi")
LANG_NAMES = {
    "zh": "中文", "en": "英语", "de": "德语", "fr": "法语", "ru": "俄语",
    "ja": "日语", "ko": "韩语", "pt": "葡语", "th": "泰语", "id": "印尼语", "vi": "越南语",
}

# 官方计费（华北2 北京，cosyvoice-v3.5-flash）：0.116 美元/万字符 ≈ 0.84 元/万字符
USD_PER_10K_CHARS = 0.116
CNY_PER_USD = 7.2


def _env(name: str) -> str:
    return (os.environ.get(name, "") or "").strip()


def is_ali_voice(vt) -> bool:
    """是否为阿里云复刻音色。"""
    return str(vt or "").startswith(ALI_PREFIX)


def ali_real_id(vt) -> str:
    """剥掉站内前缀，还原阿里云真实 voice_id。"""
    s = str(vt or "")
    return s[len(ALI_PREFIX):] if s.startswith(ALI_PREFIX) else s


def config() -> dict:
    """配置状态：只返回布尔与模型名，绝不返回 Key 明文。"""
    key = _env("DASHSCOPE_API_KEY")
    ws = _env("ALI_WORKSPACE_ID")
    region = _env("ALI_REGION") or DEFAULT_REGION
    model = _env("ALI_TARGET_MODEL") or DEFAULT_MODEL
    return {
        "configured": bool(key and ws),
        "api_key_set": bool(key),
        "workspace_set": bool(ws),
        "workspace_id_masked": (ws[:4] + "***") if ws else "",
        "region": region,
        "model": model,
        "languages": list(SUPPORTED_LANGS),
        "create_free": True,
        "usd_per_10k_chars": USD_PER_10K_CHARS,
        "note": "创建音色免费；合成按目标模型计费，约 0.84 元/万字符（一条 80 字口播约 1 分钱）",
    }


def configured() -> bool:
    return bool(_env("DASHSCOPE_API_KEY") and _env("ALI_WORKSPACE_ID"))


def _base_url() -> str:
    ws = _env("ALI_WORKSPACE_ID")
    region = _env("ALI_REGION") or DEFAULT_REGION
    return f"https://{ws}.{region}.maas.aliyuncs.com/api/v1"


def enroll_url() -> str:
    return _base_url() + "/services/audio/tts/customization"


def synth_url() -> str:
    return _base_url() + "/services/audio/tts/SpeechSynthesizer"


def public_base() -> str:
    """录音投递用的本站公网地址（/capfile 为免登录公开路由）。"""
    return (_env("P2V_PUBLIC_BASE") or _env("ALI_VOICE_PUBLIC_BASE")
            or "https://ai.98jf.cn").rstrip("/")


def _not_configured():
    return {"ok": False, "error":
            "阿里云百炼声音复刻未配置：请在服务器 .env 填写 DASHSCOPE_API_KEY（北京地域）"
            "与 ALI_WORKSPACE_ID（百炼业务空间 ID），然后执行 pm2 restart studio。"
            "当前未发起任何请求、未产生任何费用。",
            "code": "ALI_NOT_CONFIGURED"}


def _post(url: str, payload: dict, timeout: int = 60):
    """统一 POST。返回 (http_code, data, request_id)。"""
    import requests
    headers = {"Authorization": "Bearer " + _env("DASHSCOPE_API_KEY"),
               "Content-Type": "application/json"}
    r = requests.post(url, headers=headers, json=payload, timeout=timeout)
    try:
        data = r.json()
    except Exception:
        data = {"_raw": (r.text or "")[:400]}
    return r.status_code, data, (r.headers.get("x-request-id") or "")


def _voice_enrollment(action: str, extra: dict, timeout: int = 60):
    """voice-enrollment 通用调用。"""
    if not configured():
        return _not_configured()
    model = _env("ALI_TARGET_MODEL") or DEFAULT_MODEL
    payload = {"model": "voice-enrollment",
               "input": {"action": action, "target_model": model, **extra}}
    try:
        return _post(enroll_url(), payload, timeout)
    except Exception as e:
        return 0, {"_raw": repr(e)}, ""


def create_voice(audio_value: str, prefix: str = "uservoice",
                 model: str = "", timeout: int = 60) -> dict:
    """创建音色。audio_value = 公网 URL 或 Base64 Data URI。

    返回 {"ok":True,"voice_id":...,"field_used":"audio"|"url","request_id":...}
    或   {"ok":False,"error":...}
    两份官方文档字段名不一致，自动双字段重试，并把生效字段回报给调用方。
    """
    if not configured():
        return _not_configured()
    model = model or (_env("ALI_TARGET_MODEL") or DEFAULT_MODEL)
    last = ""
    for field in ("audio", "url"):
        payload = {"model": "voice-enrollment",
                   "input": {"action": "create_voice", "target_model": model,
                             "prefix": prefix, field: audio_value}}
        try:
            code, data, rid = _post(enroll_url(), payload, timeout)
            vid = ((data.get("output") or {}).get("voice_id") or "")
            if code == 200 and vid:
                return {"ok": True, "voice_id": vid, "field_used": field,
                        "request_id": rid, "usage": data.get("usage"),
                        "model": model}
            last = (data.get("message") or data.get("code") or
                    (data.get("_raw") or "") or f"HTTP {code}")[:300]
        except Exception as e:
            last = repr(e)[:300]
    return {"ok": False, "error": f"创建音色失败：{last}",
            "hint": "排查：Key 是否北京地域、Workspace ID 是否正确、百炼是否开通、录音 URL 是否公网可达"}


def query_voice(voice_id: str, model: str = "", timeout: int = 30) -> dict:
    """查询音色状态。output.status：DEPLOYING → OK。"""
    if not configured():
        return _not_configured()
    vid = ali_real_id(voice_id)
    model = model or (_env("ALI_TARGET_MODEL") or DEFAULT_MODEL)
    payload = {"model": "voice-enrollment",
               "input": {"action": "query_voice", "target_model": model, "voice_id": vid}}
    try:
        code, data, rid = _post(enroll_url(), payload, timeout)
        st = ((data.get("output") or {}).get("status") or "")
        return {"ok": code == 200, "status": st, "request_id": rid,
                "raw_status": st or (data.get("message") or data.get("code") or ""),
                "error": "" if code == 200 else
                         (data.get("message") or data.get("code") or f"HTTP {code}")}
    except Exception as e:
        return {"ok": False, "status": "", "error": repr(e)}


def wait_ready(voice_id: str, model: str = "", tries: int = 30,
               interval: float = 2.0) -> dict:
    """轮询到 OK 才返回；异步部署未完成时不要拿去合成（会失败）。"""
    last = ""
    for i in range(tries):
        r = query_voice(voice_id, model)
        st = r.get("status") or ""
        if st == "OK":
            return {"ok": True, "status": "OK", "polls": i + 1}
        if not r.get("ok"):
            return {"ok": False, "status": st, "polls": i + 1,
                    "error": r.get("error") or "查询音色状态失败"}
        if st and st != "DEPLOYING":
            return {"ok": False, "status": st, "polls": i + 1,
                    "error": f"音色状态异常：{st}"}
        last = st or "DEPLOYING"
        time.sleep(interval)
    return {"ok": False, "status": last, "polls": tries,
            "error": f"音色部署超时（{tries} 次轮询仍为 {last}），稍后可在声音中心点「刷新状态」"}


def delete_voice(voice_id: str, model: str = "", timeout: int = 30) -> dict:
    """删除阿里云侧音色（本地记录删除由 voice_center_api 负责）。"""
    if not configured():
        return _not_configured()
    vid = ali_real_id(voice_id)
    model = model or (_env("ALI_TARGET_MODEL") or DEFAULT_MODEL)
    payload = {"model": "voice-enrollment",
               "input": {"action": "delete_voice", "target_model": model, "voice_id": vid}}
    try:
        code, data, rid = _post(enroll_url(), payload, timeout)
        ok = code == 200 and not (data.get("message") or data.get("code"))
        return {"ok": ok, "request_id": rid,
                "error": "" if ok else (data.get("message") or data.get("code") or f"HTTP {code}")}
    except Exception as e:
        return {"ok": False, "error": repr(e)}


def synthesize(text: str, voice_id: str, language: str = "zh", speed: float = 1.0,
               out_path: str = "", model: str = "", fmt: str = "mp3",
               timeout: int = 90) -> dict:
    """用复刻音色合成语音，并把音频下载到本地。

    返回统一结构（与 cn_services._result 兼容）：
      {"ok":True, "data":{"output": "<本地音频路径>", ...}, "error":None, ...}
    失败如实返回，绝不换系统配音员。
    """
    if not configured():
        return _not_configured()
    t = (text or "").strip()
    if not t:
        return {"ok": False, "error": "配音文案不能为空"}
    vid = ali_real_id(voice_id)
    model = model or (_env("ALI_TARGET_MODEL") or DEFAULT_MODEL)
    # 站内语种参数可能是 es-mx / pt-br / zh-cn 这类带地区的写法，统一收敛成两字母码
    language = (language or "zh").strip().lower().split("-")[0]
    if language not in SUPPORTED_LANGS:
        return {"ok": False, "error":
                f"该模型暂不支持{LANG_NAMES.get(language, language)}配音"
                f"（支持：中/英/德/法/俄/日/韩/葡/泰/印尼/越南）；西语请走备用模型链路"}

    out = Path(out_path) if out_path else None
    if out is None:
        return {"ok": False, "error": "缺少输出路径 out_path"}
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"ok": False, "error": f"输出目录不可写：{e}"}

    # 官方 SpeechSynthesizer：input 里 voice / voice_id 两套写法都有文档出现，逐一重试
    last = ""
    for vfield in ("voice", "voice_id"):
        payload = {"model": model,
                   "input": {"text": t, vfield: vid, "format": fmt,
                             "sample_rate": 24000, "language": language or "zh",
                             "speed": float(speed or 1.0)}}
        try:
            code, data, rid = _post(synth_url(), payload, timeout)
            audio = ((data.get("output") or {}).get("audio") or {})
            aurl = audio.get("url") or ""
            b64 = audio.get("data") or ""
            if code == 200 and (aurl or b64):
                import requests
                if aurl:
                    rr = requests.get(aurl, timeout=timeout)
                    if rr.status_code != 200 or len(rr.content) < 500:
                        last = f"下载音频失败 HTTP {rr.status_code}"
                        continue
                    raw = rr.content
                else:
                    raw = base64.b64decode(b64)
                out.write_bytes(raw)
                if out.stat().st_size < 500:
                    last = "音频文件过小"
                    continue
                return {"ok": True,
                        "data": {"output": str(out), "voice_id": vid, "model": model,
                                 "voice_name": "我的专属声音", "provider": "aliyun",
                                 "chars": len(t), "field_used": vfield,
                                 "usage": data.get("usage"), "request_id": rid},
                        "error": None,
                        "cost_cny": estimate_cost(t)}
            last = (data.get("message") or data.get("code") or
                    (data.get("_raw") or "") or f"HTTP {code}")[:300]
        except Exception as e:
            last = repr(e)[:300]
    return {"ok": False, "error": f"阿里云语音合成失败：{last}",
            "hint": "确认音色状态已为 OK、model 与创建时绑定的 target_model 一致"}


def estimate_cost(text: str) -> float:
    """粗略成本（元）：汉字按官方旧口径 2 字符/字估算，仅用于后台成本统计展示。"""
    n = sum(2 if ord(c) > 127 else 1 for c in (text or ""))
    return round(USD_PER_10K_CHARS * CNY_PER_USD * n / 10000, 6)


# ── 平台定价：阿里云实际成本 → 60% 毛利 → 用户积分（2026-12-08 用户定） ──────
def margin() -> float:
    """平台毛利率，默认 0.60（售价里 60% 是利润、40% 是阿里云成本）。
    售价 = 成本 ÷ (1 − 毛利率) = 成本 × 2.5，与站点 CAP_PROFIT=2.5 一致。
    可用环境变量 ALI_VOICE_MARGIN 调整。"""
    try:
        m = float(_env("ALI_VOICE_MARGIN") or 0.60)
    except Exception:
        m = 0.60
    return min(0.95, max(0.0, m))


def credit_worth() -> float:
    """1 积分值多少元（与 user_store.CREDIT_WORTH 同一环境变量，默认 0.1 元/分）。"""
    try:
        return max(0.001, float(_env("CREDIT_WORTH") or 0.1))
    except Exception:
        return 0.1


def billing(text: str) -> dict:
    """按官方单价算出「平台成本 → 含 60% 毛利的售价 → 应收积分」。
    汉字按官方口径折 2 字符；积分向上取整，最低 1 分（保底不亏）。
    创建音色本身免费（成本 0），只有「念文案 / 出片」才产生成本并计费。"""
    import math
    n = sum(2 if ord(c) > 127 else 1 for c in (text or ""))
    cost = USD_PER_10K_CHARS * CNY_PER_USD * n / 10000
    m = margin()
    price = cost / (1.0 - m) if m < 1 else cost * 2.5
    profit = price - cost
    worth = credit_worth()
    credits = max(1, math.ceil(price / worth)) if n else 0
    return {"chars": n, "cost_cny": round(cost, 6), "margin": m,
            "price_yuan": round(price, 6), "profit_yuan": round(profit, 6),
            "credit_worth": worth, "credits": credits}


def audio_to_public_value(file_path: str) -> str:
    """本地录音 → 阿里云可取的值。优先公网 URL（需调用方先复制到 /capfile 目录）；
    若配置了 ALI_VOICE_BASE64=1 则退回转 Base64 Data URI（实验性，取决于接口是否接受）。"""
    p = Path(file_path)
    if _env("ALI_VOICE_BASE64") in ("1", "true", "yes"):
        mime = {".wav": "audio/wav", ".mp3": "audio/mpeg",
                ".m4a": "audio/mp4"}.get(p.suffix.lower(), "audio/wav")
        return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode("ascii")
    from urllib.parse import quote
    return public_base() + "/capfile/" + quote(p.name)
