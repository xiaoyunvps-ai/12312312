# -*- coding: utf-8 -*-
"""
OpenMontage 独立能力服务 —— 直接对接第三方 API，不依赖官方 tools/ 包。

覆盖三大核心能力（这些是"能跑通"优先的直连实现）：
  1. 声音克隆：
     - ElevenLabs Instant Voice Clone：上传样本创建 voice_id + 用 voice_id 合成
     - Fish Audio：用 reference_id 复用克隆声音合成
  2. 口型同步：可灵 Kling（identify-face → advanced-lip-sync，云端免 GPU）
  3. 混剪：FFmpeg 本地（拼接 / 裁剪 / BGM 卡点 / 去静音）

设计：每个能力和 app.py 通过 subprocess 或 import 调用；API Key 从请求参数或 .env 读取。
所有函数返回统一 dict：{ok, data, error, artifacts}
"""
import os
import sys
import json
import re
import time
import base64
import subprocess
import mimetypes
from pathlib import Path

ROOT = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)
OUT_DIR = ROOT / "capability_outputs"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _outdir() -> Path:
    """当前用户的输出目录（/data/www/mp4/<手机号>/outputs），按人隔离。"""
    try:
        import user_ctx as U
        d = U.out_dir()
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        return OUT_DIR


# ==================== 剪辑中间碎片自动清理（2026-12-08 用户要求） ====================
# 只处理明确属于「中间产物」的文件名，绝不碰用户成片/配音/克隆样本/原片：
#   _sm_* / _seg_* / _norm_* / _concat_* / _merged_* / _montage_*  镜头切片、拼接清单
#   *_fit.mp3                                                    音频拟合中间文件
# 保护期默认 120 秒：防止多用户/并发任务还在读取同一目录里的中间文件。
_SCRAP_PREFIX = ("_sm_", "_seg_", "_norm_", "_concat_", "_merged_", "_montage_")


def is_scrap_file(name: str) -> bool:
    n = (name or "").lower()
    if n.startswith("."):
        return False
    if n.startswith(_SCRAP_PREFIX):
        return True
    # 拟合音频：xxx_fit.mp3 / lsfit_xxx.mp3（合成后不再需要）
    # 注意：这里必须只按结尾判断。以前排除了 doubao_/tts_ 前缀，导致
    # doubao_tts_1796717415_fit.mp3 被当成正式配音永久留下，播放列表里凭空多一条
    # （用户看到的「三个配音」其中一个就是它）。原始配音文件名是 doubao_tts_<时间戳>.mp3，
    # 不会以 _fit.mp3 结尾，所以按结尾判定不会误删。
    if n.startswith("lsfit_") or n.endswith("_fit.mp3"):
        return True
    return False


def purge_scraps(folder=None, protect=120):
    """删除当前用户输出目录里的剪辑中间碎片，返回 (删除数量, 释放字节数, 文件名列表)。

    安全边界：
      - 只删 is_scrap_file 命中的明确中间文件；
      - 保护期内的不删（防并发任务）；
      - 不碰 uploads（用户原片）、正式成片（dubbed_/subtitled_/smart_montage_ 等）、
        配音音频（doubao_tts_/tts_ 等）、克隆声音样本、抠图结果。
    """
    try:
        d = Path(folder) if folder else _outdir()
    except Exception:
        return 0, 0
    if not d or not d.is_dir():
        return 0, 0
    now = time.time()
    count = 0
    freed = 0
    names = []
    for f in list(d.iterdir()):
        try:
            if not f.is_file() or not is_scrap_file(f.name):
                continue
            if now - f.stat().st_mtime < protect:
                continue
            size = f.stat().st_size
            f.unlink()
            count += 1
            freed += size
            names.append(f.name)
        except OSError:
            pass
    return count, freed, names


def purge_orphan_dubbed(folder=None, protect=120):
    """删除「已有带字幕成片、却还留着无字幕中间版」的重复视频。

    字幕烧录成功后成片是 subtitled_<ts>_dubbed_<orig>.mp4；若同一 dubbed_<orig>.mp4
    仍在，就是同一任务的无字幕副本（画面/声音一样），用户会看到「两份一模一样」。
    只删能匹配到 subtitled 成片的 dubbed 中间版，绝不动独立的 dubbed 成片（用户没勾字幕时它就是最终成片）。
    返回 (删除数量, 文件名列表)。
    """
    try:
        d = Path(folder) if folder else _outdir()
    except Exception:
        return 0, []
    if not d or not d.is_dir():
        return 0, []
    try:
        subs = [f.name for f in d.iterdir() if f.is_file() and f.name.startswith("subtitled_")]
    except OSError:
        return 0, []
    # subtitled_1796643833_dubbed_1796643832.mp4 → 需要保护的 orig token = 1796643832
    orphans = set()
    for s in subs:
        # 兼容 subtitled_<ts>_dubbed_<orig>.mp4 及 subtitled_<ts>_<orig>.mp4 两种命名
        m = re.search(r"_dubbed_([A-Za-z0-9_]+?)\.mp4$", s)
        if m:
            orphans.add(f"dubbed_{m.group(1)}.mp4")
        else:
            m2 = re.match(r"subtitled_\d+_(.+?)\.mp4$", s)
            if m2 and m2.group(1):
                orphans.add(m2.group(1) + ".mp4")
    now = time.time()
    removed = []
    for name in orphans:
        f = d / name
        try:
            if not f.is_file():
                continue
            if now - f.stat().st_mtime < protect:
                continue
            f.unlink()
            removed.append(name)
        except OSError:
            pass
    return len(removed), removed

# 真实端点（来自官方源码核对）
KLING_BASE = os.environ.get("KLING_API_BASE_URL", "https://api-singapore.klingai.com")
FISH_TTS_URL = "https://api.fish.audio/v1/tts"
FISH_MODEL_URL = "https://api.fish.audio/model"
ELEVEN_BASE = os.environ.get("ELEVENLABS_API_URL", "https://api.elevenlabs.io/v1")
HEYGEN_BASE = "https://api.heygen.com/v1"


# ==================== ffmpeg/ffprobe 自动定位 ====================
# 解析顺序：PATH → 常见安装目录 → .env 里 FFMPEG_DIR 指定目录。
# 场景：服务器装了 ffmpeg 但 uvicorn 服务进程 PATH 里没有；或本机未加 PATH 用 agent --ffmpeg。
def _find_ff_bin(name):
    import shutil, os
    p = shutil.which(name)
    if p:
        return p
    cands = []
    if name == "ffmpeg":
        cands = ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/snap/bin/ffmpeg",
                 "/opt/ffmpeg/ffmpeg", "/root/.local/bin/ffmpeg"]
    else:
        cands = ["/usr/bin/ffprobe", "/usr/local/bin/ffprobe", "/snap/bin/ffprobe",
                 "/opt/ffmpeg/ffprobe", "/root/.local/bin/ffprobe"]
    # .env / 环境变量指定的目录
    ffdir = os.environ.get("FFMPEG_DIR", "")
    if ffdir:
        cands.insert(0, str(__import__("pathlib").Path(ffdir) / name))
    for c in cands:
        for cand in (c, c + ".exe"):  # Windows 下必须带 .exe 才能命中
            if __import__("os").path.isfile(cand):
                return cand
    return name  # 交给上层自检报「未找到 ffmpeg」的明确错误

_FF_CACHE = {}
def ffmpeg_bin():
    if "ffmpeg" not in _FF_CACHE:
        _FF_CACHE["ffmpeg"] = _find_ff_bin("ffmpeg")
    return _FF_CACHE["ffmpeg"]
def ffprobe_bin():
    if "ffprobe" not in _FF_CACHE:
        _FF_CACHE["ffprobe"] = _find_ff_bin("ffprobe")
    return _FF_CACHE["ffprobe"]


def _result(ok, data=None, error=None, artifacts=None):
    return {"ok": bool(ok), "data": data or {}, "error": error,
            "artifacts": artifacts or []}


def _key(explicit, env_name):
    return explicit or os.environ.get(env_name, "")


def _load_env():
    """读项目根目录 .env 到 os.environ（不覆盖已有）。"""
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


# ==================== 0. 配音员目录 + 多语言 ====================

# 常用配音语言（ElevenLabs multilingual_v2 / Fish Audio 均支持）
LANGUAGES = [
    {"code": "zh", "name": "中文", "flag": "🇨🇳"},
    {"code": "en", "name": "英文", "flag": "🇺🇸"},
    {"code": "fr", "name": "法语", "flag": "🇫🇷"},
    {"code": "th", "name": "泰语", "flag": "🇹🇭"},
    {"code": "id", "name": "印尼语", "flag": "🇮🇩"},
    {"code": "ko", "name": "韩语", "flag": "🇰🇷"},
    {"code": "ja", "name": "日语", "flag": "🇯🇵"},
    {"code": "es", "name": "西班牙语", "flag": "🇪🇸"},
    {"code": "de", "name": "德语", "flag": "🇩🇪"},
    {"code": "pt", "name": "葡萄牙语", "flag": "🇧🇷"},
    {"code": "ru", "name": "俄语", "flag": "🇷🇺"},
    {"code": "it", "name": "意大利语", "flag": "🇮🇹"},
    {"code": "vi", "name": "越南语", "flag": "🇻🇳"},
    {"code": "ar", "name": "阿拉伯语", "flag": "🇸🇦"},
    {"code": "hi", "name": "印地语", "flag": "🇮🇳"},
]

# ElevenLabs 官方常用音色（voice_id 为其公开标准 ID），作为未拉取账户音色时的兜底
VOICE_PRESETS = [
    {"voice_id": "21m00Tcm4TlvDq8ikWAM", "name": "Rachel", "gender": "女", "style": "清晰自然·通用"},
    {"voice_id": "pNInz6obpgDQGcFmaJgB", "name": "Adam", "gender": "男", "style": "深沉稳重·旁白"},
    {"voice_id": "ErXwobaYiN019PkySvjV", "name": "Antoni", "gender": "男", "style": "温和自然·讲解"},
    {"voice_id": "PIbz52G3mBFRr5DUMklH", "name": "Arnold", "gender": "男", "style": "浑厚磁性"},
    {"voice_id": "XB0fDUnXU5powFXDhCwa", "name": "Charlotte", "gender": "女", "style": "干练专业"},
    {"voice_id": "Xb7hH8MSUJpSbSDYk0k2", "name": "Alice", "gender": "女", "style": "活泼亲切"},
    {"voice_id": "XrExE9yKIg1WjnnlVkGX", "name": "Matilda", "gender": "女", "style": "柔和温暖"},
    {"voice_id": "af5Kqsj9kRXHpZgAatU0", "name": "Samantha", "gender": "女", "style": "甜美清晰"},
    {"voice_id": "Ong4GagV9qw7lwg4jFqR", "name": "Daniel", "gender": "男", "style": "明亮有力"},
    {"voice_id": "pFZP81cHx3IAIzsyDy5F", "name": "Lily", "gender": "女", "style": "轻柔细腻"},
    {"voice_id": "2qynjcnMJ20XOuIIb7gk", "name": "Serena", "gender": "女", "style": "优雅从容"},
]


def voice_catalog(provider="eleven", api_key=None, include_presets=True):
    """列出可选配音员（预设 + 账户内已克隆），并附带多语言列表。"""
    voices = []
    if provider == "eleven":
        live = eleven_list_voices(api_key=api_key)
        if live["ok"]:
            for v in live["data"].get("voices", []):
                voices.append({"voice_id": v.get("voice_id"),
                               "name": v.get("name") or "未命名",
                               "gender": (v.get("labels") or {}).get("gender", ""),
                               "style": (v.get("labels") or {}).get("accent", ""),
                               "source": "account"})
        if include_presets:
            have = {v["voice_id"] for v in voices}
            for p in VOICE_PRESETS:
                if p["voice_id"] not in have:
                    voices.append({**p, "source": "preset"})
    elif provider == "fish":
        live = fish_list_models(api_key=api_key)
        if live["ok"]:
            for m in live["data"].get("models", []):
                voices.append({"voice_id": m.get("id"), "name": m.get("name") or "未命名",
                               "gender": "", "style": m.get("type", ""), "source": "account"})
    return _result(True, {"voices": voices, "languages": LANGUAGES,
                          "provider": provider,
                          "live_ok": (provider == "eleven" and bool(_key(api_key, "ELEVENLABS_API_KEY")))})


def speak(text, voice_id=None, language="zh", provider="eleven", api_key=None,
          speed=1.0, stability=0.5, similarity_boost=0.75, reference_id=None,
          output_path=None):
    """统一配音入口：选音色(或克隆音色) + 语言 + 文案 → 音频文件。
    provider=eleven 用 voice_id + language_code；provider=fish 用 reference_id。"""
    if not text:
        return _result(False, error="文案 text 必填")
    if provider == "eleven":
        if not voice_id:
            return _result(False, error="请选择一个配音员（voice_id）")
        return eleven_tts(text, voice_id, api_key=api_key, language=language,
                          output_path=output_path, speed=float(speed),
                          stability=float(stability), similarity_boost=float(similarity_boost))
    elif provider == "fish":
        return fish_tts(text, api_key=api_key, reference_id=reference_id,
                        output_path=output_path)
    return _result(False, error="未知配音服务: " + str(provider))


# ==================== 1. 声音克隆 ====================

def eleven_list_voices(api_key=None):
    """列出 ElevenLabs 账户里的声音（含已克隆的），返回 voice_id 列表。"""
    key = _key(api_key, "ELEVENLABS_API_KEY")
    if not key:
        return _result(False, error="缺少 ElevenLabs API Key")
    try:
        import requests
        r = requests.get(f"{ELEVEN_BASE}/voices", headers={"xi-api-key": key}, timeout=30)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:300]}")
        voices = [{"voice_id": v.get("voice_id"), "name": v.get("name"),
                   "category": v.get("category"), "labels": v.get("labels", {})}
                  for v in r.json().get("voices", [])]
        return _result(True, {"voices": voices})
    except Exception as e:
        return _result(False, error=str(e))


