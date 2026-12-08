# -*- coding: utf-8 -*-
"""
credits.py —— 用户积分/算力账户模块（扩展基础，当前为"记录型"实现）。

【设计目的】
  后续接入「用户注册 + 登录 + 积分算力计算」时，只需改这一个文件，
  所有扣费调用点（write-copy / voice-tts / pipeline / cap-run）已经
  通过 charge() / refund() 打好埋点，不需要再改业务代码。

【后续扩展路径（按顺序做即可）】
  1. users 表/JSON 存储：uid, password_hash, credits, created_at
     —— 放在 user_store.py（或复用 idempotent.py 的 JSON 持久化方式）
  2. auth：/ctl/auth/register /ctl/auth/login，登录后发 HMAC Cookie
     —— 可直接复用 admin_api.py 里现成的 HMAC 令牌方案（30 天有效期）
  3. 积分扣减：把本文件的 _load_user/_save_user 换成真实数据库读写，
     charge() 里加真实扣减 + 余额不足拒绝 + 流水记录
  4. 定价表 PRICE：按服务真实成本填数字（目前全部 0 分 = 免费试用）

【当前行为】
  charge/refund 只做内存流水记录（restart 清零），不拒绝请求。
  前端无需改动；/ctl/credits/me 可查当前消耗明细（调试用）。
"""
import time
import threading

_LOCK = threading.Lock()
_LEDGER = []          # 内存流水：[{uid, scene, amount, note, ts}]
# TODO(扩展点1): 换成数据库后删除 _LEDGER

# 定价表：每次调用扣多少积分。0 = 免费试用期。
# TODO(扩展点2): 接入积分系统后按真实成本填数，前端 /ctl/credits/price 可读。
PRICE = {
    "write_copy": 0,        # AI 文案（自然口播稿）
    "translate": 0,         # 文案翻译
    "tts": 0,               # 豆包语音合成（按次）
    "voice_clone": 0,       # 声音克隆（按次）
    "lipsync_submit": 0,    # 口型同步提交（云端按次，最贵，建议首项计费）
    "pipeline_run": 0,      # 一键流水线（按整条计）
    "video_analyze": 0,     # 视频内容识别（抽帧+视觉模型）
    "montage_plan": 0,      # 智能混剪 AI 策划
}

# 进行中的任务保护：同一 uid 同一场景并发上限（防刷）
# TODO(扩展点3): 登录上线后启用真实限额
MAX_CONCURRENT = {"pipeline_run": 1, "lipsync_submit": 1}


def charge(uid: str, scene: str, note: str = "") -> dict:
    """扣积分埋点。所有扣费调用点都应先查 PRICE，再调本函数。
    返回 {"ok": True, "charged": n, "balance": ...}；扩展时余额不足返回 ok=False。
    当前实现：只记账不扣钱（PRICE 全 0，免费期）。"""
    amount = int(PRICE.get(scene, 0))
    with _LOCK:
        _LEDGER.append({"uid": uid or "guest", "scene": scene,
                        "amount": amount, "note": note[:120], "ts": time.time()})
    # TODO(扩展点4): 在这里做真实扣减：
    #   user = _load_user(uid)
    #   if user["credits"] < amount: return {"ok": False, "error": "积分不足", "need": amount}
    #   user["credits"] -= amount; _save_user(user)
    return {"ok": True, "charged": amount, "scene": scene}


def refund(uid: str, scene: str, note: str = "") -> dict:
    """失败退款埋点：任务失败时调用，保证"失败不扣费"。
    TODO(扩展点5): 实现真实回滚（查最近同场景流水 +amount 回去）。"""
    amount = int(PRICE.get(scene, 0))
    with _LOCK:
        _LEDGER.append({"uid": uid or "guest", "scene": "refund:" + scene,
                        "amount": -amount, "note": note[:120], "ts": time.time()})
    return {"ok": True, "refunded": amount}


def me(uid: str = "guest") -> dict:
    """查当前用户积分与消耗明细。TODO(扩展点6): 读真实用户表。"""
    with _LOCK:
        rows = [r for r in _LEDGER if r["uid"] == (uid or "guest")]
    spent = sum(r["amount"] for r in rows)
    return {"ok": True, "uid": uid or "guest", "balance": 0,
            "spent": spent, "records": rows[-50:],
            "price": dict(PRICE)}
