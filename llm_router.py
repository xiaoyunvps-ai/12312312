# -*- coding: utf-8 -*-
"""多模型自动切换（路由层）

解决的问题：任意一家大模型报错 / 超时 / 余额不足 / 配额用尽时，
不要整条业务链失败，而是自动切到下一家；连续失败的服务进入冷却期，
冷却结束自动再试，避免每次都白等一遍。

四类链路：
  text   文案/翻译/分镜：方舟 Seed → DeepSeek（可再挂通用 OpenAI 兼容备份）
  vision 看画面：方舟多模态（失败即降级，不编造画面内容）
  tts    配音：豆包 → 讯飞（中文）→ 通用 OpenAI 兼容 TTS（可选）
  video  出画面：方舟 Seedance → 可灵（文生/图生）

约定：
  - 内容安全类错误（违规/敏感）不切换 —— 换一家同样会被拦，只会白花钱。
  - 余额不足 / Key 失效 / 未开通：切下一家，并把这家冷却 10 分钟。
  - 超时 / 5xx / 限流：切下一家，冷却 60 秒。
  - 成功一次即清零失败计数，立刻恢复主链路。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / ".model_health.json"

_LOCK = threading.RLock()
_STATE = {}          # {name: {"ok":bool,"fails":int,"down_until":float,"err":str,"ts":float,"ms":int}}
_EVENTS = []         # 最近切换记录（最多 100 条）

# 冷却时长（秒）
COOL_LONG = 600      # 余额不足 / Key 失效 / 未开通
COOL_SHORT = 60      # 超时 / 5xx / 限流
FAIL_THRESHOLD = 2   # 连续失败几次进入冷却

# 内容安全类：不重试
_NO_RETRY = ("content policy", "content_policy", "content filter", "content_filter",
             "safety", "敏感", "违规", "涉政", "色情", "暴力", "不合规")

# 余额/配额/鉴权类：长时间冷却
_LONG = ("insufficient", "balance", "quota", "arrears", "exceeded your current",
         "余额", "欠费", "not granted", "resource", "未开通", "api key not found",
         "invalid api key", "unauthorized", "forbidden", "402", "401", "403",
         "not configured", "未配置", "no key")


def _load():
    global _STATE
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            _STATE = d
    except Exception:
        _STATE = {}


def _save():
    try:
        STATE_FILE.write_text(json.dumps(_STATE, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _now():
    return time.time()


def available(name: str) -> bool:
    with _LOCK:
        rec = _STATE.get(name) or {}
        return float(rec.get("down_until") or 0) <= _now()


def mark(name: str, ok: bool, err: str = "", ms: int = 0, long_cool: bool = False):
    """记录一次调用结果：成功清零；失败累计，达到阈值进入冷却。"""
    with _LOCK:
        rec = dict(_STATE.get(name) or {})
        rec["ts"] = _now()
        rec["ms"] = int(ms or 0)
        if ok:
            rec.update({"ok": True, "fails": 0, "down_until": 0, "err": ""})
        else:
            fails = int(rec.get("fails") or 0) + 1
            rec["ok"] = False
            rec["fails"] = fails
            rec["err"] = str(err or "")[:300]
            if fails >= FAIL_THRESHOLD or long_cool:
                rec["down_until"] = _now() + (COOL_LONG if long_cool else COOL_SHORT)
        _STATE[name] = rec
        _save()


def _log_switch(frm: str, to: str, err: str):
    with _LOCK:
        _EVENTS.append({"t": int(_now()), "from": frm, "to": to, "err": str(err or "")[:200]})
        del _EVENTS[:-100]


_MISSING = ("未配置", "not configured", "no key", "缺少", "not set", "未填")

# 音色资源未开通（如 BV 音色属 1.0 小模型，账号只开了 2.0）：
# 这是「某个音色」的问题，doubao_tts 内部会兜底换 2.0 音色，不该连累整条链路冷却 10 分钟。
# 精准匹配「未开通该音色」措辞，不影响真正的余额/欠费判断。
_VOICE_GRANT = ("未开通该音色", "音色所属资源", "speaker not granted", "voice not granted")


def _classify(err: str):
    low = str(err or "").lower()
    if any(k in low for k in _NO_RETRY):
        return "fatal", False
    if any(k in low for k in _VOICE_GRANT):
        return "retry", False
    # 只是没填 Key：不长时间冷却（管理员补上 Key 后应立刻可用），按普通失败累计
    if any(k in low for k in _MISSING):
        return "retry", False
    if any(k in low for k in _LONG):
        return "down", True
    return "retry", False


def should_retry(err: str) -> bool:
    """内容安全类不换家重试（换家也会被拦），其余都值得试备用。"""
    kind, _ = _classify(err)
    return kind != "fatal"


def _try(name, fn, long_cool_if=None):
    """执行一家；返回 (ok, data, err)。异常也当失败，不向上炸。"""
    t0 = _now()
    try:
        r = fn()
    except Exception as e:
        r = {"ok": False, "error": str(e)[:300]}
    ok = bool((r or {}).get("ok"))
    err = "" if ok else str((r or {}).get("error") or (r or {}).get("detail") or "调用失败")
    kind, long_cool = _classify(err) if not ok else ("ok", False)
    mark(name, ok, err, int((_now() - t0) * 1000), bool(long_cool))
    return ok, r, err, kind


def _has_key(name: str) -> bool:
    """没配 Key 就别发请求：既省等待，也不会把「未配置」误判成「服务坏了」。"""
    e = os.environ
    if name == "ark":
        return bool(e.get("ARK_API_KEY"))
    if name == "deepseek":
        return bool(e.get("DEEPSEEK_API_KEY") or e.get("ANTHROPIC_AUTH_TOKEN"))
    if name == "backup":
        return bool(e.get("LLM_BACKUP_URL") and e.get("LLM_BACKUP_KEY"))
    if name == "doubao":
        return bool(e.get("DOUBAO_API_KEY") or (e.get("DOUBAO_APP_ID") and e.get("DOUBAO_ACCESS_TOKEN")))
    if name == "xfyun":
        return bool(e.get("XFYUN_APP_ID") and e.get("XFYUN_API_KEY") and e.get("XFYUN_API_SECRET"))
    if name == "tts_backup":
        return bool(e.get("TTS_BACKUP_URL") and e.get("TTS_BACKUP_KEY"))
    if name in ("ark_t2v", "ark_i2v"):
        return bool(e.get("ARK_API_KEY"))
    if name in ("wan_t2v", "wan_i2v"):
        return bool(e.get("DASHSCOPE_API_KEY"))
    if name in ("kling_t2v", "kling_i2v"):
        return bool(e.get("KLING_API_KEY") or (e.get("KLING_ACCESS_KEY") and e.get("KLING_SECRET_KEY")))
    return True


def _chain_text():
    out = ["ark", "deepseek"]
    if (os.environ.get("LLM_BACKUP_URL") or "").strip() and (os.environ.get("LLM_BACKUP_KEY") or "").strip():
        out.append("backup")
    return out


def _chain_tts(lang: str):
    lang = (lang or "zh").strip()
    out = ["doubao"]
    if lang in ("zh", "yue", ""):
        out.append("xfyun")
    if (os.environ.get("TTS_BACKUP_URL") or "").strip() and (os.environ.get("TTS_BACKUP_KEY") or "").strip():
        out.append("tts_backup")
    return out


def _openai_compat(url, key, model, prompt, system=None, temperature=0.8, max_tokens=4000, timeout=180):
    """任意 OpenAI 兼容文本接口（通义/月之暗面/硅基流动/自建都能挂）。"""
    import requests
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    r = requests.post(url, headers={"Authorization": "Bearer " + key,
                                    "Content-Type": "application/json"},
                      json={"model": model, "messages": msgs,
                            "temperature": temperature, "max_tokens": max_tokens},
                      timeout=timeout)
    if r.status_code != 200:
        return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:300]}"}
    j = r.json()
    t = ((j.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    if not (t or "").strip():
        return {"ok": False, "error": "返回空内容"}
    return {"ok": True, "data": {"text": t.strip(), "model": j.get("model") or model}}


def text(prompt, system=None, images=None, temperature=0.8, max_tokens=4000, timeout=180):
    """文案/翻译/分镜：主链失败自动切备用。返回 {ok,text,provider,tried,error}。"""
    import cn_services as CNS
    # 每日调用护栏（2026-12-08）：文案/翻译/看图都会走到这里，到上限就停。
    # 命中上层缓存（如译文缓存）时根本不会进本函数，所以不会误计。
    try:
        import cost_guard as _CG
        _okg, _ug, _lg = _CG.check("llm_calls", 1)
        if not _okg:
            return {"ok": False, "text": "", "provider": "", "tried": [],
                    "error": _CG.deny_message("llm_calls", _ug, _lg)}
        _CG.add("llm_calls", 1)
    except Exception:
        pass
    tried = []
    if images:
        # 只有方舟这条路能看图；失败如实返回，不让别的模型瞎猜画面
        ok, r, err, kind = _try("ark_vision", lambda: CNS.ark_seed_flash(
            prompt, system=system, temperature=temperature, max_tokens=max_tokens,
            images=images, timeout=timeout))
        tried.append({"provider": "ark_vision", "ok": ok, "error": err[:160]})
        if ok:
            return {"ok": True, "text": (r["data"].get("text") or "").strip(),
                    "provider": "ark_vision", "tried": tried}
        return {"ok": False, "text": "", "provider": "", "tried": tried, "error": err}

    for name in _chain_text():
        if not _has_key(name):
            tried.append({"provider": name, "ok": False, "error": "未配置 Key，已跳过"})
            continue
        if not available(name):
            tried.append({"provider": name, "ok": False, "error": "冷却中，已跳过"})
            continue
        if name == "ark":
            ok, r, err, kind = _try("ark", lambda: CNS.ark_seed_flash(
                prompt, system=system, temperature=temperature,
                max_tokens=max_tokens, timeout=timeout))
            txt = (r or {}).get("data", {}).get("text", "") if ok else ""
        elif name == "deepseek":
            ok, r, err, kind = _try("deepseek", lambda: CNS.deepseek_chat(
                prompt, system=system, temperature=temperature,
                max_tokens=max_tokens))
            txt = (r or {}).get("data", {}).get("text", "") if ok else ""
        else:
            ok, r, err, kind = _try("backup", lambda: _openai_compat(
                os.environ.get("LLM_BACKUP_URL", ""), os.environ.get("LLM_BACKUP_KEY", ""),
                os.environ.get("LLM_BACKUP_MODEL", "gpt-4o-mini"), prompt, system,
                temperature, max_tokens, timeout))
            txt = (r or {}).get("data", {}).get("text", "") if ok else ""
        tried.append({"provider": name, "ok": ok, "error": err[:160]})
        if ok and (txt or "").strip():
            return {"ok": True, "text": txt.strip(), "provider": name, "tried": tried}
        if not ok and kind == "fatal":
            return {"ok": False, "text": "", "provider": "", "tried": tried, "error": err}
        nxt = _chain_text()
        i = nxt.index(name) if name in nxt else -1
        if i >= 0 and i + 1 < len(nxt):
            _log_switch(name, nxt[i + 1], err)
    return {"ok": False, "text": "", "provider": "", "tried": tried,
            "error": "所有文案链路均不可用，已按规则兜底"}


def tts(text, voice_type="", lang="zh", speed=1.0, out_path=None, lang_param=None):
    """配音路由：普通音色豆包失败/欠费 → 讯飞 → 备用；返回统一 data.output 字段。

    【克隆音硬规则】选了用户的克隆音（custom_/S_/_icl）时，只走豆包一条链路——
    讯飞/备用 TTS 念不了克隆音色，一旦切过去就变成系统配音员的声音，
    用户要的"用我自己的声音念外语"就彻底失效。所以克隆音失败必须如实报错，
    绝不跨链路切换（网站的核心价值就是克隆音，宁可失败也不能偷偷换系统音）。"""
    import cn_services as CNS
    lang = (lang or "zh").strip() or "zh"
    tried = []
    _vt = str(voice_type or "")

    # 【阿里云复刻音色 · 最高优先级分流】2026-12-08
    # ali: 前缀 = 用户在「AI 声音中心」自己创建的专属音色。
    # 必须排在所有豆包判定之前：豆包账户欠费 / 未配 Key 时 _has_key("doubao") 为假，
    # 克隆音分支会直接报错，导致选了自己的声音却出不了片。
    # 这条链路只调阿里云，失败如实报错，绝不跨链路换系统配音员。
    if _vt.startswith("ali:"):
        import ali_voice as AV
        if not AV.configured():
            return {"ok": False, "clone_failed": True,
                    "error": "阿里云百炼声音复刻未配置：请在服务器 .env 填 DASHSCOPE_API_KEY 与 "
                             "ALI_WORKSPACE_ID 后执行 pm2 restart studio。当前未发起任何请求、零费用。",
                    "tried": [{"provider": "aliyun", "ok": False, "error": "未配置凭证"}]}
        out = out_path
        if not out:
            try:
                import user_ctx as U
                outd = U.out_dir()
            except Exception:
                from pathlib import Path
                outd = Path(__file__).resolve().parent / "capability_outputs"
            import time as _t
            out = str(outd / f"myvoice_{int(_t.time())}.mp3")
        r = AV.synthesize(text, _vt, language=lang, speed=speed,
                          out_path=str(out), fmt="mp3")
        if r.get("ok"):
            d = dict(r.get("data") or {})
            d["provider"] = "aliyun"
            return {"ok": True, "data": d, "provider": "aliyun",
                    "tried": [{"provider": "aliyun", "ok": True, "error": ""}],
                    "artifacts": [d.get("output")] if d.get("output") else []}
        return {"ok": False, "clone_failed": True,
                "error": r.get("error") or "阿里云复刻音色合成失败（已保留你选的音色，没有改用系统配音员）",
                "tried": [{"provider": "aliyun", "ok": False,
                           "error": (r.get("error") or "")[:160]}]}

    _is_clone = CNS.is_clone_voice(_vt)   # 统一判定（@clone@/custom_/S_/_icl），杜绝漏判
    if _is_clone:
        if not _has_key("doubao"):
            return {"ok": False, "error": "豆包语音未配置，无法使用你的克隆声音",
                    "tried": [{"provider": "doubao", "ok": False, "error": "未配置 Key"}]}
        _lp = lang_param if lang_param is not None else (None if lang == "zh" else lang)
        ok, r, err, kind = _try("doubao_tts", lambda: CNS.doubao_tts(
            text, voice_type=_vt, speed=speed, language=_lp, output_path=out_path))
        tried.append({"provider": "doubao", "ok": ok, "error": err[:160]})
        if ok:
            d = dict((r or {}).get("data") or {})
            if not d.get("output") and d.get("file"):
                d["output"] = d["file"]
            if d.get("output"):
                d["provider"] = "doubao"
                return {"ok": True, "data": d, "provider": "doubao", "tried": tried,
                        "artifacts": (r or {}).get("artifacts") or [d["output"]]}
        # 克隆音失败：如实报错，绝不换系统配音员
        return {"ok": False, "error": err or "你的克隆声音合成失败（已保留你选的音色，没有改用系统配音员）",
                "tried": tried, "clone_failed": True}
    _rec = {"doubao": "doubao_tts", "xfyun": "xfyun_tts", "tts_backup": "tts_backup"}
    for name in _chain_tts(lang):
        if not _has_key(name):
            tried.append({"provider": name, "ok": False, "error": "未配置 Key，已跳过"})
            continue
        if not available(_rec.get(name, name)):
            tried.append({"provider": name, "ok": False, "error": "冷却中，已跳过"})
            continue
        if name == "doubao":
            _lp = lang_param if lang_param is not None else (None if lang == "zh" else lang)
            ok, r, err, kind = _try("doubao_tts", lambda: CNS.doubao_tts(
                text, voice_type=voice_type or "zh_female_vv_uranus_bigtts",
                speed=speed, language=_lp, output_path=out_path))
        elif name == "xfyun":
            ok, r, err, kind = _try("xfyun_tts", lambda: CNS.xfyun_tts(text, speed=50))
        else:
            ok, r, err, kind = _try("tts_backup", lambda: _tts_backup(text, lang, out_path))
        tried.append({"provider": name, "ok": ok, "error": err[:160]})
        if ok:
            d = dict((r or {}).get("data") or {})
            if not d.get("output") and d.get("file"):
                d["output"] = d["file"]
            if d.get("output"):
                d["provider"] = name
                return {"ok": True, "data": d, "provider": name, "tried": tried,
                        "artifacts": (r or {}).get("artifacts") or [d["output"]]}
        if not ok and kind == "fatal":
            return {"ok": False, "error": err, "tried": tried}
        nxt = _chain_tts(lang)
        i = nxt.index(name) if name in nxt else -1
        if i >= 0 and i + 1 < len(nxt):
            _log_switch(name, nxt[i + 1], err)
    # 把每条链路失败的原因拼进错误里：欠费 / 未配 Key / 冷却，用户一眼能看出该怎么处理，
    # 不用再来回猜「为什么全挂了」。
    _detail = "；".join("%s: %s" % (t.get("provider"), (t.get("error") or "")[:90])
                        for t in tried if t.get("error"))
    _msg = "所有配音链路均不可用"
    if _detail:
        _msg += "（" + _detail[:260] + "）"
    return {"ok": False, "error": _msg, "tried": tried}


def _tts_backup(text, lang, out_path):
    """通用 OpenAI 兼容 TTS（/audio/speech），给自建或别家留的口子。"""
    import requests
    url = os.environ.get("TTS_BACKUP_URL", "")
    key = os.environ.get("TTS_BACKUP_KEY", "")
    if not (url and key):
        return {"ok": False, "error": "未配置备用配音"}
    r = requests.post(url, headers={"Authorization": "Bearer " + key,
                                    "Content-Type": "application/json"},
                      json={"model": os.environ.get("TTS_BACKUP_MODEL", "tts-1"),
                            "input": text[:1200],
                            "voice": os.environ.get("TTS_BACKUP_VOICE", "alloy")},
                      timeout=180)
    if r.status_code != 200:
        return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:200]}"}
    from pathlib import Path as _P
    out = _P(out_path) if out_path else (ROOT / "capability_outputs" / f"tts_backup_{int(time.time())}.mp3")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(r.content)
    return {"ok": True, "data": {"output": str(out)}, "artifacts": [str(out)]}


def video_t2v(prompt, duration=5, resolution="720p", ratio="9:16", output_path=None):
    """文生视频：方舟 Seedance → 可灵（自动切）。"""
    import direct_api as DAPI
    tried = []
    for name in ("ark_t2v", "kling_t2v"):
        if not _has_key(name):
            tried.append({"provider": name, "ok": False, "error": "未配置 Key，已跳过"})
            continue
        if not available(name):
            tried.append({"provider": name, "ok": False, "error": "冷却中，已跳过"})
            continue
        if name == "ark_t2v":
            ok, r, err, kind = _try("ark_t2v", lambda: DAPI.call("ark_seedance_t2v", {
                "prompt": prompt, "duration": duration, "resolution": resolution,
                "ratio": ratio, "output_path": output_path}))
        else:
            ok, r, err, kind = _try("kling_t2v", lambda: DAPI.call("kling_text2video", {
                "prompt": prompt, "duration": duration, "aspect_ratio": ratio,
                "output_path": output_path}))
        tried.append({"provider": name, "ok": ok, "error": err[:160]})
        if ok:
            return {**r, "provider": name, "tried": tried}
        if not ok and kind == "fatal":
            return {"ok": False, "error": err, "tried": tried}
        nxt = "kling_t2v" if name == "ark_t2v" else ""
        if nxt:
            _log_switch(name, nxt, err)
    return {"ok": False, "error": "所有文生视频链路均不可用", "tried": tried}


_SHOT_CHAIN_PREMIUM = ("kling_t2v", "ark_t2v", "wan_t2v")
_SHOT_CHAIN_STD = ("ark_t2v", "wan_t2v", "kling_t2v")


def video_shot(prompt, tier="standard", duration=5, ratio="9:16", output_path=None):
    """按镜头重要度选模型，前台不感知：
       premium  = 可灵 720P（人物动作、物理连贯最好，贵）
       standard = 方舟 Seedance lite 720P（最省，够用）
       任何一家报错/欠费/超时自动往下一家走，万相 480P 作最后兜底。"""
    import direct_api as DAPI
    premium = (tier == "premium")
    chain = _SHOT_CHAIN_PREMIUM if premium else _SHOT_CHAIN_STD
    tried = []
    for name in chain:
        if not _has_key(name):
            tried.append({"provider": name, "ok": False, "error": "未配置 Key，已跳过"})
            continue
        if not available(name):
            tried.append({"provider": name, "ok": False, "error": "冷却中，已跳过"})
            continue
        if name == "kling_t2v":
            fn = lambda: DAPI.call("kling_text2video", {
                "prompt": prompt, "duration": str(int(duration)), "mode": "std",
                "aspect_ratio": ratio, "output_path": output_path})
        elif name == "wan_t2v":
            fn = lambda: DAPI.call("wan_text2video", {
                "prompt": prompt, "duration": int(duration),
                "resolution": ("720P" if premium else "480P"),
                "output_path": output_path})
        else:
            fn = lambda: DAPI.call("ark_seedance_t2v", {
                "prompt": prompt, "duration": int(duration), "resolution": "720p",
                "ratio": ratio, "output_path": output_path})
        ok, r, err, kind = _try(name, fn)
        tried.append({"provider": name, "ok": ok, "error": (err or "")[:160]})
        if ok:
            return {**r, "provider": name, "tier": tier, "tried": tried}
        if kind == "fatal":
            break
    return {"ok": False, "error": "所有出画面链路均不可用", "tier": tier, "tried": tried}


def video_i2v(image_path, prompt="", duration=5, ratio="9:16", output_path=None):
    """图生视频：可灵 → 方舟 Seedance（自动切）。"""
    import direct_api as DAPI
    tried = []
    for name in ("kling_i2v", "ark_i2v"):
        if not _has_key(name):
            tried.append({"provider": name, "ok": False, "error": "未配置 Key，已跳过"})
            continue
        if not available(name):
            tried.append({"provider": name, "ok": False, "error": "冷却中，已跳过"})
            continue
        if name == "kling_i2v":
            ok, r, err, kind = _try("kling_i2v", lambda: DAPI.call("kling_image2video", {
                "image_path": image_path, "prompt": prompt, "duration": duration,
                "aspect_ratio": ratio, "output_path": output_path}))
        else:
            ok, r, err, kind = _try("ark_i2v", lambda: DAPI.call("ark_seedance_i2v", {
                "image_path": image_path, "prompt": prompt, "duration": duration,
                "ratio": ratio, "output_path": output_path}))
        tried.append({"provider": name, "ok": ok, "error": err[:160]})
        if ok:
            return {**r, "provider": name, "tried": tried}
        if not ok and kind == "fatal":
            return {"ok": False, "error": err, "tried": tried}
    return {"ok": False, "error": "所有图生视频链路均不可用", "tried": tried}


def health():
    """给后台/前端圆点用：每家的状态、冷却剩余秒数、最近错误。"""
    now = _now()
    rows = {}
    with _LOCK:
        for name, rec in _STATE.items():
            rows[name] = {"ok": bool(rec.get("ok")), "fails": int(rec.get("fails") or 0),
                          "cooldown": max(0, int(float(rec.get("down_until") or 0) - now)),
                          "error": rec.get("err") or "", "ms": rec.get("ms") or 0}
    return {"ok": True, "providers": rows, "switches": list(_EVENTS[-20:])}


def _load_env():
    """自己读一遍 .env，避免路由层先于 direct_api 导入时拿不到 Key。"""
    p = ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if v[:1] in ("'", '"') and v[-1:] == v[:1]:
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v


_load_env()
_load()
