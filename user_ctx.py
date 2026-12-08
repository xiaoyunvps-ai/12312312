"""每个用户独立的数据目录（互不干涉），按「视频」「图片」两个物理根分开存放。

默认根目录（可用环境变量改）：
  视频/音频：WB_DATA_ROOT   默认 /data/www/mp4
  图片：     WB_IMAGE_ROOT  默认 /data/www/image

目录结构（<key> = 手机号；管理员/未登录为 _shared）：
  /data/www/mp4/<key>/uploads      本人上传的原始视频、音频
  /data/www/mp4/<key>/outputs      本人生成的视频/音频作品
  /data/www/image/<key>/uploads    本人上传的图片素材
  /data/www/image/<key>/outputs    本人生成的图片作品

为什么要 contextvar：FastAPI 的同步路由跑在线程池里，中间件里 set 的值会被
copy_context 带过去，所以各接口不用层层传参就能拿到"当前是谁"。
"""
from __future__ import annotations

import json
import os
import re
import time
from contextvars import ContextVar
from pathlib import Path

ROOT = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)

# 当前请求的用户手机号；空串 = 管理员/未登录（用共享目录）
CURRENT_PHONE: ContextVar[str] = ContextVar("current_phone", default="")
# 当前请求是否为管理员（后台密码登录）
CURRENT_ADMIN: ContextVar[bool] = ContextVar("current_admin", default=False)

_SAFE = re.compile(r"^[0-9A-Za-z_-]{1,32}$")

# 图片扩展名（与 app.py 的 ALLOWED_EXT 保持一致，避免"能识别却不能上传"的割裂）
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def _mk(env_name: str, default: str, fallback: Path) -> Path:
    """按优先级找第一个可写目录并创建：env 指定 → 默认路径 → 项目内回落。

    注意：env 配置了但不可写时不能静默只用默认路径，必须把三级都试完，
    否则本地/搬机器时会得到"配置没生效也不报错"的诡异结果。
    """
    env = (os.environ.get(env_name) or "").strip()
    cands: list[Path] = []
    if env:
        cands.append(Path(env))
    cands.append(Path(default))
    if fallback not in cands:
        cands.append(fallback)
    for c in cands:
        try:
            c.mkdir(parents=True, exist_ok=True)
            return c
        except Exception:
            continue
    return fallback


def video_root() -> Path:
    """视频/音频根目录：/data/www/mp4。"""
    return _mk("WB_DATA_ROOT", "/data/www/mp4", ROOT / "userdata")


def image_root() -> Path:
    """图片根目录：/data/www/image。"""
    return _mk("WB_IMAGE_ROOT", "/data/www/image", ROOT / "userdata_image")


def data_root() -> Path:
    """兼容旧调用：账号数据（users.json 等）仍放视频根。"""
    return video_root()


def user_key(phone: str | None = None) -> str:
    p = (phone if phone is not None else CURRENT_PHONE.get()) or ""
    p = p.strip()
    if not p or not _SAFE.match(p):
        return "_shared"
    return p


def is_image(name: str) -> bool:
    """按扩展名判断是不是图片素材。"""
    try:
        return Path(str(name or "")).suffix.lower() in IMG_EXT
    except Exception:
        return False


OWNER_FILE = "owner.json"


def ensure_owner(base: Path, key: str = ""):
    """给用户根目录打归属标记（owner.json）：写明这个目录属于哪个账号。

    标记一旦写入就不再改（避免误改归属）；_shared（管理员/未登录）不标记，
    它本身就是"无主公共区"，前台不给普通用户看。
    """
    k = (key or "").strip()
    if not k or k == "_shared":
        return None
    f = base / OWNER_FILE
    if f.exists():
        return f
    try:
        base.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"phone": k, "created": int(time.time())},
                                ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        return None
    return f


def owner_of(base: Path) -> str:
    """读目录归属手机号；没有标记 → 空串（= 无主资源）。"""
    try:
        d = json.loads((base / OWNER_FILE).read_text(encoding="utf-8"))
        return str(d.get("phone") or "").strip()
    except Exception:
        return ""


def _pair(base: Path):
    up = base / "uploads"
    out = base / "outputs"
    for d in (up, out):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    ensure_owner(base, base.name)
    return up, out


def dirs(phone: str | None = None):
    """视频：返回 (uploads, outputs)。"""
    return _pair(video_root() / user_key(phone))


def img_dirs(phone: str | None = None):
    """图片：返回 (uploads, outputs)。"""
    return _pair(image_root() / user_key(phone))


def upload_dir(kind: str = "video") -> Path:
    return img_dirs()[0] if kind == "image" else dirs()[0]


def out_dir(kind: str = "video") -> Path:
    return img_dirs()[1] if kind == "image" else dirs()[1]


def kind_of(name: str) -> str:
    return "image" if is_image(name) else "video"


def upload_dir_for(name: str) -> Path:
    """按文件名（扩展名）给出应该存放的上传目录。"""
    return upload_dir(kind_of(name))


def out_dir_for(name: str) -> Path:
    """按文件名（扩展名）给出应该存放的输出目录。"""
    return out_dir(kind_of(name))


def all_dirs(phone: str | None = None):
    """四个目录全列出来：视频上传/视频输出/图片上传/图片输出。"""
    vu, vo = dirs(phone)
    iu, io = img_dirs(phone)
    return [vu, vo, iu, io]


def set_user(phone: str, admin: bool = False):
    CURRENT_PHONE.set((phone or "").strip())
    CURRENT_ADMIN.set(bool(admin))


def current() -> dict:
    return {"phone": CURRENT_PHONE.get(), "admin": CURRENT_ADMIN.get()}
