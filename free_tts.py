# -*- coding: utf-8 -*-
"""完全免费的机器朗读：一段文字 → 一个 mp3。

特点：
- 不调豆包、不扣积分、不消耗任何后付费资源；
- 不需要音色复刻（138 元那步完全绕过）；
- 两条通道自动降级：
    1) edge-tts（微软 Edge 朗读引擎）：音质自然、多语言，需要 `pip install edge-tts`
    2) Google Translate TTS：纯标准库 urllib 直连，零依赖，装了包也不用它也行
- 时长自动贴合视频：先按目标时长估语速，生成后仍超长再用 atempo 微调

对外只有一个函数：synth(text, lang, target_s, out_path) -> dict
"""

import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

# ── 语言 → 默认音色（edge 通道） ────────────────────────────────────────────
EDGE_VOICES = {
    "en": "en-US-AriaNeural",
    "es": "es-ES-ElviraNeural",
    "pt": "pt-BR-FranciscaNeural",
    "fr": "fr-FR-DeniseNeural",
    "de": "de-DE-KatjaNeural",
    "ru": "ru-RU-SvetlanaNeural",
    "ar": "ar-SA-ZariyahNeural",
    "ja": "ja-JP-NanamiNeural",
    "ko": "ko-KR-SunHiNeural",
    "it": "it-IT-ElsaNeural",
    "id": "id-ID-GadisNeural",
    "th": "th-TH-PremwadeeNeural",
    "vi": "vi-VN-HoaiMyNeural",
    "tr": "tr-TR-EmelNeural",
    "hi": "hi-IN-SwaraNeural",
    "zh": "zh-CN-XiaoxiaoNeural",
}

# 语速估算（字符/秒）：实测百度朗读 en≈11.5 字符/秒、zh≈3.3 字/秒
_CHAR_PER_SEC = {"zh": 3.3, "ja": 3.4, "ko": 3.4, "ar": 10.0, "th": 10.0}
_DEFAULT_CPS = 11.5

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def edge_available() -> bool:
    try:
        import edge_tts  # noqa: F401
        return True
    except Exception:
        return False


def _clean(text: str) -> str:
    t = (text or "").replace("\r", " ").replace("\n", " ")
    t = re.sub(r"[ \t]+", " ", t)
    # 去掉会念出来的排版符号
    t = re.sub(r"[#*_`>|]+", " ", t)
    return t.strip()


def _estimate(text: str, lang: str) -> float:
    cps = _CHAR_PER_SEC.get(lang, _DEFAULT_CPS)
    return len(text) / cps


def _split(text: str, limit: int = 170):
    """按句切段，每段不超过 limit 字符（Google 通道单次上限约 200）。"""
    parts, buf = [], ""
    for seg in re.split(r"(?<=[.!?;:。！？；：\n])", text):
        seg = seg.strip()
        if not seg:
            continue
        while len(seg) > limit:
            cut = seg.rfind(" ", 0, limit)
            if cut < limit * 0.6:
                cut = limit
            parts.append(seg[:cut].strip())
            seg = seg[cut:].strip()
        if len(buf) + len(seg) + 1 <= limit:
            buf = (buf + " " + seg).strip()
        else:
            if buf:
                parts.append(buf)
            buf = seg
    if buf:
        parts.append(buf)
    return [p for p in parts if p]


def _ffmpeg() -> str:
    """跟 direct_api 用同一个 ffmpeg 定位结果（服务器 PATH 里没有也能找到）。"""
    try:
        import direct_api as DA
        return DA.ffmpeg_bin()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


_BR_M1_L3 = {1: 32, 2: 40, 3: 48, 4: 56, 5: 64, 6: 80, 7: 96, 8: 112,
             9: 128, 10: 160, 11: 192, 12: 224, 13: 256, 14: 320}
_BR_M2_L3 = {1: 8, 2: 16, 3: 24, 4: 32, 5: 40, 6: 48, 7: 56, 8: 64,
             9: 80, 10: 96, 11: 112, 12: 128, 13: 144, 14: 160}


def _mp3_est_dur(path: Path) -> float:
    """纯 Python 按首帧码率估 MP3 时长（CBR，百度/有道/edge 都是 CBR）。
    ffprobe 不可用时的最后兜底，避免时长算不出来导致控长失效。"""
    try:
        b = path.read_bytes()[:300000]
        i = b.find(b"\xff")
        while 0 <= i < len(b) - 4:
            if (b[i + 1] & 0xE0) == 0xE0:
                ver = (b[i + 1] >> 3) & 3        # 3=MPEG1  2=MPEG2  0=MPEG2.5
                layer = (b[i + 1] >> 1) & 3      # 1=Layer III
                bi = (b[i + 2] >> 4) & 0xF
                if layer == 1 and 0 < bi < 15:
                    br = (_BR_M1_L3 if ver == 3 else _BR_M2_L3).get(bi, 0) * 1000
                    if br:
                        return round(path.stat().st_size * 8 / br, 2)
            i = b.find(b"\xff", i + 1)
    except Exception:
        pass
    return 0.0


