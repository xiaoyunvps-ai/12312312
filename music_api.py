# -*- coding: utf-8 -*-
"""BGM 音乐服务：AI 生成 + 外部 API 对接 + 链接直取。

三个通道（都不需要改代码，只配服务器环境变量）：
  1) MiniMax 官方音乐生成：MINIMAX_API_KEY（+ 可选 MINIMAX_GROUP_ID）
  2) 任意兼容中转／自建音乐 API：MUSIC_API_URL + MUSIC_API_KEY（+ 可选 MUSIC_MODEL）
  3) 粘贴音频直链：任何音乐 API 生成的 mp3 链接，直接下载落盘使用

所有 Key 只在服务端读环境变量，前端永远拿不到，也不会回显。
"""
import base64
import binascii
import os
import re
import time
import uuid
from pathlib import Path

import requests

DEFAULT_URL = "https://api.minimaxi.com/v1/music_generation"
DEFAULT_MODEL = "music-1.5"
MAX_BYTES = 40 * 1024 * 1024          # 单曲上限 40MB，防止拉到大文件
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}

# 情绪/风格 → 英文提示词（写给模型看的，比中文更稳）
MOODS = {
    "温暖治愈": "warm acoustic guitar, soft piano, gentle strings pad, cozy and heartfelt, slow tempo, 70 bpm",
    "轻快活力": "upbeat bright plucks, light percussion, claps, cheerful and energetic, 120 bpm",
    "高级质感": "minimal cinematic, deep sub bass, subtle strings, elegant premium brand feel, 90 bpm",
    "科技未来": "modern electronic, synth arpeggio, clean pulse, futuristic and precise, 110 bpm",
    "国风东方": "Chinese traditional instruments, guzheng, bamboo flute, oriental elegant, 80 bpm",
    "商务大气": "corporate uplifting, confident strings, clean piano, positive and steady, 100 bpm",
    "电商带货": "playful punchy beat, catchy hook, retail promo energy, lively, 125 bpm",
    "纯氛围铺底": "ambient pad only, no drums, subtle texture, soft background underscore, 60 bpm",
}
MOOD_KEYS = list(MOODS.keys())

STYLE_TAIL = ("instrumental, no vocals, no lyrics, no spoken word, "
              "clean mix, loop-friendly, suitable as short video background music")


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def providers() -> list:
    """前端展示用：哪些通道已经配好。不回显任何 Key。"""
    minimax = bool(_env("MINIMAX_API_KEY"))
    custom = bool(_env("MUSIC_API_URL") and (_env("MUSIC_API_KEY") or _env("MINIMAX_API_KEY")))
    return [
        {"id": "minimax", "name": "MiniMax 音乐生成", "kind": "generate",
         "ready": minimax, "hint": "" if minimax else "服务器未配置 MINIMAX_API_KEY"},
        {"id": "custom", "name": "自定义音乐 API", "kind": "generate",
         "ready": custom, "hint": "" if custom else "服务器未配置 MUSIC_API_URL / MUSIC_API_KEY"},
        {"id": "url", "name": "音频直链下载", "kind": "link",
         "ready": True, "hint": ""},
    ]


def has_generate() -> bool:
    return bool(_env("MINIMAX_API_KEY") or (_env("MUSIC_API_URL") and _env("MUSIC_API_KEY")))


def build_prompt(mood: str, extra: str = "", duration: int = 30) -> str:
    m = MOODS.get(mood) or MOODS.get("温暖治愈")
    p = f"{m}. {STYLE_TAIL}."
    if duration and duration > 0:
        p += f" Target length about {int(duration)} seconds, keep it even and loopable."
    if (extra or "").strip():
        p += f" Extra direction: {(extra or '').strip()[:200]}"
    return p


def _extract(j: dict):
    """从各家返回里挖出音频：返回 ("url", 链接) / ("hex", 十六进制) / ("b64", base64)。"""
    if not isinstance(j, dict):
        return None
    # 先看业务错误码（MiniMax 的风格：base_resp.status_code）
    br = j.get("base_resp") or {}
    if isinstance(br, dict) and br.get("status_code") not in (None, 0, "0"):
        return ("error", str(br.get("status_msg") or br.get("status_code")))
    data = j.get("data") if isinstance(j.get("data"), dict) else j
    for key in ("audio_url", "audio", "url", "output", "file_url", "music_url"):
        v = data.get(key) if isinstance(data, dict) else None
        if not isinstance(v, str) or not v.strip():
            continue
        v = v.strip()
        if v.startswith(("http://", "https://")):
            return ("url", v)
        if v.startswith("data:audio"):
            return ("b64", v)
        if re.fullmatch(r"[0-9a-fA-F]{400,}", v):
            return ("hex", v)
        if len(v) > 400 and re.fullmatch(r"[A-Za-z0-9+/=]+", v):
            return ("b64", v)
    return None


def _save_bytes(raw: bytes, dest_dir: Path, tag: str = "bgm", ext: str = ".mp3") -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{tag}_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}{ext}"
    p = dest_dir / name
    p.write_bytes(raw)
    return p