def eleven_clone_voice(name, audio_paths, api_key=None, remove_bg=True, description=""):
    """上传音频样本创建克隆声音（IVC），返回 voice_id。"""
    key = _key(api_key, "ELEVENLABS_API_KEY")
    if not key:
        return _result(False, error="缺少 ElevenLabs API Key")
    if not audio_paths:
        return _result(False, error="至少需要一个或多个音频样本路径")
    files = []
    try:
        for ap in audio_paths:
            p = Path(ap)
            if not p.exists():
                return _result(False, error=f"音频文件不存在: {ap}")
            files.append(("files", (p.name, p.read_bytes(),
                                    mimetypes.guess_type(p.name)[0] or "audio/mpeg")))
        data = {"name": name, "remove_background_noise": str(bool(remove_bg)).lower()}
        if description:
            data["description"] = description
        import requests
        r = requests.post(f"{ELEVEN_BASE}/voices/ivc/create",
                          headers={"xi-api-key": key}, data=data, files=files, timeout=180)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:400]}")
        j = r.json()
        return _result(True, {"voice_id": j.get("voice_id"),
                              "requires_verification": j.get("requires_verification", False),
                              "name": name})
    except Exception as e:
        return _result(False, error=str(e))
    finally:
        for _, tup in files:
            pass


def eleven_tts(text, voice_id, api_key=None, model_id="eleven_multilingual_v2",
               output_format="mp3_44100_128", output_path=None, stability=0.5,
               similarity_boost=0.75, speed=1.0, language=None):
    """用 voice_id 合成语音，保存文件。"""
    key = _key(api_key, "ELEVENLABS_API_KEY")
    if not key:
        return _result(False, error="缺少 ElevenLabs API Key")
    if not text or not voice_id:
        return _result(False, error="text 和 voice_id 必填")
    try:
        import requests
        payload = {"text": text, "model_id": model_id,
                   "voice_settings": {"stability": float(stability),
                                      "similarity_boost": float(similarity_boost),
                                      "speed": float(speed)}}
        if language:
            payload["language_code"] = language
        r = requests.post(f"{ELEVEN_BASE}/text-to-speech/{voice_id}",
                          headers={"xi-api-key": key, "Content-Type": "application/json"},
                          json=payload, params={"output_format": output_format}, timeout=180)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:400]}")
        ext = "wav" if "wav" in output_format else "mp3"
        out = Path(output_path or (_outdir() / f"eleven_tts_{int(time.time())}.{ext}"))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(r.content)
        return _result(True, {"output": str(out), "voice_id": voice_id,
                              "size": len(r.content), "model_id": model_id},
                       artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def fish_tts(text, api_key=None, model="s2.1-pro", reference_id=None,
             format="mp3", output_path=None, normalize=True, latency="normal",
             mp3_bitrate=128, **kwargs):
    """Fish Audio TTS。reference_id 为已克隆声音模型 ID；不填则用默认声音。"""
    key = _key(api_key, "FISH_AUDIO_API_KEY")
    if not key:
        return _result(False, error="缺少 Fish Audio API Key")
    if not text:
        return _result(False, error="text 必填")
    try:
        import requests
        body = {"text": text, "format": format, "normalize": bool(normalize),
                "latency": latency, "chunk_length": int(kwargs.get("chunk_length", 300))}
        if format == "mp3":
            body["mp3_bitrate"] = int(mp3_bitrate)
        if reference_id:
            body["reference_id"] = reference_id
        for f in ("temperature", "top_p", "repetition_penalty", "sample_rate"):
            if kwargs.get(f) is not None:
                body[f] = kwargs[f]
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                   "model": model}
        r = requests.post(FISH_TTS_URL, headers=headers, json=body, timeout=180)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:400]}")
        out = Path(output_path or (_outdir() / f"fish_tts_{int(time.time())}.{format}"))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(r.content)
        return _result(True, {"output": str(out), "model": model,
                              "reference_id": reference_id, "size": len(r.content)},
                       artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def fish_list_models(api_key=None):
    """列出 Fish Audio 账户里已克隆的声音模型（含 reference_id）。"""
    key = _key(api_key, "FISH_AUDIO_API_KEY")
    if not key:
        return _result(False, error="缺少 Fish Audio API Key")
    try:
        import requests
        r = requests.get(FISH_MODEL_URL,
                         headers={"Authorization": f"Bearer {key}"}, timeout=30)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:300]}")
        j = r.json()
        items = j.get("data", j) if isinstance(j, dict) else j
        models = [{"id": m.get("_id") or m.get("id") or m.get("model_id"),
                   "name": m.get("name", ""), "type": m.get("type", "")}
                  for m in (items or [])]
        return _result(True, {"models": models})
    except Exception as e:
        return _result(False, error=str(e))


# ==================== 2. 口型同步（可灵 Kling）====================

