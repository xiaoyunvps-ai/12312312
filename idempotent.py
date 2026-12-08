# -*- coding: utf-8 -*-
"""
防重复扣积分模块（幂等层）—— 前后端都通的核心保障。

解决的问题：
  - 用户网络卡了 / 手滑双击 / 刷新页面重新提交 → 不会重复调用扣积分的 API。
  - 相同参数的请求，成功结果在 TTL 内直接复用（返回里带 dedup:true，
    前端据此提示"本次复用刚才的结果，未重复扣费"）。
  - 相同任务还在处理中时，重复请求立刻返回 busy，不会排队再扣一次费。

使用方式（后端任意积分接口）：
    k = IDEM.key("doubao_tts", params)
    cached, busy = IDEM.check(k)
    if cached is not None: return {**cached, "dedup": True}
    if busy:               return {"ok": False, "busy": True, "error": "..."}
    IDEM.start(k)
    try:
        result = 真实调用(...)
    finally:
        IDEM.finish(k, result if result.get("ok") else None)  # 失败不缓存，允许重试
"""
import json
import time
import hashlib
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE_FILE = ROOT / ".cap_idempotent.json"   # 落盘：服务重启也不丢，刷新页面也不怕
TTL = 900            # 成功结果 15 分钟内相同请求直接复用
INFLIGHT_TTL = 600   # 进行中任务最长占位 10 分钟（超时自动释放，防死锁）
_lock = threading.Lock()
_inflight = {}


def key(cap, params):
    """同一用户 + 同一能力 + 相同参数 = 同一指纹。

    必须带用户维度：否则两个用户用同样参数会互相复用结果（串台）。
    """
    try:
        import user_ctx
        who = user_ctx.user_key()
    except Exception:
        who = "_shared"
    raw = f"{who}|{str(cap)}|" + json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _read():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write(data):
    try:
        CACHE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def check(k):
    """返回 (cached_result, busy)。
    cached_result 非 None → 直接复用，不再真实调用（省积分）。
    busy=True            → 相同任务正在处理中，请勿重复提交。"""
    now = time.time()
    data = {a: v for a, v in _read().items() if now - v.get("ts", 0) < TTL}
    ent = data.get(k)
    if ent and isinstance(ent.get("result"), dict):
        return ent["result"], False
    with _lock:
        t = _inflight.get(k)
        if t and now - t < INFLIGHT_TTL:
            return None, True
    return None, False


def start(k):
    """原子占位：成功返回 True；同一任务已占位返回 False。

    旧版 check() 与 start() 分开执行，两个并发请求可能都通过 check 后分别
    调用真实 API，造成重复配音/重复克隆。这里把判断和占位放进同一把锁。
    """
    now = time.time()
    with _lock:
        t = _inflight.get(k)
        if t and now - t < INFLIGHT_TTL:
            return False
        _inflight[k] = now
        return True


def finish(k, result):
    """result 传 None 表示本次失败——失败不缓存，用户可立即重试（没扣到费不怕重试）。"""
    with _lock:
        if result is not None:
            data = _read()
            now = time.time()
            data = {a: v for a, v in data.items() if now - v.get("ts", 0) < TTL}
            data[k] = {"ts": now, "result": result}
            _write(data)
        # 先落成功结果再释放占位，避免 check/start 竞态再次触发真实调用。
        _inflight.pop(k, None)