def _decode_b64(s: str) -> bytes:
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    return base64.b64decode(s, validate=False)


def download_audio(url: str, dest_dir: Path, tag: str = "bgm", timeout: int = 90) -> dict:
    """下载一个音频直链到本地（外部 API 返回的 mp3 链接都能用）。"""
    url = (url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return {"ok": False, "error": "请填写 http/https 开头的音频直链"}
    try:
        with requests.get(url, stream=True, timeout=timeout,
                          headers={"User-Agent": "Mozilla/5.0"}) as r:
            if r.status_code != 200:
                return {"ok": False, "error": f"下载失败 HTTP {r.status_code}"}
            ctype = (r.headers.get("Content-Type") or "").lower()
            if ctype and not ctype.startswith(("audio/", "application/octet-stream", "binary/")):
                return {"ok": False, "error": f"这个链接不是音频（{ctype}）"}
            ext = Path(url.split("?")[0]).suffix.lower()
            if ext not in AUDIO_EXT:
                ext = ".mp3"
            buf = bytearray()
            for chunk in r.iter_content(64 * 1024):
                if not chunk:
                    continue
                buf += chunk
                if len(buf) > MAX_BYTES:
                    return {"ok": False, "error": "音频文件超过 40MB，已停止下载"}
            if len(buf) < 2048:
                return {"ok": False, "error": "下载到的内容太小，可能不是音频"}
            p = _save_bytes(bytes(buf), dest_dir, tag, ext)
    except Exception as e:
        return {"ok": False, "error": f"下载出错：{e}"}
    return {"ok": True, "path": str(p), "name": p.name, "size": p.stat().st_size}


def generate(mood: str = "温暖治愈", extra: str = "", duration: int = 30,
             dest_dir: Path = None, timeout: int = 180) -> dict:
    """AI 生成一段 BGM 并落盘。没有配 Key 时返回 no_provider，前端引导用直链通道。"""
    if dest_dir is None:
        return {"ok": False, "error": "缺少保存目录"}
    dest_dir = Path(dest_dir)
    if not has_generate():
        return {"ok": False, "no_provider": True,
                "error": "服务器还没配置音乐生成 API（MINIMAX_API_KEY 或 MUSIC_API_URL + MUSIC_API_KEY）"}
    url = _env("MUSIC_API_URL") or DEFAULT_URL
    key = _env("MUSIC_API_KEY") or _env("MINIMAX_API_KEY")
    model = _env("MUSIC_MODEL") or DEFAULT_MODEL
    group = _env("MINIMAX_GROUP_ID")
    prompt = build_prompt(mood, extra, duration)
    payload = {
        "model": model,
        "prompt": prompt,
        "lyrics": _env("MUSIC_LYRICS") or "[intro]\n[outro]",
        "output_format": "url",
        "audio_setting": {"sample_rate": 44100, "bitrate": 256000, "format": "mp3"},
    }
    params = {"GroupId": group} if group else None
    try:
        r = requests.post(url, params=params, json=payload, timeout=timeout,
                          headers={"Authorization": f"Bearer {key}",
                                   "Content-Type": "application/json"})
    except Exception as e:
        return {"ok": False, "error": f"请求音乐 API 失败：{e}"}
    if r.status_code != 200:
        return {"ok": False, "error": f"音乐 API HTTP {r.status_code}: {r.text[:200]}"}
    try:
        j = r.json()
    except Exception:
        return {"ok": False, "error": "音乐 API 返回的不是 JSON（检查接口地址是否正确）"}
    got = _extract(j)
    if not got:
        return {"ok": False, "error": "音乐 API 没有返回音频（检查模型名/输出格式）",
                "raw": str(j)[:300]}
    kind, val = got
    if kind == "error":
        return {"ok": False, "error": f"音乐 API 拒绝：{val}"}
    if kind == "url":
        dl = download_audio(val, dest_dir, "bgm", timeout=timeout)
        if not dl.get("ok"):
            return {"ok": False, "error": "生成成功但下载失败：" + (dl.get("error") or "")}
        return {"ok": True, "path": dl["path"], "name": dl["name"],
                "size": dl.get("size", 0), "provider": "minimax" if not _env("MUSIC_API_URL") else "custom",
                "mood": mood, "prompt": prompt}
    try:
        raw = bytes.fromhex(val) if kind == "hex" else _decode_b64(val)
    except (ValueError, binascii.Error) as e:
        return {"ok": False, "error": f"音频解码失败：{e}"}
    if len(raw) < 2048:
        return {"ok": False, "error": "返回的音频数据过小，可能生成失败"}
    p = _save_bytes(raw, dest_dir, "bgm", ".mp3")
    return {"ok": True, "path": str(p), "name": p.name, "size": p.stat().st_size,
            "provider": "minimax" if not _env("MUSIC_API_URL") else "custom",
            "mood": mood, "prompt": prompt}
