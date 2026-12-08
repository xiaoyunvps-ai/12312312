"""用户注册 / 登录 / 用户中心 / 后台用户管理接口。

- 注册：只收手机号，系统随机发 8 位密码（只回显一次）
- 登录：手机号 + 密码，发 30 天 HttpOnly Cookie（wb_user）
- 用户中心：查积分、看流水、提交充值申请
- 后台：用户列表、改密码（可随机）、加/减积分、停用、看充值申请
"""
from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import admin_api as ADM
import user_store as US

router = APIRouter(prefix="/ctl/user", tags=["user"])
admin_router = APIRouter(prefix="/ctl/admin", tags=["user-admin"])

COOKIE = US.USER_COOKIE
DAYS = US.USER_DAYS


def _key() -> bytes:
    """Cookie 签名密钥：跟后台密码绑定，改后台密码后所有用户需重新登录。"""
    return ("wb-user|" + ADM._password()).encode()


def make_token(phone: str) -> str:
    """Cookie 里带上用户密码哈希因子：后台一改密码，旧登录态立即失效。"""
    u = US.get(phone) or {}
    exp = int(time.time()) + DAYS * 86400
    sig = hmac.new(_key(), f"{phone}|{exp}|{u.get('pwd', '')}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{phone}.{exp}.{sig}"


def phone_from(request: Request) -> str:
    """从 Cookie 解出手机号；无效/改过密码/被停用 一律返回空串。"""
    tok = request.cookies.get(COOKIE, "")
    if not tok or tok.count(".") != 2:
        return ""
    phone, exp, sig = tok.split(".")
    try:
        exp_i = int(exp)
        # 过期 或 签发时给了超过当前有效期上限的旧票据（如改短有效期前的 30 天票）→ 一律视为未登录
        if exp_i < time.time() or exp_i > time.time() + DAYS * 86400:
            return ""
    except ValueError:
        return ""
    u = US.get(phone)
    if not u or u.get("disabled"):
        return ""
    expect = hmac.new(_key(), f"{phone}|{exp}|{u.get('pwd', '')}".encode(),
                      hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expect):
        return ""
    return phone


# ==================== 注册 / 登录 ====================

class RegBody(BaseModel):
    phone: str = ""
    password: str = ""
    qq: str = ""


@router.post("/register")
def register(body: RegBody):
    """手机号注册：密码由用户自己设置，可绑定 QQ。"""
    try:
        r = US.register(body.phone, body.password, body.qq)
    except Exception as e:
        raise HTTPException(500, f"服务器写入失败：{e}")
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "注册失败")
    return r


class LoginBody(BaseModel):
    phone: str = ""
    password: str = ""


@router.post("/login")
def login(body: LoginBody):
    try:
        r = US.login(body.phone, body.password)
    except Exception as e:
        raise HTTPException(500, f"服务器错误：{e}")
    if not r.get("ok"):
        time.sleep(0.4)  # 轻微延迟，挡暴力试密码
        raise HTTPException(401, r.get("error") or "登录失败")
    resp = JSONResponse({"ok": True, "phone": r["phone"], "credits": r.get("credits", 0)})
    resp.set_cookie(COOKIE, make_token(r["phone"]), max_age=DAYS * 86400,
                    httponly=True, samesite="lax", path="/")
    return resp


@router.post("/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@router.get("/me")
def me(request: Request):
    phone = phone_from(request)
    if not phone:
        return {"ok": False, "login": False, "min": US.min_unlock()}
    u = US.get(phone) or {}
    st = US.unlock_state(phone)
    return {"ok": True, "login": True, "phone": phone,
            "credits": int(u.get("credits", 0)),
            "unlocked": st["unlocked"], "min": st["min"],
            "created": u.get("created", 0),
            "last": u.get("last", 0)}


@router.get("/ledger")
def my_ledger(request: Request, limit: int = 30):
    phone = phone_from(request)
    if not phone:
        raise HTTPException(401, "请先登录")
    return {"ok": True, "rows": US.ledger(phone, limit)}


# ==================== 充值 ====================

@router.get("/plans")
def plans():
    return {"ok": True, "plans": US.plans(),
            "note": "提交申请后由管理员确认收款并加积分（不走在线支付，避免资金风险）"}


class RechargeBody(BaseModel):
    plan_id: str = ""
    note: str = ""


@router.post("/recharge")
def recharge(body: RechargeBody, request: Request):
    phone = phone_from(request)
    if not phone:
        raise HTTPException(401, "请先登录")
    r = US.request_recharge(phone, body.plan_id, body.note)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "提交失败")
    return r


