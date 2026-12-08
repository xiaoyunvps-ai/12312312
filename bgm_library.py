# -*- coding: utf-8 -*-
"""系统自带 BGM 曲库：本地合成、100% 无版权、不依赖任何外部 API。

13 首不同情绪与节奏的铺底音乐，第一次用到时才渲染（每首 1-2 秒），之后读缓存。
输出 22.05kHz 单声道 WAV（服务器有 ffmpeg 时自动转 MP3 省空间）。
"""
import os
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np

SR = 22050
LIB_DIR = Path(__file__).resolve().parent / "bgm_lib"

# 和弦类型：根音 → 三个音的半音偏移
CHORD_TYPE = {
    "maj": [0, 4, 7],
    "min": [0, 3, 7],
    "maj7": [0, 4, 7, 11],
    "min7": [0, 3, 7, 10],
    "sus2": [0, 2, 7],
    "sus4": [0, 5, 7],
}

# 五声音阶（宫商角徵羽），国风曲用
PENTA = [0, 2, 4, 7, 9]

TRACKS = [
    dict(id="warm_piano", name="温柔钢琴", mood="温暖治愈", desc="慢速钢琴铺底，情绪柔和",
         bpm=72, root=60, chords=[(0, "maj"), (7, "maj"), (9, "min"), (5, "maj")],
         pad=0, arp=1, lead=1, drums=0, timbre="piano"),
    dict(id="soft_pad", name="柔和铺底", mood="纯氛围", desc="无鼓点，长音铺底，适合口播",
         bpm=62, root=57, chords=[(0, "min"), (8, "maj"), (3, "maj"), (10, "maj")],
         pad=1, arp=0, lead=0, drums=0, timbre="pad"),
    dict(id="bright_pop", name="明亮轻快", mood="轻快活力", desc="明亮琶音加轻鼓，节奏清爽",
         bpm=118, root=62, chords=[(0, "maj"), (7, "maj"), (9, "min"), (5, "maj")],
         pad=1, arp=1, lead=1, drums=1, timbre="pluck"),
    dict(id="lofi_chill", name="慵懒 LoFi", mood="轻松日常", desc="慢拍七和弦，慵懒松弛",
         bpm=80, root=58, chords=[(0, "maj7"), (5, "maj7"), (9, "min7"), (7, "sus4")],
         pad=1, arp=1, lead=0, drums=1, timbre="piano"),
    dict(id="elegant_strings", name="高级弦乐", mood="高级质感", desc="长弦乐推进，质感克制",
         bpm=84, root=55, chords=[(0, "maj"), (9, "min"), (5, "maj"), (7, "maj")],
         pad=1, arp=0, lead=1, drums=0, timbre="pad"),
    dict(id="tech_pulse", name="科技脉冲", mood="科技未来", desc="合成器脉冲，干净利落",
         bpm=112, root=53, chords=[(0, "min"), (0, "min"), (8, "maj"), (10, "maj")],
         pad=1, arp=1, lead=0, drums=1, timbre="pulse"),
    dict(id="guofeng", name="国风古韵", mood="东方国风", desc="五声音阶拨弦，东方气质",
         bpm=76, root=62, chords=[(0, "sus2"), (7, "sus4"), (5, "maj"), (0, "maj")],
         pad=0, arp=1, lead=1, drums=0, timbre="pluck", penta=True),
    dict(id="corporate", name="商务大气", mood="商务正式", desc="稳重推进，适合企业介绍",
         bpm=100, root=60, chords=[(0, "maj"), (5, "maj"), (9, "min"), (7, "maj")],
         pad=1, arp=1, lead=1, drums=1, timbre="piano"),
    dict(id="ecom_punch", name="电商带货", mood="促销节奏", desc="节奏明快，卖点密集时用",
         bpm=126, root=64, chords=[(0, "maj"), (7, "maj"), (9, "min"), (5, "maj")],
         pad=0, arp=1, lead=1, drums=1, timbre="pulse"),
    dict(id="night_quiet", name="静夜温柔", mood="安静夜色", desc="小调琶音，安静不抢戏",
         bpm=66, root=57, chords=[(0, "min"), (8, "maj"), (10, "maj"), (3, "maj")],
         pad=0, arp=1, lead=0, drums=0, timbre="piano"),
    dict(id="morning", name="清晨清新", mood="清新自然", desc="明亮干净，日常场景通用",
         bpm=96, root=65, chords=[(0, "maj"), (9, "min"), (5, "maj"), (7, "maj")],
         pad=0, arp=1, lead=1, drums=1, timbre="pluck"),
    dict(id="ambient_drone", name="纯氛围铺底", mood="极简底色", desc="几乎无旋律，只做背景垫",
         bpm=54, root=50, chords=[(0, "sus2"), (0, "sus2"), (5, "sus2"), (7, "sus2")],
         pad=1, arp=0, lead=0, drums=0, timbre="pad"),
    dict(id="festive", name="喜庆国潮", mood="热闹喜庆", desc="五声调式加鼓点，活动促销",
         bpm=128, root=62, chords=[(0, "maj"), (7, "maj"), (5, "maj"), (0, "maj")],
         pad=0, arp=1, lead=1, drums=1, timbre="pluck", penta=True),
]

