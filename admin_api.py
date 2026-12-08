# -*- coding: utf-8 -*-
"""
后台登录鉴权 + 管理接口（真实校验，非摆设）。

设计：
  1. 密码只存服务器 .env 的 WORKBENCH_PASSWORD，绝不下发明文。
  2. .env 未设密码 = 不启用登录（保持旧行为）；设了密码 = 全站（页面+接口）都要登录。
  3. 登录成功发 HttpOnly Cookie（30 天有效），签名与密码绑定——改密码即刻全失效。
  4. 后台管理页 /admin 提供真实操作：站点一键锁定/解锁、服务状态、API 登记、存储占用。
"""
import hmac
import json
import hashlib
import os
import time
from pathlib import Path

import model_providers as MP
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import cn_services as CNS

ROOT = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)
OUT_DIR = ROOT / "capability_outputs"
UPLOAD_DIR = ROOT / "uploads"

WORKBENCH_LOCK = ROOT / ".workbench_lock"
WORKBENCH_LOCK_MSG = ROOT / ".workbench_lock_msg"
# 登录密码门的开关文件：存在 = 密码门关闭（访客直接进站）；不存在 = 按密码设置走
PWD_GATE_OFF = ROOT / ".pwd_gate_off"

AUTH_COOKIE = "wb_auth"
AUTH_DAYS = 30

router = APIRouter(prefix="/ctl/admin", tags=["admin"])


# ==================== 密码与令牌 ====================

# 兜底密码：.env 没配 WORKBENCH_PASSWORD 时用它，避免整站裸奔（别人打开网址就能用你的模型额度）
DEFAULT_PASSWORD = os.environ.get("WB_DEFAULT_PASSWORD") or "jm520"


def _password():
    """当前生效密码：优先 .env，未配置则用兜底密码（默认 jm520）。
    想彻底公开请把默认值改掉，而不是留空——留空等于任何人都能进来删你的作品。"""
    return MP.env("WORKBENCH_PASSWORD") or DEFAULT_PASSWORD


def auth_enabled():
    return bool(_password())


def using_default_password():
    """是否仍在使用兜底密码（后台提示改密码用）。"""
    return not bool(MP.env("WORKBENCH_PASSWORD"))


def login_gate_on():
    """登录门是否生效：有密码 且 密码门没有被后台按钮关闭。
    注意：这只控制前台页面；文件(/files)、作品列表、删除、下载这些资产接口
    始终要登录（见 app.py 中间件的 ASSET_PATHS 判断）。"""
    return bool(_password()) and not PWD_GATE_OFF.exists()


def make_token(password: str) -> str:
    """令牌 = 过期时间戳.HMAC(密码, 时间戳)。与密码绑定，改密码全部失效。"""
    expire = int(time.time()) + AUTH_DAYS * 86400
    sig = hmac.new(password.encode(), f"wb:{expire}".encode(), hashlib.sha256).hexdigest()
    return f"{expire}.{sig}"


