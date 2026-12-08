# -*- coding: utf-8 -*-
"""每日花费护栏（2026-12-08）。

背景：用户几次测试被扣掉一百多块，账户欠费。根因有两类——
  ① 同一段文案被反复合成/翻译（旧进程没清理、刷新重复提交）；
  ② 按秒/按次计费的功能被无意触发。
内容级缓存解决 ①，这个模块兜住 ②：当天真实外呼的字符数、次数到达上限就直接拒绝，
不再让"再试一次"变成扣钱。

设计原则：
  - 护栏自己出错一律**放行**，绝不能因为统计失败把正常业务挡死；
  - 只统计真正打到外部接口的量（命中缓存的不计）；
  - 上限用环境变量可调，默认值给足正常使用，但能拦住失控的批量调用。

环境变量：
  COST_TTS_CHARS=50000      每天配音合成字符上限
  COST_TTS_CALLS=300        每天配音合成次数上限
  COST_LLM_CALLS=400        每天文案/翻译模型调用次数上限
  COST_PIPELINE_RUNS=30     每天一键成片次数上限
"""
import json
import os
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILE = ROOT / ".cost_guard.json"
_lock = threading.Lock()


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except Exception:
        return default


LIMITS = {
    "tts_chars": _env_int("COST_TTS_CHARS", 50000),
    "tts_calls": _env_int("COST_TTS_CALLS", 300),
    "llm_calls": _env_int("COST_LLM_CALLS", 400),
    "pipeline_runs": _env_int("COST_PIPELINE_RUNS", 30),
}

_LABEL = {
    "tts_chars": "今日配音合成字符",
    "tts_calls": "今日配音次数",
    "llm_calls": "今日文案/翻译调用次数",
    "pipeline_runs": "今日一键成片次数",
}


def _today():
    return time.strftime("%Y-%m-%d")


def _load():
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("date") == _today():
            return d
    except Exception:
        pass
    return {"date": _today(), "tts_chars": 0, "tts_calls": 0,
            "llm_calls": 0, "pipeline_runs": 0}


def _save(d):
    try:
        FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def check(kind, amount=1):
    """→ (是否还能用, 已用, 上限)。任何异常都按"能用"处理。"""
    try:
        with _lock:
            d = _load()
            used = int(d.get(kind) or 0)
            lim = LIMITS.get(kind)
            if lim and used + amount > lim:
                return False, used, lim
            return True, used, lim
    except Exception:
        return True, 0, 0


def add(kind, amount=1):
    try:
        with _lock:
            d = _load()
            d[kind] = int(d.get(kind) or 0) + int(amount or 1)
            _save(d)
    except Exception:
        pass


def deny_message(kind, used, lim):
    return (f"{_LABEL.get(kind, kind)}已达上限（{used}/{lim}），为防止意外扣费已暂停，"
            f"明天 0 点自动恢复。确有需要可在服务器 .env 调高 "
            f"COST_{kind.upper() if kind != 'llm_calls' else 'LLM_CALLS'}。")


def snapshot():
    try:
        d = _load()
        used = {k: int(d.get(k) or 0) for k in LIMITS}
        return {"date": d["date"], "used": used, "limits": LIMITS, "labels": _LABEL}
    except Exception:
        return {"date": _today(), "used": {k: 0 for k in LIMITS},
                "limits": LIMITS, "labels": _LABEL}