TRACK_MAP = {t["id"]: t for t in TRACKS}


def _hz(midi: float) -> float:
    return 440.0 * (2.0 ** ((midi - 69) / 12.0))


def _env(n: int, attack: float, decay: float, sustain: float = 0.0) -> np.ndarray:
    """攻击 + 指数衰减包络（sustain=0 时自然收尾）。"""
    t = np.arange(n, dtype=np.float64) / SR
    a = np.clip(t / max(attack, 1e-4), 0.0, 1.0)
    d = np.exp(-t / max(decay, 1e-3))
    return (a * (sustain + (1 - sustain) * d)).astype(np.float64)


def _tone(kind: str, freq: float, dur: float, gain: float) -> np.ndarray:
    n = max(int(dur * SR), 1)
    t = np.arange(n, dtype=np.float64) / SR
    f = freq
    if kind == "piano":
        w = (np.sin(2 * np.pi * f * t) * 1.0
             + np.sin(2 * np.pi * 2 * f * t) * 0.42
             + np.sin(2 * np.pi * 3 * f * t) * 0.18
             + np.sin(2 * np.pi * 4 * f * t) * 0.08)
        e = _env(n, 0.008, dur * 0.55)
    elif kind == "pluck":
        w = 2.0 * np.abs(2.0 * ((f * t) % 1.0) - 1.0) - 1.0
        w += 0.3 * np.sin(2 * np.pi * 2 * f * t)
        e = _env(n, 0.004, dur * 0.35)
    elif kind == "pulse":
        w = np.sign(np.sin(2 * np.pi * f * t)) * 0.6 + np.sin(2 * np.pi * f * t) * 0.4
        e = _env(n, 0.006, dur * 0.5)
    else:  # pad
        w = (np.sin(2 * np.pi * f * t)
             + 0.6 * np.sin(2 * np.pi * (f * 1.003) * t)
             + 0.35 * np.sin(2 * np.pi * 2 * f * t))
        e = _env(n, dur * 0.35, dur * 2.2, sustain=0.35)
    return (w * e * gain).astype(np.float64)


def _kick(dur: float, gain: float) -> np.ndarray:
    n = int(dur * SR)
    t = np.arange(n, dtype=np.float64) / SR
    f = 110 * np.exp(-t * 22) + 42
    w = np.sin(2 * np.pi * np.cumsum(f) / SR)
    return (w * np.exp(-t * 12) * gain).astype(np.float64)


def _hat(dur: float, gain: float) -> np.ndarray:
    n = int(dur * SR)
    rng = np.random.default_rng(7)
    noise = rng.standard_normal(n)
    # 简单一阶差分近似高通，听起来像踩镲
    noise = np.diff(noise, prepend=0.0)
    t = np.arange(n, dtype=np.float64) / SR
    return (noise * np.exp(-t * 60) * gain).astype(np.float64)


def _add(buf: np.ndarray, sig: np.ndarray, at: int):
    if at < 0:
        sig = sig[-at:]
        at = 0
    end = min(len(buf), at + len(sig))
    if end > at:
        buf[at:end] += sig[:end - at]


def _reverb(x: np.ndarray, mix: float = 0.22) -> np.ndarray:
    """三条延迟做简易混响，让声音不那么干。"""
    out = x.copy()
    for delay_s, g in ((0.11, 0.30), (0.19, 0.22), (0.31, 0.14)):
        d = int(delay_s * SR)
        if d < len(x):
            out[d:] += x[:-d] * g
    return out * (1.0 - mix) + x * mix