def valid_auth(request: Request, password: str) -> bool:
    """校验请求里的 Cookie 是否为本人有效登录。"""
    token = request.cookies.get(AUTH_COOKIE, "")
    if not token or "." not in token:
        return False
    try:
        expire_s, sig = token.split(".", 1)
        expire = int(expire_s)
    except ValueError:
        return False
    if expire < time.time():
        return False
    expect = hmac.new(password.encode(), f"wb:{expire}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expect)


def require_auth(request: Request):
    """管理接口统一入口：未登录一律 401。"""
    pwd = _password()
    if pwd and not valid_auth(request, pwd):
        raise HTTPException(401, "未登录或登录已过期")


# ==================== 登录 ====================

class LoginBody(BaseModel):
    user: str = ""
    password: str = ""


def _admin_user():
    """管理员用户名：.env 配 ADMIN_USER 可改（默认 admin）。与密码组合防爆破。"""
    return (MP.env("ADMIN_USER") or "admin").strip() or "admin"


@router.post("/auth-login")
def auth_login(body: LoginBody):
    """后台登录：用户名 + 密码 双重校验（都中才算中），成功发 30 天 HttpOnly Cookie。"""
    pwd = _password()
    if not pwd:
        # 未启用登录：直接发个永久有效响应（前端照常进入）
        return {"ok": True, "auth": False, "note": "未设置后台密码，登录未启用"}
    ok_user = (body.user or "").strip() == _admin_user()
    if not ok_user or not body.password or body.password != pwd:
        time.sleep(1)  # 防暴力尝试（用户名或密码任一错误都一样延迟，不泄露哪个错）
        raise HTTPException(401, "管理员账号或密码错误")
    token = make_token(pwd)
    resp = JSONResponse({"ok": True, "auth": True})
    resp.set_cookie(AUTH_COOKIE, token, max_age=AUTH_DAYS * 86400,
                    httponly=True, samesite="lax", path="/")
    return resp


@router.get("/auth-status")
def auth_status():
    """前端判断是否启用了登录（只返回布尔，绝不含密码）。"""
    return {"ok": True, "auth_enabled": auth_enabled()}


# ==================== 站点总开关（网页版，与 switch.sh 等效）====================

class LockBody(BaseModel):
    message: str = ""


@router.post("/lock")
def admin_lock(request: Request, body: LockBody):
    """网页一键锁定：等效 bash switch.sh off [文字]。"""
    require_auth(request)
    WORKBENCH_LOCK.touch()
    if body.message.strip():
        WORKBENCH_LOCK_MSG.write_text(body.message.strip(), encoding="utf-8")
    return {"ok": True, "locked": True,
            "message": WORKBENCH_LOCK_MSG.read_text(encoding="utf-8") if WORKBENCH_LOCK_MSG.exists() else ""}


@router.post("/unlock")
def admin_unlock(request: Request):
    """网页一键解锁：等效 bash switch.sh on。"""
    require_auth(request)
    for f in (WORKBENCH_LOCK, WORKBENCH_LOCK_MSG):
        if f.exists():
            f.unlink()
    return {"ok": True, "locked": False}


# ==================== 登录密码门开关（后台按钮，即时生效）====================

class PwdGateBody(BaseModel):
    on: bool


# ==================== 前台访问模式（统一开关：三选一，互斥）====================
# open     = 开放使用：不要密码，直接进
# password = 需要密码：访客必须登录（.env 的 WORKBENCH_PASSWORD）
# locked   = 维护锁站：整站只显示提示文字（等效 bash switch.sh off）

def current_mode() -> str:
    """前台只剩两种状态：open（正常，用户登录后使用）/ locked（维护锁站）。"""
    return "locked" if WORKBENCH_LOCK.exists() else "open"


class ModeBody(BaseModel):
    mode: str = ""          # open | password | locked
    message: str = ""       # 锁站提示文字（仅 locked 用）


@router.get("/mode")
def admin_mode_get(request: Request):
    require_auth(request)
    return {"ok": True, "mode": current_mode(),
            "password_set": auth_enabled(),
            "lock_message": WORKBENCH_LOCK_MSG.read_text(encoding="utf-8", errors="ignore").strip()
            if WORKBENCH_LOCK_MSG.exists() else ""}


@router.post("/mode")
def admin_mode_set(request: Request, body: ModeBody):
    """统一开关：一次只处于一种模式，设新模式自动清理旧状态（锁站文件/密码门文件）。"""
    require_auth(request)
    m = (body.mode or "").strip()
    if m == "password":
        # 该模式已删除：访客身份改由手机号注册/登录管理
        raise HTTPException(400, "「需要密码」模式已取消，请用用户注册/登录；这里只能选 open 或 locked")
    if m not in ("open", "locked"):
        raise HTTPException(400, "mode 必须是 open 或 locked")
    if m == "locked":
        WORKBENCH_LOCK.touch()
        if body.message.strip():
            WORKBENCH_LOCK_MSG.write_text(body.message.strip(), encoding="utf-8")
    else:
        for f in (WORKBENCH_LOCK, WORKBENCH_LOCK_MSG):
            if f.exists():
                f.unlink()
        # 密码模式已删除，open 时只需保证密码门文件不干扰
        if not PWD_GATE_OFF.exists():
            PWD_GATE_OFF.touch()
    return {"ok": True, "mode": current_mode()}


@router.get("/pwd-gate")
def pwd_gate_status(request: Request):
    """当前密码门状态：on=进站要密码，off=访客直接进站。"""
    require_auth(request)
    return {"ok": True, "gate_on": login_gate_on(), "password_set": auth_enabled()}


@router.post("/clear-cache")
def admin_clear_cache(request: Request):
    """一键清理全站缓存（2026-12-07）。

    清理范围：
    - 幂等结果缓存（.cap_idempotent.json，15 分钟内相同请求复用结果）
    - 磁盘配额缓存（各账号已用空间统计，30 秒 TTL）
    - 豆包 TTS 通道探测状态（v1/v3 自适应路由记忆，清掉后重新探测）
    - agent_cache 遗留缓存目录（本机直剪已下线）
    - Python 字节码缓存 __pycache__（下次导入自动重建，不影响运行中进程）

    不动的：进行中任务占位（防重复扣积分）、用户数据、账号数据、已生成作品。
    """
    require_auth(request)
    cleared, notes = [], []

    # 1) 幂等结果缓存：文件 + 只保留进行中占位（防重复扣分，刻意不清）
    try:
        import idempotent as IDEM
        if IDEM.CACHE_FILE.exists():
            n = len(IDEM._read())
            IDEM.CACHE_FILE.unlink()
            cleared.append(f"幂等结果缓存（清掉 {n} 条复用记录）")
        with IDEM._lock:
            inflight = len(IDEM._inflight)
        if inflight:
            notes.append(f"{inflight} 个进行中任务保留（防重复扣积分，10 分钟内自动释放）")
    except Exception as e:
        notes.append(f"幂等缓存清理跳过：{e}")

    # 2) 磁盘配额缓存
    try:
        import app as _A
        _A._QUOTA_CACHE.clear()
        cleared.append("磁盘配额缓存（下次访问重新统计）")
    except Exception as e:
        notes.append(f"配额缓存清理跳过：{e}")

    # 3) TTS 通道探测状态（v1/v3 自适应路由记忆归零）
    try:
        import cn_services as CNS
        st = getattr(CNS, "_V1_STATE", None)
        if st is not None:
            st["granted"] = None
            cleared.append("豆包 TTS 通道状态（下次调用重新探测 v1/v3）")
    except Exception as e:
        notes.append(f"TTS 状态清理跳过：{e}")

    # 3b) 画面识别缓存（素材描述：体检/混剪共用，清掉后下次重新识别）
    try:
        import app as _A
        n = 0
        if getattr(_A, "_VISION_MEM", None):
            n = len(_A._VISION_MEM)
            _A._VISION_MEM.clear()
        _vf = getattr(_A, "_VISION_CACHE_FILE", None)
        if _vf and Path(_vf).exists():
            Path(_vf).unlink()
        if n or _vf:
            cleared.append(f"画面识别缓存（清掉 {n} 条素材描述）")
    except Exception as e:
        notes.append(f"画面识别缓存清理跳过：{e}")

    # 4) agent_cache 遗留目录
    try:
        import shutil
        _ac = Path(__file__).resolve().parent / "agent_cache"
        if _ac.exists():
            shutil.rmtree(_ac, ignore_errors=True)
            cleared.append("agent_cache 遗留缓存目录")
    except Exception as e:
        notes.append(f"agent_cache 清理跳过：{e}")

    # 5) __pycache__ 字节码（运行中进程不受影响，重启后干净重建）
    try:
        import shutil
        _pc = Path(__file__).resolve().parent / "__pycache__"
        if _pc.exists():
            shutil.rmtree(_pc, ignore_errors=True)
            cleared.append("__pycache__ 字节码缓存")
    except Exception as e:
        notes.append(f"__pycache__ 清理跳过：{e}")

    return {"ok": True, "cleared": cleared, "count": len(cleared),
            "notes": notes,
            "detail": "已清理：" + ("；".join(cleared) if cleared else "无")
                      + (("。注意：" + "；".join(notes)) if notes else "")}


@router.post("/pwd-gate")
def pwd_gate_toggle(request: Request, body: PwdGateBody):
    """开关登录密码门：开=进站要输密码；关=访客直接进站（不改 .env，即时生效）。
    后台管理接口本身不受影响——/ctl/admin/* 始终需要登录，防止关了密码别人来开。"""
    require_auth(request)
    if body.on:
        if PWD_GATE_OFF.exists():
            PWD_GATE_OFF.unlink()
    else:
        PWD_GATE_OFF.touch()
    return {"ok": True, "gate_on": login_gate_on(), "password_set": auth_enabled()}


# ==================== AI 模型接口配置（后台面板编辑，保存写 .env + 即时生效）====================

class EnvBody(BaseModel):
    updates: dict = {}


@router.get("/env-config")
def env_config_get(request: Request):
    """各模型服务的可编辑字段：API 地址（预填官方默认）+ KEY（只给打码摘要）。"""
    require_auth(request)
    return {"ok": True, "providers": MP.fields_payload()}


@router.post("/env-config")
def env_config_save(request: Request, body: EnvBody):
    """保存配置：白名单校验 → 写服务器 .env → 同步内存热生效（无需重启）。
    URL/模型ID 留空 = 恢复官方默认；KEY 留空 = 保持现有不动。"""
    require_auth(request)
    allowed = MP.editable_map()
    upd = {}
    for k, v in (body.updates or {}).items():
        t = allowed.get(str(k))
        if not t:
            raise HTTPException(400, f"不允许的配置项: {k}")
        v = str(v).strip().strip('"').strip("'")
        if t in ("url", "text"):
            upd[str(k)] = v          # 空串 = 恢复默认
        else:                        # key：留空 = 保持不变
            if v:
                upd[str(k)] = v
    if not upd:
        return {"ok": True, "changed": [], "reset": [], "note": "没有改动"}
    written, removed = MP.upsert_env_file(upd)
    # ---- 热生效：更新 os.environ + 同步已加载模块里的常量（这些常量在 import 时固化）----
    for k, v in upd.items():
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)
    import cn_services as CNS2
    DAPI2 = None
    try:
        import direct_api as DAPI2
    except Exception:
        DAPI2 = None
    for k, v in upd.items():
        effective = v or MP.FIELD_DEFAULTS.get(k, "")
        for mod in (CNS2, DAPI2):
            if mod is not None and hasattr(mod, k):
                setattr(mod, k, effective)
        alias = MP.MODULE_ALIAS.get(k)
        if alias and DAPI2 is not None:
            setattr(DAPI2, alias[0], effective)
    return {"ok": True, "changed": written, "reset": removed}


# ==================== 后台总览 ====================

def _dir_size(d: Path):
    files = n = 0
    if d.exists():
        for f in d.iterdir():
            if f.is_file():
                files += 1
                try:
                    n += f.stat().st_size
                except OSError:
                    pass
    return {"files": files, "bytes": n}


@router.get("/overview")
def admin_overview(request: Request):
    """后台管理页数据源：开关状态 / 服务配置 / 存储 / 作品计数。"""
    require_auth(request)
    st = CNS.service_status()
    catalog = []
    try:
        catalog = MP.catalog()
    except Exception:
        pass
    lock_msg = ""
    if WORKBENCH_LOCK_MSG.exists():
        lock_msg = WORKBENCH_LOCK_MSG.read_text(encoding="utf-8", errors="ignore").strip()
    up = _dir_size(UPLOAD_DIR)
    out = _dir_size(OUT_DIR)
    return {"ok": True,
            "locked": WORKBENCH_LOCK.exists(),
            "lock_message": lock_msg,
            "auth_enabled": auth_enabled(),
            "pwd_gate_on": login_gate_on(),
            "mode": current_mode(),
            "services": st,
            "providers": catalog,
            "storage": {"uploads": up, "generated": out}}