def _probe_dur(path: Path) -> float:
    try:
        import direct_api as DA
        d = float(DA.media_duration_s(path) or 0)
        if d > 0:
            return d
    except Exception:
        pass
    exe = shutil.which("ffprobe") or "ffprobe"
    try:
        out = subprocess.run(
            [exe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30)
        v = float((out.stdout or "0").strip() or 0)
        if v > 0:
            return v
    except Exception:
        pass
    return _mp3_est_dur(path)


def _atempo(src: Path, dst: Path, tempo: float) -> bool:
    """变速不变调。tempo 1.05~1.6，超过 1.6 分两段串联。"""
    if tempo <= 1.02:
        return False
    exe = _ffmpeg()
    chain, t = [], float(tempo)
    while t > 1.6:
        chain.append("atempo=1.6")
        t /= 1.6
    chain.append("atempo=%.4f" % t)
    af = ",".join(chain)
    try:
        r = subprocess.run([exe, "-y", "-i", str(src), "-filter:a", af,
                            "-c:a", "libmp3lame", "-q:a", "4", str(dst)],
                           capture_output=True, text=True, timeout=180)
    except Exception:
        return False       # 没装 ffmpeg 就别变速了，交给成片阶段锁时长
    return r.returncode == 0 and dst.exists() and dst.stat().st_size > 500


# ── 通道 1：edge-tts ───────────────────────────────────────────────────────
def _edge_synth(text: str, voice: str, rate_pct: int, out: Path) -> bool:
    try:
        import asyncio
        import edge_tts
    except Exception:
        return False

    rate_str = "%+d%%" % max(-40, min(60, int(rate_pct)))

    async def _run():
        c = edge_tts.Communicate(text, voice, rate=rate_str)
        await c.save(str(out))

    try:
        asyncio.run(_run())
    except RuntimeError:
        # 已存在事件循环（极少见）：丢到新线程跑
        import threading
        box = {}

        def _t():
            try:
                asyncio.run(_run())
                box["ok"] = True
            except Exception as e:      # noqa: BLE001
                box["err"] = str(e)

        th = threading.Thread(target=_t, daemon=True)
        th.start()
        th.join(180)
        return bool(box.get("ok"))
    except Exception:
        return False
    return out.exists() and out.stat().st_size > 500


# ── 通道 2：百度翻译朗读（国内直连、零依赖，稳） ──────────────────────────
BAIDU_LAN = {"zh": "zh", "en": "en", "es": "spa", "pt": "pt", "fr": "fra",
             "de": "de", "ru": "ru", "ar": "ara", "ja": "jp", "ko": "kor",
             "it": "it", "th": "th", "vi": "vie", "id": "id", "hi": "hi",
             "tr": "tr"}

# ── 通道 3：有道词典朗读（备用） ───────────────────────────────────────────
YOUDAO_LAN = {"zh": "zh", "en": "en", "ja": "ja", "ko": "ko", "fr": "fr",
              "es": "es", "pt": "pt", "ru": "ru", "de": "de", "it": "it"}


def _fetch_mp3(url: str, referer: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _baidu_synth(text: str, lang: str, out: Path, spd: int = 3) -> bool:
    lan = BAIDU_LAN.get(lang, "en")
    chunks = _split(text, 150)
    if not chunks:
        return False
    try:
        buf = b""
        for ck in chunks:
            q = urllib.parse.urlencode({"lan": lan, "spd": spd, "source": "web", "text": ck})
            d = _fetch_mp3("https://fanyi.baidu.com/gettts?" + q, "https://fanyi.baidu.com/")
            if len(d) < 400:
                return False
            buf += d
        out.write_bytes(buf)
        return out.stat().st_size > 800
    except Exception:
        return False


def _youdao_synth(text: str, lang: str, out: Path) -> bool:
    le = YOUDAO_LAN.get(lang)
    if not le:
        return False
    chunks = _split(text, 180)
    if not chunks:
        return False
    try:
        buf = b""
        for ck in chunks:
            if le == "zh":
                q = urllib.parse.urlencode({"le": "zh", "audio": ck})
                url = "https://dict.youdao.com/dictvoice?" + q
            else:
                q = urllib.parse.urlencode({"type": "2", "audio": ck})
                url = "https://dict.youdao.com/dictvoice?" + q
            d = _fetch_mp3(url, "https://dict.youdao.com/")
            if len(d) < 400:
                return False
            buf += d
        out.write_bytes(buf)
        return out.stat().st_size > 800
    except Exception:
        return False


# ── 通道 4：Google Translate TTS（最后兜底，境外网络可用） ─────────────────
def _google_synth(text: str, lang: str, out: Path) -> bool:
    tl = {"zh": "zh-CN", "en": "en", "es": "es", "pt": "pt", "fr": "fr",
          "de": "de", "ru": "ru", "ar": "ar", "ja": "ja", "ko": "ko",
          "it": "it", "id": "id", "th": "th", "vi": "vi", "tr": "tr",
          "hi": "hi"}.get(lang, lang or "en")
    chunks = _split(text, 170)
    if not chunks:
        return False
    tmpdir = Path(tempfile.mkdtemp(prefix="gtts_"))
    try:
        pieces = []
        for i, ck in enumerate(chunks):
            q = urllib.parse.urlencode({"ie": "UTF-8", "client": "tw-ob",
                                        "tl": tl, "q": ck})
            url = "https://translate.google.com/translate_tts?" + q
            req = urllib.request.Request(url, headers={
                "User-Agent": _UA, "Referer": "https://translate.google.com/"})
            p = tmpdir / ("p%03d.mp3" % i)
            with urllib.request.urlopen(req, timeout=25) as r, open(p, "wb") as f:
                data = r.read()
                if len(data) < 500:
                    return False
                f.write(data)
            pieces.append(p)
        # Google 各段编码一致，直接二进制拼接即可（省一次重编码）
        with open(out, "wb") as fo:
            for p in pieces:
                fo.write(p.read_bytes())
        return out.exists() and out.stat().st_size > 800
    except Exception:
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def synth(text: str, lang: str = "en", voice: str = "", target_s: float = 0.0,
          out_path: str = "") -> dict:
    """把文字念成 mp3。返回 {ok, path, engine, duration_s, speech_rate, note}"""
    t = _clean(text)
    if not t:
        return {"ok": False, "error": "没有可朗读的文字"}
    lang = (lang or "en").strip().lower()
    out = Path(out_path) if out_path else Path(tempfile.mkdtemp()) / "voice.mp3"
    out.parent.mkdir(parents=True, exist_ok=True)

    est = _estimate(t, lang)
    # 预估语速：目标时长比自然朗读短多少，就加速多少（只加速不减速）
    rate_pct = 0
    if target_s and target_s > 1 and est > 0:
        ratio = est / max(0.6, target_s - 0.35)
        rate_pct = int(round((ratio - 1) * 100))
        rate_pct = max(0, min(55, rate_pct))

    engine, note = "", ""
    # 1) 微软 Edge（音质最好，需 pip install edge-tts）
    if edge_available():
        v = voice or EDGE_VOICES.get(lang, "en-US-AriaNeural")
        if _edge_synth(t, v, rate_pct, out):
            engine = "edge-tts"
            note = "微软 Edge 朗读引擎（免费）· 音色 %s" % v
    # 2) 百度翻译朗读（国内直连最稳）
    if not engine:
        spd = max(1, min(5, int(round(3 * (1 + rate_pct / 100.0)))))
        if _baidu_synth(t, lang, out, spd=spd):
            engine = "baidu-tts"
            note = "百度朗读引擎（免费）· 语速档 %d/5" % spd
    # 3) 有道词典朗读
    if not engine:
        if _youdao_synth(t, lang, out):
            engine = "youdao-tts"
            note = "有道朗读引擎（免费）· 语速固定，超长会轻微加速"
    # 4) Google 朗读（境外网络兜底）
    if not engine:
        if _google_synth(t, lang, out):
            engine = "google-tts"
            note = "Google 朗读引擎（免费兜底）· 语速固定，超长会轻微加速"
    if not engine:
        return {"ok": False,
                "error": "免费朗读通道全部失败（edge / 百度 / 有道 / Google 都不通），"
                         "请检查服务器外网出口，或执行 pip install edge-tts 后重试"}

    dur = round(_probe_dur(out), 2)
    # 生成后仍超目标时长 → atempo 精调（最多 1.45，再多听感就怪了）
    if target_s and target_s > 1 and dur > target_s - 0.15 and dur > 0:
        tempo = min(1.45, dur / max(0.6, target_s - 0.35))
        tmp = out.with_name(out.stem + "_t.mp3")
        if _atempo(out, tmp, tempo):
            try:
                out.unlink()
            except OSError:
                pass
            tmp.rename(out)
            dur = round(_probe_dur(out), 2)
            note += " · 已加速 %.2fx" % tempo

    return {"ok": True, "path": str(out), "engine": engine,
            "duration_s": dur, "speech_rate": rate_pct, "chars": len(t),
            "note": note}