def render_track(spec: dict) -> np.ndarray:
    bpm = float(spec["bpm"])
    beat = 60.0 / bpm
    bar = beat * 4
    bars = 8
    total = int(bar * bars * SR) + 1
    buf = np.zeros(total, dtype=np.float64)
    timbre = spec.get("timbre", "piano")
    chords = spec["chords"]
    root = spec["root"]
    penta = bool(spec.get("penta"))
    rng = np.random.default_rng(abs(hash(spec["id"])) % (2 ** 31))

    for b in range(bars):
        r_off, ctype = chords[b % len(chords)]
        base = root + r_off
        notes = [base + s for s in CHORD_TYPE[ctype]]
        t0 = b * bar
        at = int(t0 * SR)

        # 低音：每小节根音，两拍一次
        for k in (0, 2):
            _add(buf, _tone("piano", _hz(base - 24), beat * 1.6, 0.26),
                 int((t0 + k * beat) * SR))

        # 铺底长音：整小节
        if spec.get("pad"):
            for nt in notes:
                _add(buf, _tone("pad", _hz(nt), bar * 0.98, 0.085), at)

        # 琶音：八分音符轮转和弦音
        if spec.get("arp"):
            steps = 8
            for s in range(steps):
                nt = notes[s % len(notes)] + 12 * (1 if (s // len(notes)) % 2 else 2)
                _add(buf, _tone(timbre if timbre != "pad" else "pluck",
                                _hz(nt), beat * 0.55, 0.13),
                     int((t0 + s * beat / 2) * SR))

        # 主旋律：每两拍一个音，走音阶
        if spec.get("lead"):
            for k in range(2):
                if penta:
                    step = PENTA[int(rng.integers(0, len(PENTA)))]
                    oct_shift = 12 if rng.random() > 0.6 else 0
                else:
                    step = int(rng.integers(0, 8)) - 2
                    oct_shift = 0
                nt = root + 12 + step + oct_shift
                _add(buf, _tone("piano" if timbre == "piano" else "pluck",
                                _hz(nt), beat * 1.8, 0.11),
                     int((t0 + k * beat * 2) * SR))

        # 鼓：一三拍底鼓，八分踩镲
        if spec.get("drums"):
            for k in (0, 2):
                _add(buf, _kick(beat * 0.6, 0.30), int((t0 + k * beat) * SR))
            for s in range(8):
                g = 0.05 if s % 2 else 0.075
                _add(buf, _hat(beat * 0.3, g), int((t0 + s * beat / 2) * SR))

    # 首尾淡入淡出，循环时不爆音
    fade = int(0.35 * SR)
    buf[:fade] *= np.linspace(0, 1, fade)
    buf[-fade:] *= np.linspace(1, 0, fade)
    buf = _reverb(buf)
    peak = float(np.max(np.abs(buf))) or 1.0
    return (buf / peak * 0.86).astype(np.float64)


def _write_wav(path: Path, mono: np.ndarray):
    pcm = np.clip(mono, -1.0, 1.0)
    data = (pcm * 32767).astype(np.int16)
    # 轻微左右差异，听起来不闷
    delay = int(0.008 * SR)
    left = data
    right = np.concatenate([np.zeros(delay, dtype=np.int16), data[:-delay]]) if delay < len(data) else data
    stereo = np.stack([left, right], axis=1).reshape(-1)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(stereo.tobytes())


def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or ""


def ensure_track(tid: str) -> Path:
    """确保某首曲子已渲染好，返回文件路径（服务器有 ffmpeg 时优先给 MP3）。"""
    spec = TRACK_MAP.get(tid)
    if not spec:
        raise KeyError(tid)
    LIB_DIR.mkdir(parents=True, exist_ok=True)
    mp3 = LIB_DIR / f"{tid}.mp3"
    wav = LIB_DIR / f"{tid}.wav"
    if mp3.exists() and mp3.stat().st_size > 10_000:
        return mp3
    if wav.exists() and wav.stat().st_size > 10_000:
        return wav
    tmp = LIB_DIR / f".{tid}.tmp.wav"
    _write_wav(tmp, render_track(spec))
    ff = _ffmpeg()
    if ff:
        try:
            r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(tmp),
                                "-codec:a", "libmp3lame", "-b:a", "128k", str(mp3)],
                               capture_output=True, timeout=90)
            if r.returncode == 0 and mp3.exists() and mp3.stat().st_size > 10_000:
                tmp.unlink(missing_ok=True)
                return mp3
        except Exception:
            pass
    tmp.replace(wav)
    return wav


def list_tracks() -> list:
    """曲库清单（前端用，不带路径）。"""
    return [{"id": t["id"], "name": t["name"], "mood": t["mood"], "desc": t["desc"],
             "bpm": t["bpm"], "seconds": int(8 * 4 * 60 / t["bpm"])} for t in TRACKS]


def warm_up(limit: int = 13):
    """预热：启动后后台把曲子都渲染好，用户点开时秒出。"""
    for t in TRACKS[:limit]:
        try:
            ensure_track(t["id"])
        except Exception:
            pass


if __name__ == "__main__":
    import time
    t0 = time.time()
    for t in TRACKS:
        p = ensure_track(t["id"])
        print(f'{t["id"]:16s} {p.name:22s} {p.stat().st_size/1024/1024:5.2f}MB')
    print("耗时 %.1fs" % (time.time() - t0))