def _kling_jwt(ak, sk):
    """可灵官方鉴权：AccessKey + SecretKey 签 HS256 JWT（有效期 30 分钟）。"""
    import hmac
    import hashlib
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    now = int(time.time())
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64(json.dumps({"iss": ak, "exp": now + 1800, "nbf": now - 5},
                          separators=(",", ":")).encode())
    sign = b64(hmac.new(sk.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sign}"


def _kling_token(api_key=None):
    """兼容三种填法，避免「Key 明明是对的却 1002」：
      ① 完整 JWT（eyJ 开头）→ 直接用；
      ② AccessKey:SecretKey（中间一个冒号）→ 现场签 JWT；
      ③ 单独 KLING_ACCESS_KEY + KLING_SECRET_KEY 两个环境变量 → 现场签 JWT；
      ④ 其它（控制台生成的 API Key）→ 原样 Bearer。
    """
    raw = (api_key or os.environ.get("KLING_API_KEY") or "").strip()
    ak = (os.environ.get("KLING_ACCESS_KEY") or "").strip()
    sk = (os.environ.get("KLING_SECRET_KEY") or "").strip()
    if not raw and ak and sk:
        return _kling_jwt(ak, sk)
    if raw.startswith("eyJ") and raw.count(".") == 2:
        return raw
    if raw.count(":") == 1 and not raw.startswith("http"):
        a, b = raw.split(":", 1)
        if a.strip() and b.strip():
            return _kling_jwt(a.strip(), b.strip())
    return raw


def _kling_headers(api_key):
    return {"Authorization": f"Bearer {_kling_token(api_key)}", "Accept": "application/json",
            "Content-Type": "application/json"}


_KLING_BASES = {}


def _kling_bases():
    """当前端点 + 另一个地区端点：1002 时自动换区重试（Key 没错、地区填错也能救回来）。"""
    cur = (KLING_BASE or "").rstrip("/")
    alt = ("https://api-beijing.klingai.com" if "singapore" in cur
           else "https://api-singapore.klingai.com")
    return [cur] + ([alt] if alt != cur else [])


def _kling_req(method, path, key, **kw):
    """可灵请求：带上 JWT/Bearer，遇到 1002 自动换地区端点再试一次。"""
    import requests
    last = None
    for base in _kling_bases():
        try:
            r = requests.request(method, base + path, headers=_kling_headers(key), **kw)
        except Exception as e:
            last = e
            continue
        if r.status_code == 200:
            _KLING_BASES[key[:8]] = base
            return r
        last = r
        try:
            code = (r.json() or {}).get("code")
        except Exception:
            code = None
        if code == 1002:
            continue
        return r
    if isinstance(last, Exception):
        raise last
    return last


def _kling_fail(r):
    """可灵鉴权/接口错误的人话翻译：1002=Key 不存在，直接告诉用户去哪改。"""
    txt = (r.text or "")[:400]
    code, msg = None, ""
    try:
        j = r.json()
        code = j.get("code")
        msg = str(j.get("message") or "")
    except Exception:
        pass
    low = txt.lower()
    if code in (1001, 1002, 1003, 1004, 1005) or "api key" in low or "unauthorized" in low:
        return ("可灵鉴权失败（" + (msg or f"code {code}") + "）：Key 支持三种填法 —— "
                "① 控制台生成的 API Key 原样填；② AccessKey:SecretKey（冒号分隔，系统自动签 JWT）；"
                "③ 分开填 KLING_ACCESS_KEY / KLING_SECRET_KEY。已自动尝试新加坡与北京两个端点，"
                "仍失败请核对账号地区、Key 类型（AK/SK 不能只填一个）和有效期")
    return f"HTTP {r.status_code}: {txt}"


def kling_identify_face(video_url=None, video_id=None, api_key=None):
    """第一步：识别视频中的人脸，拿 session_id 和 face 列表。"""
    key = _key(api_key, "KLING_API_KEY")
    if not key:
        return _result(False, error="缺少可灵 API Key (KLING_API_KEY)")
    if not (video_url or video_id):
        return _result(False, error="需要 video_url 或 video_id（可灵不接受本地路径直接上传）")
    try:
        import requests
        payload = {}
        if video_id:
            payload["video_id"] = str(video_id)
        if video_url:
            payload["video_url"] = str(video_url)
        r = _kling_req("POST", "/v1/videos/identify-face", key, json=payload, timeout=60)
        if r.status_code != 200:
            return _result(False, error=_kling_fail(r))
        data = r.json().get("data", {})
        return _result(True, {"session_id": data.get("session_id"),
                              "faces": data.get("faces", []), "raw": data})
    except Exception as e:
        return _result(False, error=str(e))


def kling_lip_sync(session_id, face_choose, audio_url=None, sound_file=None,
                   api_key=None, sound_start_time=0, sound_end_time=None,
                   sound_insert_time=0, output_path=None, poll_interval=5,
                   timeout_seconds=900):
    """第二步：用 session_id + 选中的脸 + 音频，生成口型同步视频。轮询任务到完成。"""
    key = _key(api_key, "KLING_API_KEY")
    if not key:
        return _result(False, error="缺少可灵 API Key (KLING_API_KEY)")
    if not session_id:
        return _result(False, error="缺少 session_id，请先调用 identify_face")
    if not (audio_url or sound_file):
        return _result(False, error="需要 audio_url 或 sound_file（base64 音频）")
    if isinstance(face_choose, dict):
        face_choose = [face_choose]
    if not isinstance(face_choose, list) or not face_choose:
        return _result(False, error="需要 face_choose（选中的人脸，从 identify_face 结果里选）")
    try:
        import requests
        face_item = dict(face_choose[0])
        if audio_url:
            face_item["sound_file_url"] = audio_url
        elif sound_file:
            face_item["sound_file"] = sound_file
        face_item["sound_insert_time"] = int(sound_insert_time)
        if sound_start_time is not None:
            face_item["sound_start_time"] = int(sound_start_time)
        if sound_end_time is not None:
            face_item["sound_end_time"] = int(sound_end_time)
        payload = {"session_id": session_id, "face_choose": [face_item]}
        r = _kling_req("POST", "/v1/videos/advanced-lip-sync", key, json=payload, timeout=60)
        if r.status_code != 200:
            return _result(False, error=_kling_fail(r))
        data = r.json().get("data", {})
        task_id = data.get("task_id") or data.get("id")
        if not task_id:
            return _result(True, {"submitted": True, "raw": data,
                                  "note": "任务已提交但未返回 task_id，请到可灵控制台查看"})
        # 轮询任务状态
        deadline = time.time() + timeout_seconds
        last = data
        while time.time() < deadline:
            time.sleep(poll_interval)
            pr = _kling_req("GET", f"/v1/videos/{task_id}", key, timeout=30)
            if pr.status_code != 200:
                continue
            last = pr.json().get("data", {})
            status = str(last.get("status", "")).lower()
            if status in ("succeed", "success", "completed"):
                videos = last.get("videos", []) or []
                url = None
                if videos:
                    url = videos[0].get("url") if isinstance(videos[0], dict) else videos[0]
                artifacts = []
                if url:
                    out = Path(output_path or (_outdir() / f"kling_lipsync_{task_id}.mp4"))
                    out.parent.mkdir(parents=True, exist_ok=True)
                    vr = requests.get(url, timeout=300, stream=True)
                    with open(out, "wb") as f:
                        for chunk in vr.iter_content(1024 * 256):
                            if chunk:
                                f.write(chunk)
                    artifacts = [str(out)]
                return _result(True, {"task_id": task_id, "status": status,
                                      "video_url": url, "raw": last}, artifacts=artifacts)
            if status in ("failed", "error"):
                return _result(False, error=f"可灵任务失败: {last.get('status_msg') or last}")
        return _result(False, error=f"轮询超时（{timeout_seconds}s），task_id={task_id}，最后状态={last.get('status')}")
    except Exception as e:
        return _result(False, error=str(e))


def kling_lip_sync_full(video_url, audio_url, face_index=0, api_key=None,
                        auto_select=True, output_path=None, **kwargs):
    """一步到位：识别人脸 → 自动选脸 → 口型同步。最常用入口。"""
    ident = kling_identify_face(video_url=video_url, api_key=api_key)
    if not ident["ok"]:
        return ident
    faces = ident["data"].get("faces", [])
    if not faces:
        return _result(False, error="未识别到人脸")
    idx = int(face_index)
    if idx >= len(faces):
        idx = 0
    face = faces[idx]
    # 构造 face_choose：用可灵返回的 face 信息
    face_choose = {"face_id": face.get("face_id")} if face.get("face_id") else face
    # 音画时长对齐：探测源视频时长，音频本地拟合后转 base64 直传（全站强制规则）
    _kw = dict(kwargs)
    try:
        vd = media_duration_s(video_url) if video_url else 0.0
        _ap = _resolve_upload(str(audio_url or "").split("?")[0].rsplit("/", 1)[-1]) if audio_url else None
        if vd > 1.0 and _ap:
            _fit = fit_audio_duration(_ap, vd)
            if _fit.get("ok") and _fit["data"].get("path") and _fit["data"].get("mode") not in ("skip", "as_is"):
                _kw.pop("audio_url", None)
                _kw["sound_file"] = audio_to_base64(Path(_fit["data"]["path"]))
    except Exception:
        pass
    return kling_lip_sync(session_id=ident["data"]["session_id"],
                          face_choose=face_choose, audio_url=audio_url,
                          api_key=api_key, output_path=output_path, **_kw)


def kling_image2video(image_path=None, image_url=None,
                      prompt="画中人物自然站立，轻微的身体动作，看向镜头微笑，真实自然，不夸张变形",
                      model_name="kling-v1-6", duration="10", mode="std",
                      aspect_ratio="9:16", cfg_scale=0.5, api_key=None,
                      output_path=None, poll_interval=5, timeout_seconds=900):
    """可灵图生视频：一张半身照 → 人物动起来的短视频。
    image_path 传服务器本地文件（自动按文件名在本人目录解析并转 base64），
    或直接传 image_url。轮询任务到完成，成片下载到本地。"""
    key = _key(api_key, "KLING_API_KEY")
    if not key:
        return _result(False, error="缺少可灵 API Key (KLING_API_KEY)")
    img = None
    if image_url:
        img = str(image_url)
    elif image_path:
        p = _resolve_upload(image_path)
        if not p:
            return _result(False, error=f"找不到图片文件: {image_path}")
        try:
            img = base64.b64encode(Path(p).read_bytes()).decode()
        except Exception as e:
            return _result(False, error=f"读取图片失败: {e}")
    if not img:
        return _result(False, error="需要 image_path 或 image_url")
    try:
        import requests
        payload = {"model_name": model_name, "image": img, "prompt": prompt,
                   "duration": str(duration), "mode": mode,
                   "aspect_ratio": aspect_ratio, "cfg_scale": cfg_scale}
        r = _kling_req("POST", "/v1/videos/image2video", key, json=payload, timeout=120)
        if r.status_code != 200:
            return _result(False, error=_kling_fail(r))
        data = r.json().get("data", {})
        task_id = data.get("task_id") or data.get("id")
        if not task_id:
            return _result(False, error=f"可灵未返回任务ID: {str(data)[:300]}")
        deadline = time.time() + timeout_seconds
        last = data
        while time.time() < deadline:
            time.sleep(poll_interval)
            pr = _kling_req("GET", f"/v1/videos/{task_id}", key, timeout=30)
            if pr.status_code != 200:
                continue
            last = pr.json().get("data", {})
            status = str(last.get("status", "")).lower()
            if status in ("succeed", "success", "completed"):
                videos = (last.get("videos") or []
                          or (last.get("task_result") or {}).get("videos") or [])
                url = None
                if videos:
                    url = videos[0].get("url") if isinstance(videos[0], dict) else videos[0]
                artifacts = []
                if url:
                    out = Path(output_path or (_outdir() / f"kling_i2v_{task_id}.mp4"))
                    out.parent.mkdir(parents=True, exist_ok=True)
                    vr = requests.get(url, timeout=300, stream=True)
                    with open(out, "wb") as f:
                        for chunk in vr.iter_content(1024 * 256):
                            if chunk:
                                f.write(chunk)
                    artifacts = [str(out)]
                return _result(True, {"task_id": task_id, "video_url": url,
                                      "raw": last}, artifacts=artifacts)
            if status in ("failed", "error"):
                return _result(False, error=f"可灵图生视频失败: {last.get('status_msg') or last}")
        return _result(False, error=f"轮询超时（{timeout_seconds}s），task_id={task_id}，最后状态={last.get('status')}")
    except Exception as e:
        return _result(False, error=str(e))


def kling_text2video(prompt, model_name="kling-v1-6", duration="5", mode="std",
                     aspect_ratio="9:16", cfg_scale=0.5, negative_prompt="",
                     api_key=None, output_path=None, poll_interval=5, timeout_seconds=900):
    """可灵文生视频：只给画面描述就出一个镜头（方舟不可用时的备用链路）。"""
    key = _key(api_key, "KLING_API_KEY")
    if not key:
        return _result(False, error="缺少可灵 API Key (KLING_API_KEY)")
    if not (prompt or "").strip():
        return _result(False, error="画面描述为空")
    try:
        import requests
        payload = {"model_name": model_name, "prompt": str(prompt)[:2000],
                   "duration": str(duration), "mode": mode,
                   "aspect_ratio": aspect_ratio, "cfg_scale": cfg_scale}
        if negative_prompt:
            payload["negative_prompt"] = str(negative_prompt)[:500]
        r = _kling_req("POST", "/v1/videos/text2video", key, json=payload, timeout=120)
        if r.status_code != 200:
            return _result(False, error=_kling_fail(r))
        data = r.json().get("data", {})
        task_id = data.get("task_id") or data.get("id")
        if not task_id:
            return _result(False, error=f"可灵未返回任务ID: {str(data)[:300]}")
        deadline = time.time() + timeout_seconds
        last = data
        while time.time() < deadline:
            time.sleep(poll_interval)
            pr = _kling_req("GET", f"/v1/videos/{task_id}", key, timeout=30)
            if pr.status_code != 200:
                continue
            last = pr.json().get("data", {})
            status = str(last.get("status", "")).lower()
            if status in ("succeed", "success", "completed"):
                videos = (last.get("videos") or []
                          or (last.get("task_result") or {}).get("videos") or [])
                url = videos[0].get("url") if videos and isinstance(videos[0], dict) else (videos[0] if videos else None)
                artifacts = []
                if url:
                    out = Path(output_path or (_outdir() / f"kling_t2v_{task_id}.mp4"))
                    out.parent.mkdir(parents=True, exist_ok=True)
                    vr = requests.get(url, timeout=300, stream=True)
                    with open(out, "wb") as f:
                        for chunk in vr.iter_content(1024 * 256):
                            if chunk:
                                f.write(chunk)
                    artifacts = [str(out)]
                return _result(True, {"task_id": task_id, "video_url": url,
                                      "raw": last}, artifacts=artifacts)
            if status in ("failed", "error"):
                return _result(False, error=f"可灵文生视频失败: {last.get('status_msg') or last}")
        return _result(False, error=f"轮询超时（{timeout_seconds}s），task_id={task_id}")
    except Exception as e:
        return _result(False, error=str(e))


def kling_photo_talk(image_path=None, image_url=None, audio_path=None,
                     prompt="画中人物自然站立，轻微的身体动作，看向镜头微笑，真实自然，不夸张变形",
                     model_name="kling-v1-6", duration="10", mode="std",
                     aspect_ratio="9:16", face_index=0, api_key=None,
                     output_path=None, timeout_seconds=900):
    """照片说话一步到位（图片做视频核心链路）：
    ① 可灵图生视频让半身照动起来 → ② 识别人脸 → ③ 克隆声音/平台音色的配音驱动口型 → 成片 mp4。
    audio_path 传配音文件（本人目录内文件名或绝对路径）。"""
    key = _key(api_key, "KLING_API_KEY")
    if not key:
        return _result(False, error="缺少可灵 API Key (KLING_API_KEY)")
    if not audio_path:
        return _result(False, error="缺少配音音频 audio_path（请先生成配音）")
    ap = _resolve_upload(audio_path)
    if not ap:
        return _result(False, error=f"找不到配音音频: {audio_path}")
    # 音画时长对齐：配音自动匹配视频时长（全站强制规则）
    _fit = fit_audio_duration(ap, float(duration or 10))
    if _fit.get("ok") and _fit["data"].get("path"):
        ap = Path(_fit["data"]["path"])
    # ① 图生视频
    r1 = kling_image2video(image_path=image_path, image_url=image_url, prompt=prompt,
                           model_name=model_name, duration=duration, mode=mode,
                           aspect_ratio=aspect_ratio, api_key=key,
                           timeout_seconds=timeout_seconds)
    if not r1["ok"]:
        return r1
    video_url = r1["data"].get("video_url")
    if not video_url:
        return _result(False, error="图生视频完成但未返回视频地址")
    # ② 识别人脸
    ident = kling_identify_face(video_url=video_url, api_key=key)
    if not ident["ok"]:
        return _result(False, error=f"人脸识别失败: {ident.get('error')}",
                       data={"video_url": video_url})
    faces = ident["data"].get("faces", [])
    if not faces:
        return _result(False, error="照片/视频里未识别到人脸，请换一张清晰的正面半身照",
                       data={"video_url": video_url})
    idx = int(face_index) if int(face_index) < len(faces) else 0
    face = faces[idx]
    face_choose = {"face_id": face.get("face_id")} if face.get("face_id") else face
    # ③ 配音驱动口型（本地音频转 base64 直传，不经公网中转）
    try:
        sound_b64 = audio_to_base64(ap)
    except Exception as e:
        return _result(False, error=f"音频编码失败: {e}", data={"video_url": video_url})
    r3 = kling_lip_sync(session_id=ident["data"]["session_id"],
                        face_choose=[face_choose], sound_file=sound_b64,
                        api_key=key, output_path=output_path,
                        timeout_seconds=timeout_seconds)
    if r3["ok"]:
        r3["data"]["i2v_task_id"] = r1["data"].get("task_id")
    else:
        # 口型同步失败时至少把图生视频的素材留下，方便重试不重复花钱
        r3["data"] = {"video_url": video_url, "i2v_artifacts": r1.get("artifacts"),
                      "note": "图生视频已成功，仅口型同步失败；可用该视频直接配音替换音轨兜底"}
    return r3


# ==================== 抠图引擎（服务端 rembg · 常驻会话 + 限流 + 缩图 + 缓存） ====================
# 设计要点（2026-12-08）：
#  1. rembg 模型只加载一次常驻内存（首次 2-3 秒，之后每张只算推理），避免每次请求重复加载。
#  2. 全局信号量限并发（默认 2，MATTING_CONCURRENCY 可调），避免多用户同时抠图把 CPU 打满、
#     拖慢同机 ffmpeg 视频渲染。
#  3. 推理前把长边压到 1600px（MATTING_MAX_SIDE 可调），速度提升 2-4 倍，肉眼无差。
#  4. 同一张图 + 同一背景在缓存有效期内直接复用，反复试背景不重复算。
_MATTING_SEM = None
_REMBG_STATE = {"session": None, "model": "", "err": ""}
_MATTING_CACHE = {}
_MATTING_CACHE_MAX = 60


def _matting_sem():
    global _MATTING_SEM
    if _MATTING_SEM is None:
        import threading
        try:
            n = int(os.environ.get("MATTING_CONCURRENCY", "2") or 2)
        except Exception:
            n = 2
        _MATTING_SEM = threading.BoundedSemaphore(max(1, min(4, n)))
    return _MATTING_SEM


def _rembg_session():
    """加载并常驻 rembg 会话。默认 u2net（最普及、必定能跑），
    想更细的边缘可设 REMBG_MODEL=isnet-general-use（需先下载 170MB 模型文件）。"""
    if _REMBG_STATE["session"] is not None:
        return _REMBG_STATE["session"], _REMBG_STATE["model"]
    if _REMBG_STATE["err"]:
        raise RuntimeError(_REMBG_STATE["err"])
    try:
        from rembg import new_session
    except Exception as e:
        msg = ("抠图依赖未安装（服务器执行: pip install rembg onnxruntime）：" + str(e)[:200])
        _REMBG_STATE["err"] = msg
        raise RuntimeError(msg)
    want = (os.environ.get("REMBG_MODEL") or "").strip() or "u2net"
    try:
        _REMBG_STATE["session"] = new_session(want)
        _REMBG_STATE["model"] = want
    except Exception as e:
        _REMBG_STATE["err"] = f"抠图模型 {want} 加载失败（检查 ~/.u2net 模型文件或网络）：{str(e)[:180]}"
        raise RuntimeError(_REMBG_STATE["err"])
    return _REMBG_STATE["session"], want


def matting_health():
    """给健康检查用：返回 (可用?, 码, 说明)，不触发模型加载。"""
    try:
        import rembg  # noqa
        import onnxruntime  # noqa
    except Exception as e:
        return False, "NODEP", "服务器未安装 rembg/onnxruntime（pip install rembg onnxruntime）：" + str(e)[:80]
    if _REMBG_STATE["err"]:
        return False, "MODEL", _REMBG_STATE["err"]
    m = _REMBG_STATE["model"] or (os.environ.get("REMBG_MODEL") or "u2net")
    if _REMBG_STATE["session"] is None:
        home = os.environ.get("U2NET_HOME") or os.path.join(os.path.expanduser("~"), ".u2net")
        if not os.path.exists(os.path.join(home, m + ".onnx")):
            return True, "OK", f"抠图依赖已装（{m} 模型未预下载，首次使用会自动下载 176MB，建议先跑 install_matting.sh）"
    return True, "OK", f"抠图引擎就绪（{m}，服务端推理）"


def _matting_bg(background, w, h, bg_image_path):
    """构造目标背景（与前景同尺寸）。"""
    from PIL import Image, ImageDraw
    if background == "custom":
        bp = _resolve_upload(bg_image_path)
        if not bp:
            return None, f"找不到背景图: {bg_image_path}"
        bg = Image.open(bp).convert("RGB")
        ratio = max(w / max(1, bg.width), h / max(1, bg.height))
        bg = bg.resize((max(w, int(bg.width * ratio + 0.5)),
                        max(h, int(bg.height * ratio + 0.5))))
        left = (bg.width - w) // 2
        top = (bg.height - h) // 2
        return bg.crop((left, top, left + w, top + h)), None
    if background == "white":
        return Image.new("RGB", (w, h), (243, 245, 248)), None
    if background == "gray":
        return Image.new("RGB", (w, h), (203, 208, 215)), None
    if background == "darkblue":
        bg = Image.new("RGB", (w, h))
        dr = ImageDraw.Draw(bg)
        for y in range(h):
            t = y / max(1, h - 1)
            dr.line([(0, y), (w, y)],
                    fill=(int(13 + (30 - 13) * t),
                          int(27 + (46 - 27) * t),
                          int(54 + (78 - 54) * t)))
        return bg, None
    return None, f"未知背景类型: {background}"


def photo_matting(image_path, background="white", bg_image_path=None,
                  api_key=None, output_path=None):
    """自动抠图换背景（图片做视频 · 背景切换）。
    服务端 rembg 推理：抠出人物前景（五官/发型/肩膀边缘完整保留）→ 与新背景合成。
    background:
      original = 保持原背景（不抠图，直接用原图）
      white / gray / darkblue = 内置纯色与渐变背景
      custom  = 用户上传的背景图（bg_image_path，cover 方式铺满）
    返回合成后的图片路径，可直接交给 kling_photo_talk 的 image_path。"""
    p = _resolve_upload(image_path)
    if not p:
        return _result(False, error=f"找不到图片文件: {image_path}")
    if background in ("original", "none", ""):
        return _result(True, {"image_path": str(p), "background": "original"},
                       artifacts=[str(p)])
    try:
        from PIL import Image, ImageOps
    except Exception as e:
        return _result(False, error=f"图片库不可用: {e}")

    p = Path(p)
    try:
        max_side = int(os.environ.get("MATTING_MAX_SIDE", "1600") or 1600)
    except Exception:
        max_side = 1600

    # ---- 结果缓存（同图同背景直接复用，反复挑背景不用重算）----
    outdir = _outdir()
    try:
        st = p.stat()
        ck = f"{outdir}|{p.name}|{st.st_size}|{int(st.st_mtime)}|{background}|{bg_image_path or ''}"
    except Exception:
        ck = ""
    if ck and ck in _MATTING_CACHE:
        cached = _MATTING_CACHE[ck]
        if Path(cached).exists():
            from urllib.parse import quote as _q
            return _result(True, {"image_path": cached, "background": background,
                                  "url": "/capfile/" + _q(Path(cached).name),
                                  "cached": True}, artifacts=[cached])

    try:
        sess, mname = _rembg_session()
    except RuntimeError as e:
        return _result(False, error=str(e))
    from rembg import remove as _rm_remove

    sem = _matting_sem()
    with sem:                                   # 限并发：不跟 ffmpeg 抢满 CPU
        try:
            src = ImageOps.exif_transpose(Image.open(p)).convert("RGBA")
            if max(src.size) > max_side:        # 缩图提速，肉眼看不出差别
                r = max_side / max(src.size)
                src = src.resize((max(1, int(src.width * r)),
                                  max(1, int(src.height * r))), Image.LANCZOS)
            try:
                fg = _rm_remove(src, session=sess)      # rembg 2.x
            except TypeError:
                fg = _rm_remove(src)                    # rembg 1.x 兼容
            w, h = fg.size
            bg, err = _matting_bg(background, w, h, bg_image_path)
            if err:
                return _result(False, error=err)
            out = Image.alpha_composite(bg.convert("RGBA"), fg).convert("RGB")
        except Exception as e:
            return _result(False, error=f"抠图合成失败: {str(e)[:220]}")

    import uuid as _uuid
    outp = Path(output_path) if output_path else \
        (outdir / f"matted_{background}_{_uuid.uuid4().hex[:10]}.jpg")
    outp.parent.mkdir(parents=True, exist_ok=True)
    try:
        out.save(outp, "JPEG", quality=93, optimize=True, progressive=True)
    except Exception:
        out.save(outp, "PNG")
        outp = outp.with_suffix(".png")
    if ck:
        if len(_MATTING_CACHE) >= _MATTING_CACHE_MAX:
            _MATTING_CACHE.pop(next(iter(_MATTING_CACHE)))
        _MATTING_CACHE[ck] = str(outp)
    # 前端预览用：返回同源可访问地址（/capfile 读的就是当前用户的输出目录）
    from urllib.parse import quote as _q
    return _result(True, {"image_path": str(outp), "background": background,
                          "size": [w, h], "engine": f"rembg:{mname}",
                          "url": "/capfile/" + _q(outp.name)},
                   artifacts=[str(outp)])


def _public_url(path, base=None):
    """本地文件 → 公网 /capfile URL（复制进 capability_outputs，走站点域名投递）。"""
    from urllib.parse import quote
    import shutil
    p = _resolve_upload(path)
    if not p:
        return None
    p = Path(p)
    dst = _outdir() / p.name
    if not dst.exists():
        shutil.copy2(p, dst)
    base = base or os.environ.get("P2V_PUBLIC_BASE") or "https://ai.98jf.cn"
    return base.rstrip("/") + "/capfile/" + quote(p.name)


def wan_text2video(prompt, duration=5, resolution="480P", ratio="9:16",
                   api_key=None, output_path=None, model=None,
                   poll_interval=6, timeout_seconds=900):
    """阿里万相 2.5 文生视频（第三备份出画面）。480P 约 0.3 元/秒，比可灵便宜一半。
    只在方舟、可灵都不可用时才走这条，保证整条链不断。"""
    import requests
    key = _key(api_key, "DASHSCOPE_API_KEY")
    if not key:
        return _result(False, error="缺少阿里百炼 API Key (DASHSCOPE_API_KEY)")
    if not (prompt or "").strip():
        return _result(False, error="画面描述为空")
    mdl = model or os.environ.get("WAN_T2V_MODEL") or "wan2.5-t2v-preview"
    wan_base = os.environ.get("DASHSCOPE_BASE", "https://dashscope.aliyuncs.com/api/v1")
    res = str(resolution or "480P").upper()
    if res not in ("480P", "720P", "1080P"):
        res = "480P"
    d = int(float(duration or 5))
    if d not in (5, 10):
        d = 5
    try:
        payload = {"model": mdl,
                   "input": {"prompt": str(prompt)[:1500]},
                   "parameters": {"resolution": res, "duration": d}}
        r = requests.post(wan_base + "/services/aigc/video-generation/generation",
                          headers={"Authorization": "Bearer " + key,
                                   "Content-Type": "application/json",
                                   "X-DashScope-Async": "enable"},
                          json=payload, timeout=120)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:400]}")
        j = r.json()
        out0 = j.get("output") or {}
        task_id = out0.get("task_id") or j.get("task_id") or j.get("request_id")
        if not task_id:
            return _result(False, error="百炼未返回任务ID: " + str(j)[:300])
        deadline = time.time() + timeout_seconds
        last = j
        while time.time() < deadline:
            time.sleep(poll_interval)
            pr = requests.get(wan_base + "/tasks/" + str(task_id),
                              headers={"Authorization": "Bearer " + key}, timeout=30)
            if pr.status_code != 200:
                continue
            last = pr.json()
            out = last.get("output") or {}
            status = str(out.get("task_status") or last.get("status") or "").upper()
            if status in ("SUCCEEDED", "SUCCESS"):
                vurl = out.get("video_url") or out.get("output_url") or ""
                if not vurl:
                    return _result(False, error="任务成功但未返回视频地址: " + str(out)[:300])
                outp = Path(output_path) if output_path else (_outdir() / f"wan_t2v_{task_id}.mp4")
                outp.parent.mkdir(parents=True, exist_ok=True)
                vr = requests.get(vurl, timeout=300, stream=True)
                with open(outp, "wb") as f:
                    for c in vr.iter_content(1024 * 256):
                        if c:
                            f.write(c)
                return _result(True, {"task_id": task_id, "video_url": vurl,
                                      "resolution": res, "model": mdl}, artifacts=[str(outp)])
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                return _result(False, error=f"万相任务失败: {out.get('message') or last}")
        return _result(False, error=f"轮询超时（{timeout_seconds}s），task_id={task_id}")
    except Exception as e:
        return _result(False, error=str(e))


