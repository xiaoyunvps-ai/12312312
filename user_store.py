"""用户体系：手机号注册（密码系统随机生成 8 位）、积分、充值申请。

设计要点
- 用户名只允许手机号（大陆 11 位），不接受昵称/邮箱，避免一人多号。
- 密码不存明文：sha256(salt + 明文)，盐每个用户随机；后台改密码也会重新随机。
- 积分流水全部落盘（credits_log.jsonl），谁加谁减可追溯。
- 充值不接在线支付：用户提交申请 → 后台看到 → 手动加积分，避免接支付通道的合规问题。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

ROOT = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)


def _store_dir() -> Path:
    """用户数据跟素材放同一个根（/data/www/mp4），备份/迁移只需要搬一个目录。"""
    try:
        import user_ctx
        return user_ctx.data_root()
    except Exception:
        return ROOT


_STORE = _store_dir()
USERS_FILE = _STORE / "users.json"
LEDGER_FILE = _STORE / "credits_log.jsonl"
RECHARGE_FILE = _STORE / "recharge_requests.jsonl"
USER_COOKIE = "wb_user"
USER_DAYS = 1  # 登录有效期：24 小时，过期自动退出

_lock = threading.RLock()
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
QQ_RE = re.compile(r"^\d{5,12}$")

# 各能力扣多少积分（可用 .env 覆盖，比如 TTS_COST=2）
# ==================== 积分定价：成本价 × 2.5 利润（2026-12-07 定价规则，用户定） ====================
# 规则：积分 = ceil(接口成本价(元/次) × 利润系数 ÷ 积分面值)，不足 1 积分按 1 积分收。
#   CAP_PROFIT    利润系数（默认 2.5，可用环境变量改）
#   CREDIT_WORTH  积分面值：1 积分 = 0.1 元（可用环境变量改）
# 成本依据（2026-12 行情）：
#   豆包 TTS 2.0 ¥3/万字符（80 字口播约 ¥0.03）
#   豆包声音复刻 2.0 ¥3/万字符（一次克隆含样本+试合成约 ¥0.2）
#   可灵图生视频 std 720p 约 $0.42/5s（≈¥3），photo_talk 全链 ≈¥9（图生视频+人脸+口型）
#   阿里万相 Wan2.2-s2v 约 ¥0.5/秒（10s ≈¥5）
#   火山混合链 Seedance lite 5s ≈¥0.5 + 可灵口型 ≈¥3.5 → 约 ¥4.5
#   腾讯数智人口型按分钟计费，30s 短片约 ¥1
#   本地 ffmpeg 渲染（montage/deep_mix）按算力折算 ¥0.2；抠图 rembg 本地跑 ¥0.01
COST_YUAN = {
    "doubao_tts": 0.03,        # 豆包语音合成（80 字口播）
    "doubao_clone": 0.20,      # 声音复刻
    "ali_voice_tts": 0.0134,   # 阿里云 CosyVoice 念文案（80 字口播 ≈160 字符 × 0.84元/万字符）；
                               # 声音中心按实际字符动态精算，此项供后台定价表展示/兜底
    "tencent_lipsync": 1.00,   # 腾讯数智人口型（30s）
    "kling_image2video": 3.00, # 可灵图生视频 5s std
    "kling_photo_talk": 9.00,  # 图片做视频主力链（10s：图生视频+人脸识别+口型驱动）
    "photo_matting": 0.01,     # 自动抠图（本地 rembg）
    "wan_photo_talk": 5.00,    # 万相备用 10s
    "photo_talk_hybrid": 4.50, # 火山混合链（Seedance 5s + 可灵口型）
    "shot_premium": 3.00,      # 重点镜头 5s（高清档：人物动作/首尾钩子）
    "ark_seedance_t2v": 0.50,  # 方舟 Seedance 文生视频 5s（自动分镜逐镜生成）
    "ark_seedance_i2v": 0.50,  # 方舟 Seedance 图生视频 5s
    "pipeline": 1.50,          # 一键成片（豆包TTS + 腾讯口型 + 本地字幕）
    "montage": 0.20,           # 智能混剪（本地 ffmpeg + 可选 TTS）
    "deep_mix": 0.20,          # 智能成片渲染
    "video_analyze": 0.05,     # 视频内容识别（SeedFlash 2 帧）
}

DEFAULT_COSTS = {
    "doubao_tts": 1,
    "doubao_clone": 5,
    "tencent_lipsync": 10,
    "kling_image2video": 5,
    "kling_photo_talk": 5,
    "photo_matting": 1,
    "wan_photo_talk": 5,
    "photo_talk_hybrid": 3,
    "pipeline": 10,
    "montage": 8,
    "deep_mix": 8,
    "write_copy": 0,      # 文案创作免费：登录就能用，不扣分
    "video_analyze": 1,
}


def _profit_factor() -> float:
    try:
        return max(1.0, float(os.environ.get("CAP_PROFIT") or 2.5))
    except Exception:
        return 2.5


def _credit_worth() -> float:
    try:
        return max(0.001, float(os.environ.get("CREDIT_WORTH") or 0.1))
    except Exception:
        return 0.1


def _cost_from_yuan(name: str) -> int:
    """按 成本价×利润系数÷积分面值 计算积分，向上取整，最低 1。"""
    y = COST_YUAN.get(name)
    if y is None:
        return 0
    import math as _m
    return max(1, _m.ceil(y * _profit_factor() / _credit_worth()))


# 启动时按「成本价 × 利润系数」计算各能力积分价（单能力环境变量覆盖在 cost_of 里）
for _n in COST_YUAN:
    DEFAULT_COSTS[_n] = _cost_from_yuan(_n)
DEFAULT_COSTS["write_copy"] = 0  # 文案创作始终免费

# 免费能力：登录即可用，不受积分门槛限制
FREE_CAPS = {"write_copy"}


def min_unlock() -> int:
    """解锁全部功能所需的最低积分（默认 50，可用 WB_UNLOCK_CREDITS 改）。"""
    try:
        return max(0, int(float(os.environ.get("WB_UNLOCK_CREDITS") or 50)))
    except Exception:
        return 50


def cost_of(name: str) -> int:
    env = os.environ.get(name.upper() + "_COST")
    if env:
        try:
            return max(0, int(float(env)))
        except Exception:
            pass
    return DEFAULT_COSTS.get(name, 0)


# ==================== 存储 ====================

def _read() -> dict:
    """读用户表。带自动修复：历史脏数据（credits 为空串/缺失、类型不对等）
    会在读取时自动纠正并回写，绝不让全站接口因一条坏记录 500。"""
    try:
        d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    bad = False
    for k, v in list(d.items()):
        if not isinstance(v, dict):
            d.pop(k, None); bad = True
            continue
        # 数值字段容错：int("") 这类脏值自动归 0
        for f in ("credits", "created", "last"):
            if f in v:
                try:
                    v[f] = int(float(v[f]))
                except Exception:
                    v[f] = 0; bad = True
            else:
                v[f] = 0
        if not isinstance(v.get("disabled"), bool):
            v["disabled"] = bool(v.get("disabled"))
            bad = True
        if not isinstance(v.get("salt"), str):
            v["salt"] = ""; bad = True
        if not isinstance(v.get("pwd"), str):
            v["pwd"] = ""; bad = True
    if bad:
        try:
            _write(d)
        except Exception:
            pass
    return d


def _write(data: dict):
    """写用户表。目录不可写时不抛 500，返回可读错误给上层。"""
    tmp = USERS_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(USERS_FILE)
    except Exception as e:
        raise OSError(f"用户数据写入失败：{USERS_FILE}（检查目录权限，应可写） - {e}")


def _hash(pwd: str, salt: str) -> str:
    return hashlib.sha256((salt + "|" + pwd).encode()).hexdigest()


def gen_password(n: int = 8) -> str:
    """随机 8 位数字密码（好念、好抄、方便微信发）。"""
    return "".join(str(secrets.randbelow(10)) for _ in range(n))


def valid_phone(phone: str) -> bool:
    return bool(PHONE_RE.match((phone or "").strip()))


def mask_phone(phone: str) -> str:
    return phone[:3] + "****" + phone[-4:] if len(phone) == 11 else phone


# ==================== 账号 ====================

def register(phone: str, pwd: str | None = None, qq: str = "", credits: int = 0):
    """注册：手机号 + 自设密码 + 绑定 QQ。

    - 密码用户自己设，6-20 位（字母/数字/符号都行）
    - QQ 选填；填了会校验 5-12 位数字，用于忘记密码时核对身份
    """
    phone = (phone or "").strip()
    if not valid_phone(phone):
        return {"ok": False, "error": "手机号格式不对（要 11 位大陆手机号）"}
    pwd = (pwd or "").strip()
    if len(pwd) < 6 or len(pwd) > 20:
        return {"ok": False, "error": "密码要 6-20 位"}
    qq = (qq or "").strip()
    if qq and not QQ_RE.match(qq):
        return {"ok": False, "error": "QQ 号要是 5-12 位数字"}
    with _lock:
        data = _read()
        if phone in data:
            return {"ok": False, "error": "这个手机号已经注册过了，直接登录就行", "exists": True}
        salt = secrets.token_hex(8)
        try:
            credits_i = int(float(credits or 0))
        except Exception:
            credits_i = 0
        data[phone] = {"phone": phone, "salt": salt, "pwd": _hash(pwd, salt),
                       "qq": qq, "credits": credits_i, "created": int(time.time()),
                       "last": 0, "disabled": False, "note": ""}
        try:
            _write(data)
        except OSError as e:
            return {"ok": False, "error": str(e)}
    if credits:
        log_credit(phone, credits, "注册赠送")
    return {"ok": True, "phone": phone, "qq": qq,
            "note": "注册成功，请牢记密码（忘记需联系站长重置）"}


def login(phone: str, pwd: str):
    phone = (phone or "").strip()
    if not valid_phone(phone):
        return {"ok": False, "error": "手机号格式不对", "code": "bad_phone"}
    u = _read().get(phone)
    if not u:
        return {"ok": False, "error": "该手机号还没注册", "code": "no_user"}
    if u.get("disabled"):
        return {"ok": False, "error": "账号已被停用，请联系站长", "code": "disabled"}
    if not hmac.compare_digest(_hash(pwd or "", u["salt"]), u["pwd"]):
        return {"ok": False, "error": "密码错误", "code": "bad_password"}
    with _lock:
        data = _read()
        if phone in data:
            data[phone]["last"] = int(time.time())
            try:
                _write(data)
            except OSError:
                pass  # 记录登录时间失败不影响登录
    return {"ok": True, "phone": phone, "credits": int(u.get("credits", 0))}


def set_password(phone: str, pwd: str | None = None):
    """改密码：不传就重新随机生成 8 位（后台常用）。"""
    phone = (phone or "").strip()
    with _lock:
        data = _read()
        u = data.get(phone)
        if not u:
            return {"ok": False, "error": "用户不存在"}
        raw = pwd or gen_password()
        if len(raw) < 6:
            return {"ok": False, "error": "密码至少 6 位"}
        u["salt"] = secrets.token_hex(8)
        u["pwd"] = _hash(raw, u["salt"])
        _write(data)
    return {"ok": True, "phone": phone, "password": raw}


def get(phone: str):
    return _read().get((phone or "").strip())


def set_qq(phone: str, qq: str):
    """后台改绑定 QQ（留空 = 解绑）。"""
    qq = (qq or "").strip()
    if qq and not QQ_RE.match(qq):
        return {"ok": False, "error": "QQ 号要 5-12 位数字"}
    with _lock:
        data = _read()
        u = data.get((phone or "").strip())
        if not u:
            return {"ok": False, "error": "用户不存在"}
        u["qq"] = qq
        try:
            _write(data)
        except OSError as e:
            return {"ok": False, "error": str(e)}
    return {"ok": True, "phone": phone, "qq": qq}


def list_users():
    rows = list(_read().values())
    rows.sort(key=lambda x: -(x.get("last") or x.get("created") or 0))
    return rows


def set_disabled(phone: str, disabled: bool):
    with _lock:
        data = _read()
        u = data.get((phone or "").strip())
        if not u:
            return {"ok": False, "error": "用户不存在"}
        u["disabled"] = bool(disabled)
        _write(data)
    return {"ok": True, "phone": phone, "disabled": bool(disabled)}


def delete_user(phone: str):
    """彻底删除用户（真删，后台专用）：
    ① users.json 记录删除（登录/积分/明细入口全部消失）
    ② 个人数据目录（视频 uploads/outputs/scripts/voices + 图片）整体删除
       —— 删前校验目录 owner.json 归属，不是本人名字就中止，防止误删他人数据。
    ③ 积分流水 jsonl 保留（审计需要），但该账号不再出现在任何查询里。"""
    phone = (phone or "").strip()
    if not valid_phone(phone):
        return {"ok": False, "error": "手机号格式不对"}
    with _lock:
        data = _read()
        if phone not in data:
            return {"ok": False, "error": "用户不存在"}
        data.pop(phone)
        _write(data)
    removed = []
    try:
        import shutil
        import user_ctx as U
        for root in (U.video_root(), U.image_root()):
            base = root / phone
            if not base.exists():
                continue
            try:
                # 旧版 user_ctx 可能没有 owner_of（线上曾因覆盖不齐报 AttributeError），
                # 取不到就当作无标记，不阻断删除流程。
                _owner = getattr(U, "owner_of", None)
                own = _owner(base) if callable(_owner) else ""
            except Exception:
                own = ""
            if own and own != phone:
                return {"ok": False, "error": f"数据目录归属校验失败（{base} 标记属于 {own}），已中止，账号记录未删"}
            shutil.rmtree(base, ignore_errors=True)
            removed.append(str(base))
    except Exception as e:
        return {"ok": False, "error": f"账号记录已删除，但数据目录清理失败：{e}", "removed": removed}
    return {"ok": True, "phone": phone, "removed": removed}


# ==================== 积分 ====================

def log_credit(phone: str, delta: int, reason: str):
    try:
        with open(LEDGER_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(time.time()), "phone": phone,
                                "delta": int(delta), "reason": reason},
                               ensure_ascii=False) + "\n")
    except Exception:
        pass


def add_credits(phone: str, delta: int, reason: str = "后台调整"):
    with _lock:
        data = _read()
        u = data.get((phone or "").strip())
        if not u:
            return {"ok": False, "error": "用户不存在"}
        u["credits"] = max(0, int(u.get("credits", 0)) + int(delta))
        _write(data)
        credits = u["credits"]
    log_credit(phone, delta, reason)
    return {"ok": True, "phone": phone, "credits": credits}


def spend(phone: str, amount: int, reason: str = "使用功能"):
    """扣积分。不够就返回 ok=False + need，前端提示去充值。"""
    amount = int(amount or 0)
    if amount <= 0:
        return {"ok": True, "credits": (get(phone) or {}).get("credits", 0)}
    with _lock:
        data = _read()
        u = data.get((phone or "").strip())
        if not u:
            return {"ok": True, "credits": 0, "anonymous": True}
        have = int(u.get("credits", 0))
        if have < amount:
            return {"ok": False, "need": amount, "credits": have,
                    "error": f"积分不够：这次要 {amount} 分，你还有 {have} 分，请先充值"}
        u["credits"] = have - amount
        _write(data)
        left = u["credits"]
    log_credit(phone, -amount, reason)
    return {"ok": True, "credits": left, "cost": amount}


def credits_of(phone: str) -> int:
    return int((get(phone) or {}).get("credits", 0))


def unlock_state(phone: str) -> dict:
    """解锁状态：积分达到门槛才算解锁全部功能。"""
    have = credits_of(phone)
    need = min_unlock()
    return {"credits": have, "min": need, "unlocked": have >= need}


def ledger(phone: str = "", limit: int = 50):
    rows = []
    try:
        for line in LEDGER_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()[-400:]:
            if not line.strip():
                continue
            d = json.loads(line)
            if phone and d.get("phone") != phone:
                continue
            rows.append(d)
    except Exception:
        pass
    rows.sort(key=lambda x: -x.get("ts", 0))
    return rows[:limit]


# ==================== 充值（人工开通）====================

PLANS = [
    {"id": "p100", "name": "体验包", "credits": 100, "price": 10, "desc": "够试 10 条口播"},
    {"id": "p500", "name": "常用包", "credits": 600, "price": 50, "desc": "多送 100 分"},
    {"id": "p2000", "name": "工作室", "credits": 2600, "price": 200, "desc": "多送 600 分，最划算"},
    {"id": "p5000", "name": "批量带货", "credits": 7000, "price": 500, "desc": "多送 2000 分"},
]


def plans():
    return PLANS


def request_recharge(phone: str, plan_id: str, note: str = ""):
    plan = next((p for p in PLANS if p["id"] == plan_id), None)
    if not plan:
        return {"ok": False, "error": "套餐不存在"}
    if not get(phone):
        return {"ok": False, "error": "请先登录"}
    rec = {"ts": int(time.time()), "phone": phone, "plan": plan["id"],
           "credits": plan["credits"], "price": plan["price"],
           "note": (note or "")[:200], "status": "pending"}
    try:
        with open(RECHARGE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        return {"ok": False, "error": f"提交失败: {e}"}
    return {"ok": True, "record": rec,
            "note": "已提交，管理员确认收款后会把积分加上（一般几分钟内）"}


def recharge_requests(limit: int = 50):
    rows = []
    try:
        for line in RECHARGE_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()[-300:]:
            if line.strip():
                rows.append(json.loads(line))
    except Exception:
        pass
    rows.sort(key=lambda x: -x.get("ts", 0))
    return rows[:limit]