# ==================== 扣积分（给各功能接口调用）====================

def charge(request: Request, name: str, qty: int = 1):
    """按当前登录用户扣积分。返回 (ok, info)。

    规则（2026-12-07 改）：
    - 必须登录（未登录一律拒绝，中间件已挡，这里兜底）
    - 文案创作（write_copy）免费：登录即可用，永远不扣分
    - 其他能力：账号积分必须 ≥ min_unlock()（默认 50 分）才解锁；不够直接拒绝
    - 管理员（后台密码登录）：不扣分、不校验门槛
    """
    try:
        if ADM.valid_auth(request, ADM._password()):
            return True, {"admin": True, "free": True}
    except Exception:
        pass
    phone = phone_from(request)
    if not phone:
        return False, {"ok": False, "need_user": True,
                       "error": "请先注册或登录（手机号登录）"}
    if name in US.FREE_CAPS:
        return True, {"free": True, "phone": phone, "name": name}
    need = US.min_unlock()
    have = US.credits_of(phone)
    if have < need:
        return False, {"ok": False, "need_unlock": True, "min": need, "credits": have,
                       "error": f"该功能需要账号积分 ≥ {need} 分才解锁（你现在 {have} 分）。"
                                f"文案创作一直免费，充值后即可使用全部功能。"}
    cost = US.cost_of(name) * max(1, int(qty or 1))
    if cost <= 0:
        return True, {"free": True, "phone": phone, "name": name, "cost": 0}
    r = dict(US.spend(phone, cost, f"使用 {name}") or {})
    r.update({"phone": phone, "name": name, "cost": cost if r.get("ok") else 0})
    return bool(r.get("ok")), r


# ==================== 后台：用户管理 ====================

def _need_admin(request: Request):
    ADM.require_auth(request)


@admin_router.get("/users")
def admin_users(request: Request, q: str = ""):
    _need_admin(request)
    rows = US.list_users()
    if q:
        rows = [r for r in rows if q in r.get("phone", "")]
    out = []
    for r in rows:
        out.append({"phone": r["phone"], "credits": int(r.get("credits", 0)),
                    "created": r.get("created", 0), "last": r.get("last", 0),
                    "disabled": bool(r.get("disabled")), "note": r.get("note", ""),
                    "qq": r.get("qq", "")})
    return {"ok": True, "users": out, "count": len(out)}


class PwdBody(BaseModel):
    phone: str = ""
    password: str = ""      # 空 = 系统重新随机 8 位


class DeleteUserBody(BaseModel):
    phone: str = ""
    confirm: str = ""       # 必须重复输入一次手机号，防手滑


@admin_router.post("/user/delete")
def admin_delete_user(body: DeleteUserBody, request: Request):
    """彻底删除用户：账号记录 + 全部个人数据（素材/作品/脚本/声纹）。不可恢复。"""
    _need_admin(request)
    if (body.confirm or "").strip() != body.phone.strip():
        raise HTTPException(400, "二次确认不一致：请把手机号再填一遍确认框")
    r = US.delete_user(body.phone)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "删除失败")
    return r


@admin_router.post("/user/password")
def admin_set_password(body: PwdBody, request: Request):
    _need_admin(request)
    r = US.set_password(body.phone, body.password or None)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "修改失败")
    return r


class CreditBody(BaseModel):
    phone: str = ""
    delta: int = 0
    reason: str = "后台调整"


@admin_router.post("/user/credits")
def admin_credits(body: CreditBody, request: Request):
    _need_admin(request)
    r = US.add_credits(body.phone, body.delta, body.reason or "后台调整")
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "调整失败")
    return r


class DisableBody(BaseModel):
    phone: str = ""
    disabled: bool = True


@admin_router.post("/user/disable")
def admin_disable(body: DisableBody, request: Request):
    _need_admin(request)
    r = US.set_disabled(body.phone, body.disabled)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "操作失败")
    return r


class QqBody(BaseModel):
    phone: str = ""
    qq: str = ""


@admin_router.post("/user/qq")
def admin_set_qq(body: QqBody, request: Request):
    _need_admin(request)
    r = US.set_qq(body.phone, body.qq)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "修改失败")
    return r


@admin_router.get("/recharges")
def admin_recharges(request: Request, limit: int = 50):
    _need_admin(request)
    rows = US.recharge_requests(limit)
    return {"ok": True, "rows": rows, "count": len(rows)}