def wan_photo_talk(image_path=None, audio_path=None, resolution="480P",
                   api_key=None, output_path=None, poll_interval=6,
                   timeout_seconds=900):
    """备用引擎：阿里云百炼 Wan2.2-s2v（单张图片 + 音频 → 人物说话视频，一步出片）。
    需要 .env 配置 DASHSCOPE_API_KEY；图片/音频经公网 /capfile 链接投递。"""
    import requests
    key = _key(api_key, "DASHSCOPE_API_KEY")
    if not key:
        return _result(False, error="缺少阿里百炼 API Key (DASHSCOPE_API_KEY)，请先在服务器 .env 配置后再用备用引擎")
    img_url = _public_url(image_path)
    aud_url = _public_url(audio_path)
    if not img_url:
        return _result(False, error=f"图片不可访问: {image_path}")
    if not aud_url:
        return _result(False, error=f"音频不可访问: {audio_path}")
    wan_base = os.environ.get("DASHSCOPE_BASE",
                              "https://dashscope.aliyuncs.com/api/v1")
    try:
        payload = {"model": "wan2.2-s2v",
                   "input": {"image_url": img_url, "audio_url": aud_url},
                   "parameters": {"resolution": resolution}}
        r = requests.post(wan_base + "/services/aigc/video-generation/generation",
                          headers={"Authorization": "Bearer " + key,
                                   "Content-Type": "application/json",
                                   "X-DashScope-Async": "enable"},
                          json=payload, timeout=120)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:400]}")
        d = r.json()
        out0 = d.get("output") or {}
        task_id = out0.get("task_id") or d.get("task_id") or d.get("request_id")
        if not task_id:
            return _result(False, error="百炼未返回任务ID: " + str(d)[:300])
        deadline = time.time() + timeout_seconds
        last = d
        while time.time() < deadline:
            time.sleep(poll_interval)
            pr = requests.get(wan_base + "/tasks/" + str(task_id),
                              headers={"Authorization": "Bearer " + key}, timeout=30)
            if pr.status_code != 200:
                continue
            last = pr.json()
            out = last.get("output") or {}
            status = str(out.get("task_status") or last.get("status") or "").upper()
            if status in ("SUCCEEDED", "SUCCESS"):
                vurl = out.get("video_url") or out.get("output_url") or ""
                if not vurl:
                    return _result(False, error="任务成功但未返回视频地址: " + str(out)[:300])
                outp = Path(output_path) if output_path else \
                    (_outdir() / f"wan_s2v_{task_id}.mp4")
                outp.parent.mkdir(parents=True, exist_ok=True)
                vr = requests.get(vurl, timeout=300, stream=True)
                with open(outp, "wb") as f:
                    for c in vr.iter_content(1024 * 256):
                        if c:
                            f.write(c)
                return _result(True, {"task_id": task_id, "video_url": vurl},
                               artifacts=[str(outp)])
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                return _result(False, error=f"万相任务失败: {out.get('message') or last}")
        return _result(False, error=f"轮询超时（{timeout_seconds}s），task_id={task_id}")
    except Exception as e:
        return _result(False, error=str(e))


def ark_seedance_i2v(image_path=None, prompt="画中人物自然站立，轻微的身体动作，看向镜头微笑，真实自然",
                     model="doubao-seedance-1-0-lite-i2v-250428", duration=5,
                     resolution="720p", ratio="adaptive", api_key=None,
                     output_path=None, poll_interval=5, timeout_seconds=900):
    """火山方舟 Seedance 图生视频（字节系）：半身照 → 人物动起来的视频。
    用现有 ARK_API_KEY（方舟），无需新开账号；image 支持 base64 data URI 直传。"""
    import requests
    key = _key(api_key, "ARK_API_KEY")
    if not key:
        return _result(False, error="缺少火山方舟 API Key (ARK_API_KEY)")
    p = _resolve_upload(image_path)
    if not p:
        return _result(False, error=f"找不到图片文件: {image_path}")
    mime = "image/png" if str(p).lower().endswith(".png") else "image/jpeg"
    data_uri = "data:%s;base64,%s" % (mime, base64.b64encode(Path(p).read_bytes()).decode())
    base = os.environ.get("ARK_BASE", "https://ark.cn-beijing.volces.com/api/v3")
    text = prompt + (" --resolution %s" % resolution) + \
        (" --duration %d" % int(duration)) + (" --ratio %s" % ratio)
    try:
        r = requests.post(base + "/contents/generations/tasks",
                          headers={"Authorization": "Bearer " + key,
                                   "Content-Type": "application/json"},
                          json={"model": model, "content": [
                              {"type": "text", "text": text},
                              {"type": "image_url", "image_url": {"url": data_uri}},
                          ]}, timeout=120)
        if r.status_code != 200:
            return _result(False, error=f"HTTP {r.status_code}: {r.text[:400]}")
        d = r.json()
        task_id = (d.get("id") or (d.get("data") or {}).get("task_id"))
        if not task_id:
            return _result(False, error="方舟未返回任务ID: " + str(d)[:300])
        deadline = time.time() + timeout_seconds
        last = d
        while time.time() < deadline:
            time.sleep(poll_interval)
            pr = requests.get(base + "/contents/generations/tasks/" + str(task_id),
                              headers={"Authorization": "Bearer " + key}, timeout=30)
            if pr.status_code != 200:
                continue
            last = pr.json()
            status = str(last.get("status", "")).lower()
            if status == "succeeded":
                content = last.get("content") or {}
                vurl = content.get("video_url") or ""
                if not vurl:
                    return _result(False, error="任务成功但未返回视频地址: " + str(content)[:300])
                outp = Path(output_path) if output_path else \
                    (_outdir() / f"seedance_i2v_{task_id}.mp4")
                outp.parent.mkdir(parents=True, exist_ok=True)
                vr = requests.get(vurl, timeout=300, stream=True)
                with open(outp, "wb") as f:
                    for c in vr.iter_content(1024 * 256):
                        if c:
                            f.write(c)
                return _result(True, {"task_id": task_id, "video_url": vurl},
                               artifacts=[str(outp)])
            if status in ("failed", "cancelled", "canceled"):
                return _result(False, error=f"Seedance 任务失败: {last.get('error') or last}")
        return _result(False, error=f"轮询超时（{timeout_seconds}s），task_id={task_id}")
    except Exception as e:
        return _result(False, error=str(e))


def ark_seedance_t2v(prompt, model=None, duration=5, resolution="720p", ratio="9:16",
                     api_key=None, output_path=None, poll_interval=5, timeout_seconds=900):
    """火山方舟 Seedance 文生视频：只给画面描述就出一个 5 秒镜头（自动分镜逐镜合成用）。

    和 i2v 共用 ARK_API_KEY / 任务轮询接口，只是 content 里不放图片。
    模型可用 .env 的 ARK_T2V_MODEL 覆盖（以方舟控制台「开通管理」显示的 ID 为准）。
    """
    import requests
    key = _key(api_key, "ARK_API_KEY")
    if not key:
        return _result(False, error="缺少火山方舟 API Key (ARK_API_KEY)")
    mdl = (model or os.environ.get("ARK_T2V_MODEL")
           or "doubao-seedance-1-0-lite-t2v-250428")
    base = os.environ.get("ARK_BASE", "https://ark.cn-beijing.volces.com/api/v3")
    text = (prompt or "").strip()
    if not text:
        return _result(False, error="画面描述为空")
    text = text + (" --resolution %s" % resolution) + \
        (" --duration %d" % max(3, min(10, int(duration or 5)))) + (" --ratio %s" % ratio)
    # 模型兜底：lite 文生视频未开通时自动试 pro（两者都是方舟 Seedance，同一把 Key）
    cands = [mdl]
    if not (model or os.environ.get("ARK_T2V_MODEL")):
        cands.append("doubao-seedance-1-0-pro-250528")
    try:
        r, last_err = None, ""
        for _m in cands:
            r = requests.post(base + "/contents/generations/tasks",
                              headers={"Authorization": "Bearer " + key,
                                       "Content-Type": "application/json"},
                              json={"model": _m, "content": [{"type": "text", "text": text}]},
                              timeout=120)
            if r.status_code == 200:
                mdl = _m
                break
            last_err = f"HTTP {r.status_code}: {r.text[:300]}"
            low = (r.text or "").lower()
            if r.status_code == 404 or ("model" in low and ("not" in low or "invalid" in low
                                                          or "notfound" in low or "not found" in low)):
                continue
            return _result(False, error=last_err)
        if r is None or r.status_code != 200:
            return _result(False, error=last_err or "文生视频模型不可用")
        d = r.json()
        task_id = (d.get("id") or (d.get("data") or {}).get("task_id"))
        if not task_id:
            return _result(False, error="方舟未返回任务ID: " + str(d)[:300])
        deadline = time.time() + timeout_seconds
        last = d
        while time.time() < deadline:
            time.sleep(poll_interval)
            pr = requests.get(base + "/contents/generations/tasks/" + str(task_id),
                              headers={"Authorization": "Bearer " + key}, timeout=30)
            if pr.status_code != 200:
                continue
            last = pr.json()
            status = str(last.get("status", "")).lower()
            if status == "succeeded":
                content = last.get("content") or {}
                vurl = content.get("video_url") or ""
                if not vurl:
                    return _result(False, error="任务成功但未返回视频地址: " + str(content)[:300])
                outp = Path(output_path) if output_path else \
                    (_outdir() / f"seedance_t2v_{task_id}.mp4")
                outp.parent.mkdir(parents=True, exist_ok=True)
                vr = requests.get(vurl, timeout=300, stream=True)
                with open(outp, "wb") as f:
                    for c in vr.iter_content(1024 * 256):
                        if c:
                            f.write(c)
                return _result(True, {"task_id": task_id, "video_url": vurl, "model": mdl},
                               artifacts=[str(outp)])
            if status in ("failed", "cancelled", "canceled"):
                return _result(False, error=f"Seedance 任务失败: {last.get('error') or last}")
        return _result(False, error=f"轮询超时（{timeout_seconds}s），task_id={task_id}")
    except Exception as e:
        return _result(False, error=str(e))


def photo_talk_hybrid(image_path=None, audio_path=None,
                      prompt="画中人物自然站立，轻微的身体动作，看向镜头微笑，真实自然",
                      duration=5, resolution="720p", ratio="adaptive",
                      face_index=0, api_key=None, output_path=None,
                      timeout_seconds=900):
    """火山混合引擎（字节 Seedance 出片 + 可灵口型驱动）：
    ① Seedance 图生视频让照片动起来（方舟 ARK_API_KEY）
    ② 可灵识别人脸 + 配音驱动口型（KLING_API_KEY）
    两个 Key 现成，无需新开账号。"""
    r1 = ark_seedance_i2v(image_path=image_path, prompt=prompt, duration=duration,
                          resolution=resolution, ratio=ratio, api_key=api_key,
                          timeout_seconds=timeout_seconds)
    if not r1["ok"]:
        return r1
    video_url = r1["data"].get("video_url")
    if not video_url:
        return _result(False, error="Seedance 完成但未返回视频地址")
    key = _key(api_key, "KLING_API_KEY")
    ident = kling_identify_face(video_url=video_url, api_key=key)
    if not ident["ok"]:
        return _result(False, error=f"人脸识别失败: {ident.get('error')}",
                       data={"video_url": video_url})
    faces = ident["data"].get("faces", [])
    if not faces:
        return _result(False, error="未识别到人脸，请换一张清晰的正面半身照",
                       data={"video_url": video_url})
    idx = int(face_index) if int(face_index) < len(faces) else 0
    face = faces[idx]
    face_choose = {"face_id": face.get("face_id")} if face.get("face_id") else face
    ap = _resolve_upload(audio_path)
    if not ap:
        return _result(False, error=f"找不到配音音频: {audio_path}",
                       data={"video_url": video_url})
    # 音画时长对齐：配音自动匹配视频时长（全站强制规则）
    _fit = fit_audio_duration(ap, float(duration or 5))
    if _fit.get("ok") and _fit["data"].get("path"):
        ap = Path(_fit["data"]["path"])
    try:
        sound_b64 = audio_to_base64(ap)
    except Exception as e:
        return _result(False, error=f"音频编码失败: {e}", data={"video_url": video_url})
    r3 = kling_lip_sync(session_id=ident["data"]["session_id"],
                        face_choose=[face_choose], sound_file=sound_b64,
                        api_key=key, output_path=output_path,
                        timeout_seconds=timeout_seconds)
    if r3["ok"]:
        r3["data"]["i2v_task_id"] = r1["data"].get("task_id")
    return r3


def media_duration_s(path):
    """ffprobe 探测音/视频时长（秒），失败返回 0。支持本地路径与 http(s) URL。"""
    try:
        r = subprocess.run([ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, timeout=30)
        return float((r.stdout or "").strip() or 0)
    except Exception:
        return 0.0


def fit_audio_duration(audio_path, target_seconds, out_path=None, max_tempo=1.15):
    """音画时长对齐（全站出片强制规则：配音时长必须与视频时长一致）。

    2026-12-08 改：外贸配音要求「声音无杂音、画质不变」，禁止 2 倍速硬压
    （变速过大会明显变调、产生金属音）。新策略全部在本地 ffmpeg 完成，零 API 费用：
      音频 ≈ 视频        → 原样返回
      音频略长（≤15%）   → 最多 1.15 倍速轻推（听感无变化），再精确裁到目标时长
      音频明显长（>15%） → 只轻推到上限，多余部分尾部 0.35s 淡出后裁掉
      音频偏短           → 不减速（拖慢会发闷），尾部补静音对齐，画面照常走完
    输出统一 48kHz 立体声 AAC，避免采样率不一致带来的杂音。
    无法探测/文件缺失时原路径原样返回（mode=skip），绝不阻塞出片主链路。
    """
    p = Path(str(audio_path or ""))
    try:
        if not p.is_file():
            return _result(True, {"path": str(audio_path), "mode": "skip"})
        t = float(target_seconds or 0)
        if t <= 0.5:
            return _result(True, {"path": str(p), "mode": "skip"})
        a = media_duration_s(p)
        if a <= 0.3:
            return _result(True, {"path": str(p), "mode": "skip"})
        if abs(a - t) < 0.3:
            return _result(True, {"path": str(p), "src_s": round(a, 2),
                                  "target_s": round(t, 2), "mode": "as_is"})
        out = Path(out_path) if out_path else p.with_name(p.stem + "_fit.mp3")
        out.parent.mkdir(parents=True, exist_ok=True)
        if a > t:
            # 偏长：轻微加速（≤max_tempo），尾部淡出后精确裁到 t
            tempo = min(a / t, float(max_tempo or 1.15))
            fade_st = max(0.0, t - 0.35)
            chain = f"atempo={tempo:.4f},afade=t=out:st={fade_st:.2f}:d=0.35,apad"
            mode = "trim_fade" if a / t > float(max_tempo or 1.15) else "speed_up"
        else:
            # 偏短：不减速，尾部补静音到目标时长（听感自然、音色不变）
            chain = "apad"
            mode = "pad_silence"
        cmd = [ffmpeg_bin(), "-y", "-i", str(p), "-af", chain,
               "-t", f"{t:.3f}", "-ar", "48000", "-ac", "2",
               "-c:a", "libmp3lame", "-b:a", "192k", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if not out.is_file() or out.stat().st_size < 1024:
            return _result(True, {"path": str(p), "mode": "skip",
                                  "note": (r.stderr or "")[-160:]})
        real = media_duration_s(out)
        return _result(True, {"path": str(out), "src_s": round(a, 2),
                              "target_s": round(t, 2), "real_s": round(real, 2),
                              "mode": mode})
    except Exception as e:
        return _result(True, {"path": str(audio_path), "mode": "skip", "note": str(e)[:160]})


def audio_duration_ms(path):
    """用 ffprobe 探测音频时长（毫秒），供口型同步自动填 end_time。"""
    try:
        r = subprocess.run([ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                           capture_output=True, text=True, timeout=30)
        return int(round(float(r.stdout.strip()) * 1000))
    except Exception:
        return 0


def audio_to_base64(path):
    """把本地音频读成裸 base64（可灵 sound_file 接受 raw base64 audio）。"""
    p = Path(path)
    if not p.exists():
        return None
    try:
        return base64.b64encode(p.read_bytes()).decode("ascii")
    except Exception:
        return None


def lipsync_local(video_path, audio_path, output_path=None, model="wav2lip_gan",
                  face_padding="0 10 0 0", resize_factor=1, wav2lip_path=None):
    """本地 Wav2Lip 口型同步：只替换嘴唇区域，人物五官/身体/背景完全不动。
    这是最贴合'无声原视频只动嘴唇'需求的方案（需服务器装 Wav2Lip + CUDA）。"""
    vp, ap = Path(video_path), Path(audio_path)
    if not vp.exists():
        return _result(False, error=f"原视频不存在: {video_path}")
    if not ap.exists():
        return _result(False, error=f"配音音频不存在: {audio_path}")
    w2l = wav2lip_path or os.environ.get("WAV2LIP_PATH", "")
    ckpt = os.environ.get("WAV2LIP_CHECKPOINT", "")
    if not w2l:
        return _result(False, error="未配置 WAV2LIP_PATH（Wav2Lip 仓库路径）。"
                       "本地只动嘴唇方案需在服务器部署 Wav2Lip；否则请用云端可灵口型同步。")
    infer = Path(w2l) / "inference.py"
    if not infer.exists():
        return _result(False, error=f"Wav2Lip inference.py 不存在: {infer}")
    out = Path(output_path or (_outdir() / f"lipsync_local_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        cmd = [sys.executable, str(infer)]
        if ckpt:
            cmd += ["--checkpoint_path", ckpt]
        cmd += ["--face", str(vp), "--audio", str(ap), "--outfile", str(out),
                "--pads"] + [str(x) for x in str(face_padding).split()]
        cmd += ["--resize_factor", str(int(resize_factor))]
        if model == "wav2lip_gan":
            cmd += ["--wav2lip_gan"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if not out.exists() or out.stat().st_size == 0:
            return _result(False, error="Wav2Lip 执行失败: " + (r.stderr or r.stdout)[-600:])
        return _result(True, {"output": str(out), "size": out.stat().st_size,
                              "model": model}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def lipsync_smart(video_path=None, audio_path=None, video_url=None, audio_url=None,
                  mode="local", api_key=None, face_index=0, output_path=None, **kwargs):
    """智能口型同步统一入口。
    mode=local：本地 Wav2Lip，用 video_path+audio_path，五官背景不动（推荐无声原视频）。
    mode=cloud：可灵云端，用 video_url+audio_url/base64（视频需公网可访问 URL）。
    """
    if mode == "local":
        if not video_path or not audio_path:
            return _result(False, error="本地模式需要 video_path 和 audio_path")
        return lipsync_local(video_path, audio_path, output_path=output_path, **kwargs)
    if mode == "cloud":
        # 音频：优先 URL；否则本地转 base64，并自动算 end_time
        extra = {}
        if audio_url:
            extra["audio_url"] = audio_url
        elif audio_path and Path(audio_path).exists():
            b64 = audio_to_base64(audio_path)
            if not b64:
                return _result(False, error="音频 base64 读取失败")
            extra["sound_file"] = b64
            dur = audio_duration_ms(audio_path)
            if dur >= 2000:
                extra["sound_end_time"] = dur  # 可灵硬性要求
        else:
            return _result(False, error="云端模式需要 audio_url 或存在的 audio_path")
        if not video_url:
            return _result(False, error="云端模式视频必须是公网 video_url（可灵不接受本地路径）")
        return kling_lip_sync_full(video_url, extra.pop("audio_url", None),
                                   face_index=face_index, api_key=api_key,
                                   output_path=output_path, **extra)
    return _result(False, error="未知口型同步模式: " + str(mode))


# ==================== 3. 混剪（FFmpeg 本地）====================

def _ffprobe_meta(path):
    """ffprobe 探测媒体元数据：时长/宽高/帧率。视频图片通用，失败返回空 dict。"""
    p = Path(path)
    if not p.exists():
        return {}
    try:
        r = subprocess.run([ffprobe_bin(), "-v", "error", "-select_streams", "v:0",
                            "-show_entries",
                            "format=duration:stream=width,height,r_frame_rate,codec_name,codec_type",
                            "-of", "json", str(p)],
                           capture_output=True, text=True, timeout=30)
        data = json.loads(r.stdout or "{}")
        st = ((data.get("streams") or [{}])[0])
        dur = 0.0
        try:
            dur = float((data.get("format") or {}).get("duration") or 0)
        except Exception:
            pass
        if dur <= 0:
            try:
                dur = float(st.get("duration") or 0)
            except Exception:
                pass
        fps = 0.0
        try:
            num, den = (st.get("r_frame_rate") or "0/1").split("/")
            fps = float(num) / float(den or 1)
        except Exception:
            pass
        audio = False
        try:
            r2 = subprocess.run([ffprobe_bin(), "-v", "error", "-select_streams", "a",
                                 "-show_entries", "stream=codec_type", "-of", "json", str(p)],
                                capture_output=True, text=True, timeout=15)
            audio = any(s.get("codec_type") == "audio" for s in json.loads(r2.stdout or "{}").get("streams", []))
        except Exception:
            pass
        return {"duration": round(dur, 3), "width": int(st.get("width") or 0),
                "height": int(st.get("height") or 0), "fps": round(fps, 2),
                "has_audio": audio, "codec": st.get("codec_name", "")}
    except Exception:
        return {}


def _ffprobe_duration(path):
    """媒体时长（秒）。ffprobe 不可用时用 ffmpeg 解析兜底（部分环境只装了 ffmpeg）。"""
    d = float(_ffprobe_meta(path).get("duration") or 0)
    if d > 0:
        return d
    try:
        p = Path(path)
        if not p.exists():
            return 0.0
        fb = ffmpeg_bin()
        if fb == "ffmpeg":
            return 0.0
        r = subprocess.run([fb, "-hide_banner", "-i", str(p)],
                           capture_output=True, text=True, timeout=30)
        import re as _re
        m = _re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", r.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0


def _pick_encoder():
    """视频编码器选择：优先本机显卡（NVIDIA NVENC 硬件加速），无显卡自动回落 CPU。
    【算力约定】混剪/字幕/口型全部在本机计算：有 N 卡用 GPU（h264_nvenc，快 5-10 倍），
    没有就用 CPU（libx264）。检测失败一律回落 CPU，绝不中断任务。
    返回 (编码参数列表, "gpu"|"cpu")。"""
    try:
        r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=20)
        if "h264_nvenc" not in r.stdout:
            return (["-c:v", "libx264", "-preset", "medium", "-crf", "22"], "cpu")
        # 真实试编码 1 帧：驱动不兼容时 nvenc 会失败，回落 CPU
        probe = subprocess.run(
            [ffmpeg_bin(), "-hide_banner", "-v", "error", "-f", "lavfi",
             "-i", "color=black:s=256x256:d=0.1", "-c:v", "h264_nvenc",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=30)
        if probe.returncode == 0:
            return (["-c:v", "h264_nvenc", "-preset", "p4",
                     "-rc", "vbr", "-cq", "23"], "gpu")
    except Exception:
        pass
    return (["-c:v", "libx264", "-preset", "medium", "-crf", "22"], "cpu")


_ENCODER_CACHE = None  # 进程内缓存检测结果，避免每个任务重复探测


def _encoder():
    global _ENCODER_CACHE
    if _ENCODER_CACHE is None:
        _ENCODER_CACHE = _pick_encoder()
    return _ENCODER_CACHE


def _find_font():
    """找一个可用的字体（drawtext 烧字幕用），找不到返回 None。
    项目内置 Noto Sans CJK 优先，避免服务器只有 DejaVu 时中文/日文/韩文烧成方块。"""
    bundled = str(ROOT / "assets" / "fonts" / "DroidSansFallback.ttf")
    # 内置 Apache-2.0 中文字体，体积 3.3MB。某些 ffmpeg 构建无法打开含中文的字体路径，
    # 本地开发目录若带中文就先回落系统字体；线上 /www/OpenMontage 是纯 ASCII 路径。
    candidates = ([bundled] if str(bundled).isascii() else []) + [
        "C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/arial.ttf",
    ]
    for p in candidates:
        if Path(p).exists():
            return p
    return None


def _dt_escape(t):
    """drawtext 滤镜文本转义（\\ : , %）；单引号替换为弯引号避免滤镜语法冲突。"""
    return (str(t).replace("\\", "\\\\").replace(":", "\\:")
            .replace("'", "\u2019").replace(",", "\\,").replace("%", "\\%"))


def _ff_filter_path(p):
    """转义 filter/drawtext 参数里的文件路径。"""
    return str(p).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/arial.ttf",
]


def _split_subtitle_segments(text, total_sec):
    """把文案按句子切成字幕段，按每句字符数占比在总时长上分配时间轴。"""
    t = re.sub(r"\s+", " ", str(text or "").strip())
    if not t:
        return []
    # 中英文混排切句：。！？；.!?;
    parts = [p.strip() for p in re.split(r"(?<=[。！？；.!?;])\s*", t) if p.strip()]
    # 太长的句子再按逗号/顿号切半（字幕单行不宜过长，底部显示更清爽）
    segs = []
    for p in parts:
        if len(p) > 34:
            mid = re.split(r"(?<=[，,、])\s*", p)
            buf = ""
            for m in mid:
                if len(buf) + len(m) > 24 and buf:
                    segs.append(buf.strip()); buf = m
                else:
                    buf = (buf + m).strip()
            if buf:
                segs.append(buf)
        else:
            segs.append(p)
    if not segs:
        segs = [t]
    weights = [max(len(s), 1) for s in segs]
    total_w = sum(weights)
    out, t0 = [], 0.0
    for s, w in zip(segs, weights):
        d = total_sec * w / total_w
        out.append({"text": s, "start": t0, "dur": d})
        t0 += d
    # 末段收口到总时长
    if out:
        out[-1]["dur"] = max(0.5, total_sec - out[-1]["start"])
    return out


def ffmpeg_burn_subtitles(video_path, subtitle_text, output_path=None,
                          font_size=46, position="bottom", language="en",
                          audio_path=None):
    """把文案按句切分烧录为字幕。真实 FFmpeg drawtext。
    audio_path 传入配音音频时：字幕时间轴按【语音实际时长】对齐（说到哪句显示哪句，
    语音结束字幕即结束）；未传时按视频总时长分配（旧行为）。
    position: bottom 底部 / top 顶部。language 仅用于日志说明。"""
    vp = _resolve_upload(video_path) or Path(video_path)
    if not vp.exists():
        return _result(False, error=f"视频不存在: {video_path}")
    dur = _ffprobe_duration(vp)
    if dur <= 0:
        return _result(False, error="无法探测视频时长")
    font = _find_font()
    if not font:
        return _result(False, error="未找到可用字体文件，无法烧录字幕")
    # 字幕节奏跟语音走：探测配音音频实际时长，语音念完字幕就收尾
    align_dur = dur
    if audio_path:
        ap = _resolve_upload(audio_path) or Path(audio_path)
        if ap.exists():
            try:
                a_dur = _ffprobe_duration(ap)
                if a_dur and a_dur > 0.5:
                    align_dur = a_dur
            except Exception:
                pass
    segs = _split_subtitle_segments(subtitle_text, align_dur)
    if not segs:
        return _result(False, error="字幕文案为空")
    font_esc = _ff_filter_path(font)
    out = Path(output_path or (_outdir() / f"subtitled_{int(time.time())}_{vp.name}"))
    out.parent.mkdir(parents=True, exist_ok=True)
    fp = 20 if position == "bottom" else 60
    y_expr = f"h-th-{fp}" if position == "bottom" else str(fp)
    try:
        import tempfile
        enc_args, enc_kind = _encoder()   # 有 N 卡自动用显卡编码，没有走 CPU
        # 用 textfile + expansion=none 烧字幕：文案里的引号、逗号、百分号、中文
        # 都不再参与 filter 语法转义，彻底避免“滤镜报错→没字幕”和乱码方块。
        with tempfile.TemporaryDirectory(prefix="_subtitle_", dir=str(out.parent)) as td:
            td = Path(td)
            draws = []
            for i, s in enumerate(segs):
                txt_file = td / f"line_{i:04d}.txt"
                txt_file.write_text(str(s["text"]), encoding="utf-8")
                draws.append(
                    f"drawtext=fontfile='{font_esc}':textfile='{_ff_filter_path(txt_file)}'"
                    f":expansion=none:reload=0:fontsize={int(font_size)}:fontcolor=white"
                    f":borderw=2:bordercolor=black@0.85"
                    f":x=(w-text_w)/2:y={y_expr}"
                    f":enable='between(t,{s['start']:.2f},{s['start'] + s['dur']:.2f})'"
                )
            filter_text = ",".join(draws)
            cmd = [ffmpeg_bin(), "-y", "-i", str(vp),
                   "-vf", filter_text,
                   *enc_args, "-c:a", "copy", "-movflags", "+faststart", str(out)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            return _result(False, error="字幕烧录失败: " + (r.stderr or r.stdout)[-800:])
        return _result(True, {"output": str(out), "size": out.stat().st_size,
                              "segments": len(segs), "duration": round(dur, 2),
                              "encoder": enc_kind, "font": Path(font).name},
                       artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def ffmpeg_smart_montage(shots, output_path=None, bgm_path=None, voiceover_audio=None,
                         bgm_volume=0.35, target_resolution="1080x1920", fps=30,
                         max_duration=None, subtitles=True, subtitle_lang="en"):
    """智能混剪执行（真实 FFmpeg，镜头清单驱动）。
    shots: [{type:"video"|"image", path, start, duration, effect:"none|zoom_in|zoom_out", subtitle:"文本"}]
    自动完成：视频裁剪/排序/统一画幅、图片 Ken Burns 推近拉远、镜间淡入淡出、
    英文字幕烧录、BGM/口播混音，输出 9:16 1080P MP4。"""
    if not shots or not isinstance(shots, list):
        return _result(False, error="镜头清单为空，请先让 AI 生成混剪方案")
    # 环境自检：ffmpeg 找不到时第一时间给出明确原因（避免空错误让人摸不着头脑）
    fb = ffmpeg_bin()
    if fb == "ffmpeg":
        return _result(False, error="未找到 ffmpeg：本机运行请用 agent.py --ffmpeg 指定目录；"
                                    "服务器请确认 ffmpeg 已安装并在服务进程 PATH 中")
    res = str(target_resolution or "1080x1920").lower()
    try:
        W, H = [max(2, int(x)) for x in res.split("x")]
    except Exception:
        W, H = 1080, 1920
    fps = int(fps or 30)
    IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
    # ---- 校验 + 时长收敛（总长超限按比例压缩，单镜不少于 0.8s）----
    valid_shots, bad_paths = [], []
    for s in shots:
        p = Path(str(s.get("path", "")))
        if not p.exists():
            bad_paths.append(p.name)
            continue
        stype = "image" if p.suffix.lower() in IMG_EXT else "video"
        dur = float(s.get("duration") or 2.5)
        start = float(s.get("start") or 0)
        if stype == "video":
            real = _ffprobe_duration(p)
            if real <= 0:
                bad_paths.append(p.name)
                continue
            start = max(0.0, min(start, max(0.0, real - 0.5)))
            dur = max(0.5, min(dur, real - start))
        else:
            dur = max(1.2, min(dur, 6.0))
            start = 0.0
        valid_shots.append({"type": stype, "path": str(p), "start": round(start, 2),
                            "duration": round(dur, 2),
                            "effect": str(s.get("effect") or "none"),
                            "subtitle": str(s.get("subtitle") or "")})
    warnings = []
    if bad_paths:
        warnings.append("跳过无效/损坏素材: " + ", ".join(bad_paths))
    if not valid_shots:
        return _result(False, error="没有可用镜头素材" + ("；" + "; ".join(warnings) if warnings else ""))
    total = sum(s["duration"] for s in valid_shots)
    if max_duration and total > float(max_duration) + 0.01:
        k = float(max_duration) / total
        for s in valid_shots:
            s["duration"] = round(max(0.8, s["duration"] * k), 2)
        warnings.append(f"素材总长 {total:.1f}s 超过目标 {max_duration}s，已按比例压缩各镜头时长")
    total = sum(s["duration"] for s in valid_shots)

    out = Path(output_path or (_outdir() / f"smart_montage_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    font = _find_font() if subtitles else None
    if subtitles and not font:
        warnings.append("服务器未找到可用字体，本次成片未烧录字幕（不影响画面与声音）")

    # ---- 第一遍：逐镜渲染统一规格（1080x1920 / fps / H.264）----
    try:
        segs = []
        for i, s in enumerate(valid_shots):
            seg = _outdir() / f"_sm_{stamp}_{i}.mp4"
            dur, start = s["duration"], s["start"]
            vf = [f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1"]
            if s["type"] == "image":
                if s["effect"] in ("zoom_in", "zoom_out"):
                    frames = max(int(dur * fps), 2)
                    big_w, big_h = int(W * 1.45), int(H * 1.45)
                    if s["effect"] == "zoom_in":
                        z = f"min(zoom+{1.0/frames:.6f},1.45)"
                    else:
                        z = f"if(lte(on,1),1.45,max(1.0,zoom-{1.0/frames:.6f}))"
                    vf = [f"scale={big_w}:{big_h}:force_original_aspect_ratio=increase,crop={big_w}:{big_h},setsar=1",
                          f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                          f":d={frames}:s={W}x{H}:fps={fps}"]
                else:
                    seg_cmd = [ffmpeg_bin(), "-y", "-loop", "1", "-framerate", str(fps),
                               "-t", str(dur), "-i", s["path"]]
                    vf += [f"fps={fps}"]
            if s["type"] == "video":
                seg_cmd = [ffmpeg_bin(), "-y", "-ss", str(start), "-t", str(dur), "-i", s["path"]]
                vf += [f"fps={fps}"]
            else:
                seg_cmd = [ffmpeg_bin(), "-y", "-i", s["path"]]
            if dur > 0.6:
                vf += [f"fade=t=in:st=0:d=0.25,fade=t=out:st={max(0, dur - 0.25):.2f}:d=0.25"]
            seg_cmd += ["-vf", ",".join(vf), "-c:v", "libx264", "-preset", "fast",
                        "-crf", "20", "-pix_fmt", "yuv420p", "-an", str(seg)]
            r = subprocess.run(seg_cmd, capture_output=True, text=True, timeout=600)
            if not seg.exists() or seg.stat().st_size == 0:
                diag = f"rc={r.returncode} stderr={(r.stderr or '')[-500:]} stdout={(r.stdout or '')[-200:]}"
                return _result(False, error=f"镜头{i+1}渲染失败: {diag} | cmd={seg_cmd[:8]}")
            segs.append(seg)

        # ---- 拼接 ----
        list_file = _outdir() / f"_sm_list_{stamp}.txt"
        list_file.write_text("".join(f"file '{f.as_posix()}'\n" for f in segs), encoding="utf-8")
        merged = _outdir() / f"_sm_merged_{stamp}.mp4"
        subprocess.run([ffmpeg_bin(), "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
                        "-c", "copy", str(merged)], capture_output=True, timeout=900)
        list_file.unlink(missing_ok=True)
        if not merged.exists() or merged.stat().st_size == 0:
            return _result(False, error="镜头拼接失败")

        # ---- 字幕烧录（drawtext 按时间区间显示）----
        t0 = 0.0
        draws = []
        font_esc = font.replace("\\", "/").replace(":", "\\:") if font else None
        for s in valid_shots:
            txt = (s.get("subtitle") or "").strip()
            if txt and font_esc:
                t1 = min(t0 + s["duration"], total)
                draws.append(
                    f"drawtext=fontfile='{font_esc}':text='{_dt_escape(txt)}'"
                    f":fontsize={max(28, W // 24)}:fontcolor=white:box=1:boxcolor=black@0.45"
                    f":boxborderw=14:x=(w-text_w)/2:y=h-text_h-h/9"
                    f":enable='between(t,{t0:.2f},{t1:.2f})'")
            t0 += s["duration"]

        # ---- 最终合成：字幕 + BGM/口播混音 ----
        # 音画时长对齐：口播配音自动匹配成片总时长（全站强制规则）
        if voiceover_audio and total > 1.0:
            _fr = fit_audio_duration(voiceover_audio, total)
            if _fr.get("ok") and _fr["data"].get("path"):
                voiceover_audio = _fr["data"]["path"]
        cmd = [ffmpeg_bin(), "-y", "-i", str(merged)]
        has_vo = voiceover_audio and Path(voiceover_audio).exists()
        has_bgm = bgm_path and Path(bgm_path).exists()
        if has_vo and has_bgm:
            cmd += ["-i", str(voiceover_audio), "-stream_loop", "-1", "-i", str(bgm_path),
                    "-filter_complex",
                    f"[1:a]aformat=sample_rates=44100:channel_layouts=stereo[vo];"
                    f"[2:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                    f"volume={max(0.05, min(float(bgm_volume), 1.0))}[bg];"
                    f"[vo][bg]amix=inputs=2:duration=first:dropout_transition=2[aout]",
                    "-map", "0:v:0", "-map", "[aout]"]
        elif has_vo:
            cmd += ["-i", str(voiceover_audio), "-map", "0:v:0", "-map", "1:a:0"]
        elif has_bgm:
            fade_st = max(0.0, total - 1.0)
            cmd += ["-stream_loop", "-1", "-i", str(bgm_path),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-af", f"volume={max(0.05, min(float(bgm_volume), 1.0))},afade=t=out:st={fade_st:.2f}:d=1"]
        else:
            cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                    "-map", "0:v:0", "-map", "1:a:0"]
        if draws:
            cmd += ["-vf", ",".join(draws)]
        enc_args, enc_kind = _encoder()   # 混剪合成同样：有显卡用显卡，没有用 CPU
        cmd += ["-shortest", *enc_args,
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        for f in segs + [merged]:
            f.unlink(missing_ok=True)
        if not out.exists() or out.stat().st_size == 0:
            return _result(False, error="智能混剪最终合成失败: " + (r.stderr or "")[-400:])
        real_dur = _ffprobe_duration(out)
        return _result(True, {
            "output": str(out), "size": out.stat().st_size,
            "shots": len(valid_shots), "duration": round(real_dur, 2),
            "resolution": f"{W}x{H}", "subtitles": len(draws),
            "bgm": bool(has_bgm), "voiceover": bool(has_vo),
            "warnings": warnings,
        }, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def ffmpeg_stitch(video_paths, output_path=None, transition="none", transition_duration=0.5,
                  target_resolution=None, target_fps=None, auto_normalize=True):
    """拼接多段视频。transition: none/fade。"""
    paths = [Path(p) for p in video_paths if Path(p).exists()]
    if len(paths) < 2:
        return _result(False, error="至少需要 2 个有效视频路径")
    out = Path(output_path or (_outdir() / f"stitch_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        if transition == "none" or len(paths) < 2:
            # concat demuxer（需同编码；auto_normalize 时先统一转码）
            norm_files = []
            for i, p in enumerate(paths):
                if auto_normalize:
                    np = _outdir() / f"_norm_{int(time.time())}_{i}.mp4"
                    cmd = [ffmpeg_bin(), "-y", "-i", str(p)]
                    if target_resolution:
                        cmd += ["-vf", f"scale={target_resolution.replace('x', ':')}:force_original_aspect_ratio=decrease,pad={target_resolution.replace('x', ':')}:(ow-iw)/2:(oh-ih)/2"]
                    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(np)]
                    subprocess.run(cmd, capture_output=True, timeout=600)
                    norm_files.append(np)
                else:
                    norm_files.append(p)
            list_file = _outdir() / f"_concat_{int(time.time())}.txt"
            list_file.write_text("".join(f"file '{f.as_posix()}'\n" for f in norm_files), encoding="utf-8")
            subprocess.run([ffmpeg_bin(), "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
                            "-c", "copy", str(out)], capture_output=True, timeout=900)
            list_file.unlink(missing_ok=True)
        else:
            # xfade 淡入淡出
            inputs = []
            for p in paths:
                inputs += ["-i", str(p)]
            n = len(paths)
            filters = []
            labels = [f"[{i}:v]" for i in range(n)]
            cur = labels[0]
            offset = 0.0
            for i in range(1, n):
                dur = _ffprobe_duration(paths[i - 1])
                offset += max(0, dur - transition_duration)
                outlabel = f"v{i}"
                filters.append(f"{cur}[{i}:v]xfade=transition=fade:duration={transition_duration}:offset={offset:.3f}[{outlabel}]")
                cur = f"[{outlabel}]"
            cmd = [ffmpeg_bin(), "-y"] + inputs + ["-filter_complex", ";".join(filters),
                   "-map", cur, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)]
            subprocess.run(cmd, capture_output=True, timeout=1200)
        if not out.exists() or out.stat().st_size == 0:
            return _result(False, error="FFmpeg 拼接失败，输出为空")
        return _result(True, {"output": str(out), "size": out.stat().st_size,
                              "segments": len(paths)}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def ffmpeg_trim(video_path, start, duration=None, end=None, output_path=None,
                audio_path=None, replace_audio=False):
    """裁剪片段；可替换音频。"""
    p = Path(video_path)
    if not p.exists():
        return _result(False, error=f"视频不存在: {video_path}")
    out = Path(output_path or (_outdir() / f"trim_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        cmd = [ffmpeg_bin(), "-y", "-ss", str(start), "-i", str(p)]
        if duration is not None:
            cmd += ["-t", str(duration)]
        elif end is not None:
            cmd += ["-to", str(end)]
        if replace_audio and audio_path and Path(audio_path).exists():
            cmd += ["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest"]
        else:
            cmd += ["-c", "copy"]
        cmd.append(str(out))
        subprocess.run(cmd, capture_output=True, timeout=900)
        if not out.exists() or out.stat().st_size == 0:
            return _result(False, error="裁剪失败，输出为空")
        return _result(True, {"output": str(out), "size": out.stat().st_size}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def _read_roots():
    """允许读取的根：本人 4 个目录 + 项目旧目录（兼容历史文件）。"""
    roots = []
    try:
        import user_ctx as U
        for d in U.all_dirs():
            try:
                r = d.resolve()
                if r not in roots:
                    roots.append(r)
            except Exception:
                continue
    except Exception:
        pass
    for d in (ROOT / "uploads", OUT_DIR):
        try:
            r = d.resolve()
            if r not in roots:
                roots.append(r)
        except Exception:
            continue
    return roots


def _write_roots():
    """允许写入的根：只允许本人 4 个目录（不允许写到系统/别人目录）。"""
    roots = []
    try:
        import user_ctx as U
        for d in U.all_dirs():
            try:
                r = d.resolve()
                if r not in roots:
                    roots.append(r)
            except Exception:
                continue
    except Exception:
        pass
    return roots


def _safe_output(output_path):
    """用户传入的输出路径必须落在本人目录内；不合规就丢弃，改用默认输出目录。

    不加这道校验，任何人调 /ctl/cap/run 时塞个 output_path 就能写到任意路径
    （例如覆盖别人作品、写系统文件），是严重越权写漏洞。
    """
    if not output_path:
        return None
    try:
        rp = Path(str(output_path)).resolve()
    except Exception:
        return None
    roots = _write_roots()
    if not roots:
        return None
    for r in roots:
        try:
            rp.relative_to(r)
            return str(rp)
        except ValueError:
            continue
    return None


def _resolve_upload(name):
    """把 /files 文件名（或裸文件名）解析为服务器实际路径。

    查找顺序：本人视频上传目录 → 图片上传目录 → 本人输出目录 → 模糊匹配（取最新）。
    绝对路径必须落在本人目录内，否则只按文件名查，防止读别人账号的文件。
    """
    import glob as _glob
    p = Path(str(name or ""))
    roots = _read_roots()
    if p.is_file():
        try:
            rp = p.resolve()
        except Exception:
            rp = None
        if rp is not None:
            for r in roots:
                try:
                    rp.relative_to(r)
                    return p
                except ValueError:
                    continue
        # 不在允许目录内 → 不当绝对路径处理，继续按文件名找
    folders = []
    try:
        import user_ctx as U
        folders = [U.upload_dir("video"), U.upload_dir("image"), U.out_dir("video"), U.out_dir("image")]
    except Exception:
        folders = []
    folders += [ROOT / "uploads", _outdir()]
    base = Path(str(name or "")).name
    if not base:            # 空名不能往下走，否则 folder/"" 会命中目录本身
        return None
    for folder in folders:
        if not folder.exists():
            continue
        exact = folder / base
        if exact.is_file():
            return exact
    for folder in folders:
        if not folder.exists():
            continue
        try:
            cands = [f for f in folder.glob("*" + _glob.escape(base)) if f.is_file()]
        except Exception:
            cands = []
        if cands:
            return max(cands, key=lambda f: f.stat().st_mtime)
    return None


def ffmpeg_replace_audio(video_path, audio_path, output_path=None, mix_original=0.0):
    """视频配音合成（模式二·不对口型）：把配音音频合进视频，画面完全不动，零 API 费用。
    视频流直接 copy 不重编码（画质、码率、帧率一律不变，秒级完成）；音频换成配音。
    mix_original>0 时保留原声按该音量混入（如 0.3=原声 30%），要求原视频有音轨。

    2026-12-08 音画时长硬锁：输出时长【永远等于原视频时长】。
      - 配音偏短 → apad 补静音，画面照常走完（末尾安静，不难听）
      - 配音偏长 → 尾部淡出后裁掉，绝不允许「画面没了还有声音」
      - 音频统一 48kHz 立体声 AAC 192k，避免采样率/声道不一致产生的杂音爆音
    """
    vp = _resolve_upload(video_path)
    ap = _resolve_upload(audio_path)
    if not vp:
        return _result(False, error=f"视频不存在: {video_path}")
    if not ap:
        return _result(False, error=f"配音音频不存在: {audio_path}")
    vdur = media_duration_s(vp)
    out = Path(output_path or (_outdir() / f"dubbed_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    # -t 锁死输出总时长；apad 保证音频不足时补静音而不是让容器提前结束
    _targs = ["-af", f"apad,afade=t=out:st={max(0.0, vdur - 0.3):.2f}:d=0.3",
              "-ar", "48000", "-ac", "2"] if vdur > 0.5 else []
    _tlimit = ["-t", f"{vdur:.3f}"] if vdur > 0.5 else []
    try:
        base = [ffmpeg_bin(), "-y", "-i", str(vp), "-i", str(ap),
                "-map", "0:v:0", "-map", "1:a:0"]
        try:
            mixv = float(mix_original or 0)
        except Exception:
            mixv = 0.0
        _af = _targs
        if mixv > 0:
            # -af 与 -filter_complex 不能共存：混原声时把补静音/淡出并入滤镜图
            base += ["-filter_complex",
                     f"[1:a]volume=1.0[vo];[0:a]volume={mixv}[ao];"
                     "[ao][vo]amix=inputs=2:duration=first:dropout_transition=0,"
                     f"apad,afade=t=out:st={max(0.0, vdur - 0.3):.2f}:d=0.3[aout]",
                     "-map", "[aout]"]
            _af = ["-ar", "48000", "-ac", "2"] if vdur > 0.5 else []
        cmd = base + ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k"] + _af + _tlimit + [str(out)]
        r = subprocess.run(cmd, capture_output=True, timeout=900)
        if (not out.exists() or out.stat().st_size == 0) and mixv > 0:
            # 原视频没有音轨等混音失败 → 自动回退为直接替换配音，保证出片
            base = [ffmpeg_bin(), "-y", "-i", str(vp), "-i", str(ap),
                    "-map", "0:v:0", "-map", "1:a:0"]
            cmd = base + ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k"] + _targs + _tlimit + [str(out)]
            r = subprocess.run(cmd, capture_output=True, timeout=900)
        if not out.exists() or out.stat().st_size == 0:
            # 编码不兼容（如某些 webm/mkv）→ 回退重编码（仅此例外会动画质）
            base = [ffmpeg_bin(), "-y", "-i", str(vp), "-i", str(ap),
                    "-map", "0:v:0", "-map", "1:a:0"]
            cmd = base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                          "-c:a", "aac", "-b:a", "192k"] + _targs + _tlimit + [str(out)]
            r = subprocess.run(cmd, capture_output=True, timeout=1800)
        if not out.exists() or out.stat().st_size == 0:
            err = r.stderr.decode("utf-8", "ignore")[-200:] if r.stderr else "输出为空"
            return _result(False, error="配音合成失败：" + err)
        real = media_duration_s(out)
        return _result(True, {"output": str(out), "size": out.stat().st_size,
                              "video_s": round(vdur, 2), "real_s": round(real, 2),
                              "locked": bool(vdur > 0.5)}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def ffmpeg_bgm_montage(video_paths, audio_path, output_path=None, beat_interval=2.0,
                       target_resolution="1080x1920", segment_duration=None):
    """BGM 卡点混剪：按节拍间隔切换素材片段，拼接后叠加 BGM。"""
    paths = [Path(p) for p in video_paths if Path(p).exists()]
    if not paths:
        return _result(False, error="没有有效视频路径")
    bgm = Path(audio_path)
    if not bgm.exists():
        return _result(False, error=f"BGM 文件不存在: {audio_path}")
    out = Path(output_path or (_outdir() / f"bgm_montage_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    seg = float(segment_duration or beat_interval)
    try:
        # 每段截取 seg 秒并统一分辨率/帧率
        w, h = target_resolution.lower().split("x")
        segs = []
        for i, p in enumerate(paths):
            sp = _outdir() / f"_seg_{int(time.time())}_{i}.mp4"
            subprocess.run([ffmpeg_bin(), "-y", "-t", str(seg), "-i", str(p),
                            "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", "-an", str(sp)],
                           capture_output=True, timeout=300)
            segs.append(sp)
        list_file = _outdir() / f"_montage_{int(time.time())}.txt"
        list_file.write_text("".join(f"file '{f.as_posix()}'\n" for f in segs), encoding="utf-8")
        merged = _outdir() / f"_merged_{int(time.time())}.mp4"
        subprocess.run([ffmpeg_bin(), "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
                        "-c", "copy", str(merged)], capture_output=True, timeout=900)
        # 叠加 BGM，循环对齐视频长度
        subprocess.run([ffmpeg_bin(), "-y", "-i", str(merged), "-stream_loop", "-1", "-i", str(bgm),
                        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
                        "-shortest", str(out)], capture_output=True, timeout=900)
        list_file.unlink(missing_ok=True)
        if not out.exists() or out.stat().st_size == 0:
            return _result(False, error="BGM 混剪失败，输出为空")
        return _result(True, {"output": str(out), "size": out.stat().st_size,
                              "segments": len(paths), "beat_interval": seg}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def ffmpeg_pip(main_video, overlay_video, output_path=None, position="topright",
               scale=0.3, margin=20, opacity=1.0, audio_from="main", target_resolution=None):
    """画中画：把 overlay 视频缩小叠到 main 视频上。
    position: topright/topleft/bottomright/bottomleft/center；scale: 叠加层占主画面的宽度比例。"""
    mv, ov = Path(main_video), Path(overlay_video)
    if not mv.exists():
        return _result(False, error=f"主视频不存在: {main_video}")
    if not ov.exists():
        return _result(False, error=f"叠加视频不存在: {overlay_video}")
    out = Path(output_path or (_outdir() / f"pip_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    m = int(margin)
    pos_map = {
        "topright": f"W-w-{m}:{m}", "topleft": f"{m}:{m}",
        "bottomright": f"W-w-{m}:H-h-{m}", "bottomleft": f"{m}:H-h-{m}",
        "center": "(W-w)/2:(H-h)/2",
    }
    xy = pos_map.get(position, pos_map["topright"])
    try:
        # 叠加层按宽度比例缩放；透明度用 colorchannelmixer
        ov_filter = f"[1:v]scale=trunc(iw*{scale}/2)*2:-2"
        if float(opacity) < 1.0:
            ov_filter += f",format=rgba,colorchannelmixer=aa={float(opacity)}"
        ov_filter += "[ov]"
        fc = f"{ov_filter};[0:v][ov]overlay={xy}:shortest=1[outv]"
        cmd = [ffmpeg_bin(), "-y", "-i", str(mv), "-i", str(ov),
               "-filter_complex", fc, "-map", "[outv]"]
        if audio_from == "main":
            cmd += ["-map", "0:a?", "-c:a", "aac"]
        elif audio_from == "overlay":
            cmd += ["-map", "1:a?", "-c:a", "aac"]
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if not out.exists() or out.stat().st_size == 0:
            return _result(False, error="画中画合成失败: " + (r.stderr or "")[-600:])
        return _result(True, {"output": str(out), "size": out.stat().st_size,
                              "position": position, "scale": scale}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


def ffmpeg_remove_silence(video_path, output_path=None, threshold="-30dB", min_silence=0.5):
    """去掉静音片段。"""
    p = Path(video_path)
    if not p.exists():
        return _result(False, error=f"视频不存在: {video_path}")
    out = Path(output_path or (_outdir() / f"nosilence_{int(time.time())}.mp4"))
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        cmd = [ffmpeg_bin(), "-y", "-i", str(p), "-af",
               f"silenceremove=start_periods=1:start_duration={min_silence}:start_threshold={threshold}:detection=peak",
               "-c:v", "copy", str(out)]
        subprocess.run(cmd, capture_output=True, timeout=900)
        if not out.exists() or out.stat().st_size == 0:
            return _result(False, error="去静音失败")
        return _result(True, {"output": str(out), "size": out.stat().st_size}, artifacts=[str(out)])
    except Exception as e:
        return _result(False, error=str(e))


# ==================== 能力路由表 ====================
CAPABILITIES = {
    "voice_catalog": {"name": "配音员目录（音色+语言）", "cat": "AI配音员", "fn": voice_catalog,
        "fields": ["provider", "api_key"]},
    "speak": {"name": "多语言配音（选音色/克隆音色）", "cat": "AI配音员", "fn": speak,
        "fields": ["text", "voice_id", "language", "provider", "speed", "stability", "similarity_boost", "reference_id", "api_key"]},
    "eleven_list_voices": {"name": "列出 ElevenLabs 声音", "cat": "声音克隆", "fn": eleven_list_voices,
        "fields": ["api_key"]},
    "eleven_clone_voice": {"name": "创建克隆声音（上传样本）", "cat": "声音克隆", "fn": eleven_clone_voice,
        "fields": ["name", "audio_paths", "api_key", "remove_bg", "description"]},
    "eleven_tts": {"name": "ElevenLabs 语音合成", "cat": "声音克隆", "fn": eleven_tts,
        "fields": ["text", "voice_id", "api_key", "model_id", "output_format", "stability", "similarity_boost", "speed", "language"]},
    "fish_list_models": {"name": "列出 Fish Audio 声音模型", "cat": "声音克隆", "fn": fish_list_models,
        "fields": ["api_key"]},
    "fish_tts": {"name": "Fish Audio 语音合成", "cat": "声音克隆", "fn": fish_tts,
        "fields": ["text", "api_key", "model", "reference_id", "format", "mp3_bitrate"]},
    "kling_identify_face": {"name": "识别视频人脸（口型同步第1步）", "cat": "口型同步", "fn": kling_identify_face,
        "fields": ["video_url", "video_id", "api_key"]},
    "kling_lip_sync": {"name": "可灵口型同步（第2步）", "cat": "口型同步", "fn": kling_lip_sync,
        "fields": ["session_id", "face_choose", "audio_url", "sound_file", "api_key", "sound_start_time", "sound_end_time", "sound_insert_time"]},
    "kling_lip_sync_full": {"name": "口型同步一键（推荐）", "cat": "口型同步", "fn": kling_lip_sync_full,
        "fields": ["video_url", "audio_url", "face_index", "api_key", "output_path"]},
    "kling_image2video": {"name": "可灵图生视频（半身照动起来）", "cat": "图片做视频", "fn": kling_image2video,
        "fields": ["image_path", "image_url", "prompt", "model_name", "duration", "mode", "aspect_ratio", "api_key", "output_path"]},
    "kling_photo_talk": {"name": "照片说话一步到位（图生视频+配音驱动口型）", "cat": "图片做视频", "fn": kling_photo_talk,
        "fields": ["image_path", "image_url", "audio_path", "prompt", "model_name", "duration", "mode", "aspect_ratio", "face_index", "api_key", "output_path"]},
    "photo_matting": {"name": "自动抠图换背景（人物前景完整保留）", "cat": "图片做视频", "fn": photo_matting,
        "fields": ["image_path", "background", "bg_image_path", "output_path"]},
    "wan_text2video": {"name": "万相文生视频（第三备份）", "cat": "图片做视频", "fn": wan_text2video,
        "fields": ["prompt", "duration", "resolution", "ratio", "api_key", "output_path"]},
    "wan_photo_talk": {"name": "照片说话·阿里万相备用（Wan2.2-s2v 一步出片）", "cat": "图片做视频", "fn": wan_photo_talk,
        "fields": ["image_path", "audio_path", "resolution", "api_key", "output_path"]},
    "photo_talk_hybrid": {"name": "照片说话·火山混合（Seedance 出片+可灵口型）", "cat": "图片做视频", "fn": photo_talk_hybrid,
        "fields": ["image_path", "audio_path", "prompt", "duration", "resolution", "ratio", "face_index", "api_key", "output_path"]},
    "kling_text2video": {"name": "可灵文生视频（备用出画面）", "cat": "图片做视频", "fn": kling_text2video,
        "fields": ["prompt", "model_name", "duration", "mode", "aspect_ratio", "cfg_scale", "negative_prompt", "api_key", "output_path"]},
    "ark_seedance_i2v": {"name": "方舟 Seedance 图生视频（首帧驱动）", "cat": "图片做视频", "fn": ark_seedance_i2v,
        "fields": ["image_path", "prompt", "model", "duration", "resolution", "ratio", "api_key", "output_path"]},
    "ark_seedance_t2v": {"name": "方舟 Seedance 文生视频（一句话出镜头）", "cat": "图片做视频", "fn": ark_seedance_t2v,
        "fields": ["prompt", "model", "duration", "resolution", "ratio", "api_key", "output_path"]},
    "lipsync_smart": {"name": "智能口型同步（本地/云端）", "cat": "口型同步", "fn": lipsync_smart,
        "fields": ["mode", "video_path", "audio_path", "video_url", "audio_url", "face_index", "api_key", "model", "face_padding"]},
    "lipsync_local": {"name": "本地Wav2Lip（只动嘴唇·五官背景不变）", "cat": "口型同步", "fn": lipsync_local,
        "fields": ["video_path", "audio_path", "model", "face_padding", "resize_factor"]},
    "audio_duration_ms": {"name": "探测音频时长(ms)", "cat": "口型同步", "fn": audio_duration_ms,
        "fields": ["path"]},
    "ffmpeg_replace_audio": {"name": "视频配音合成(不对口型·零API费)", "cat": "口型同步", "fn": ffmpeg_replace_audio,
        "fields": ["video_path", "audio_path", "mix_original"]},
    "ffmpeg_pip": {"name": "画中画", "cat": "混剪", "fn": ffmpeg_pip,
        "fields": ["main_video", "overlay_video", "position", "scale", "margin", "opacity", "audio_from"]},
    "ffmpeg_stitch": {"name": "视频拼接（无缝衔接）", "cat": "混剪", "fn": ffmpeg_stitch,
        "fields": ["video_paths", "transition", "transition_duration", "target_resolution"]},
    "ffmpeg_trim": {"name": "视频裁剪/换音", "cat": "混剪", "fn": ffmpeg_trim,
        "fields": ["video_path", "start", "duration", "end", "audio_path", "replace_audio"]},
    "ffmpeg_bgm_montage": {"name": "BGM 卡点混剪", "cat": "混剪", "fn": ffmpeg_bgm_montage,
        "fields": ["video_paths", "audio_path", "beat_interval", "target_resolution"]},
    "ffmpeg_smart_montage": {"name": "AI智能混剪（镜头清单+图片动效+字幕+BGM）", "cat": "混剪", "fn": ffmpeg_smart_montage,
        "fields": ["shots", "bgm_path", "voiceover_audio", "bgm_volume", "target_resolution", "fps", "max_duration", "subtitles", "subtitle_lang"]},
    "ffmpeg_burn_subtitles": {"name": "烧录字幕（按句切分自动配时间轴）", "cat": "字幕", "fn": ffmpeg_burn_subtitles,
        "fields": ["video_path", "subtitle_text", "font_size", "position", "language"]},
    "ffmpeg_remove_silence": {"name": "去除静音", "cat": "混剪", "fn": ffmpeg_remove_silence,
        "fields": ["video_path", "threshold", "min_silence"]},
}


def call(capability, params, **legacy_kw):
    """统一调用入口。

    legacy_kw: 兼容早期「本地 agent 算力路由」遗留的 wait_s/timeout 等参数，
    能力本身已在 ffmpeg subprocess 内部控制超时，这里安全忽略，
    避免线上 app.py 与 direct_api.py 版本不同步时抛 TypeError 打断整条流水线。
    """
    cap = CAPABILITIES.get(capability)
    if not cap:
        return _result(False, error=f"未知能力: {capability}")
    fn = cap["fn"]
    # 只传函数接受的参数
    import inspect
    sig = inspect.signature(fn)
    accepted = {}
    for k, v in (params or {}).items():
        if k == "output_path":
            # 输出路径只允许落在本人目录内，避免越权写任意文件
            if k in sig.parameters:
                accepted[k] = _safe_output(v)
            continue
        if k in sig.parameters:
            accepted[k] = v
        elif k == "api_key":
            accepted[k] = v
    try:
        return fn(**accepted)
    except Exception as e:
        return _result(False, error=f"调用异常: {e}")


if __name__ == "__main__":
    # CLI: python direct_api.py list | call <capability> <params.json>
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "用法: direct_api.py list | call <cap> <json>"}, ensure_ascii=False))
    elif sys.argv[1] == "list":
        out = {k: {"name": v["name"], "cat": v["cat"], "fields": v["fields"]}
               for k, v in CAPABILITIES.items()}
        print(json.dumps({"ok": True, "capabilities": out}, ensure_ascii=False))
    elif sys.argv[1] == "call" and len(sys.argv) >= 4:
        try:
            params = json.loads(sys.argv[3])
        except Exception:
            params = {}
        print(json.dumps(call(sys.argv[2], params), ensure_ascii=False, default=str))
    else:
        print(json.dumps({"ok": False, "error": "参数错误"}, ensure_ascii=False))
