# -*- coding: utf-8 -*-
"""
真人视频口播工作台 —— 专用接口（API Router，接入现有 app.py，不动核心流程）。

提供：
  - 资产分类列表（原始视频/生成视频/配音音频/声音样本/文案记录）
  - 真实删除（删磁盘文件 + 删记录，二次确认由前端做；带路径白名单防误删）
  - 存储占用统计
  - 服务配置状态（只返回布尔，不暴露 Key）
  - 文案记录 CRUD（存 JSON 文件；删除即真删记录）

安全约束：
  - 删除路径必须在允许的根目录内（uploads / capability_outputs），防止路径穿越误删。
  - 正在被任务使用的文件：通过简单占用判断拒绝删除（见 _in_use）。
"""
import os
import time
import json
import glob
import hmac
import hashlib
import shutil
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

ROOT = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)
UPLOAD_DIR = ROOT / "uploads"
OUT_DIR = ROOT / "capability_outputs"
SCRIPTS_FILE = ROOT / "workbench_scripts.json"
ALLOWED_ROOTS = [UPLOAD_DIR.resolve(), OUT_DIR.resolve()]


def _up() -> Path:
    """当前用户的视频/音频上传目录（/data/www/mp4/<手机号>/uploads）。"""
    try:
        import user_ctx as U
        return U.upload_dir("video")
    except Exception:
        return UPLOAD_DIR


def _out() -> Path:
    """当前用户的视频/音频输出目录（/data/www/mp4/<手机号>/outputs）。"""
    try:
        import user_ctx as U
        return U.out_dir("video")
    except Exception:
        return OUT_DIR


def _img_up() -> Path:
    """当前用户的图片上传目录（/data/www/image/<手机号>/uploads）。"""
    try:
        import user_ctx as U
        return U.upload_dir("image")
    except Exception:
        return UPLOAD_DIR


def _img_out() -> Path:
    """当前用户的图片输出目录（/data/www/image/<手机号>/outputs）。"""
    try:
        import user_ctx as U
        return U.out_dir("image")
    except Exception:
        return OUT_DIR


def _folder_owned(folder: Path) -> bool:
    """前台只认「有归属且属于当前账号」的目录。

    - 普通用户：目录名必须是自己的手机号，且 owner.json（有的话）也是自己
    - 无主目录（_shared、项目根 uploads 等历史公共目录）→ 不列，客户看不到
    - 管理员（_shared）：照旧，方便排查
    """
    try:
        import user_ctx as U
        key = U.user_key()
    except Exception:
        return False   # 身份模块异常时宁可白屏也不串台（fail-closed）
    if key == "_shared":
        return True
    base = folder.parent
    if base.name != key:
        return False
    _owner = getattr(U, "owner_of", None)
    mark = _owner(base) if callable(_owner) else ""
    return (not mark) or mark == key


def all_folders():
    """(来源, 类别, 目录)：上传视频、上传图片、生成视频、生成图片（只含本人有归属的目录）。"""
    rows = [("upload", "video", _up()), ("upload", "image", _img_up()),
            ("generated", "video", _out()), ("generated", "image", _img_out())]
    return [r for r in rows if _folder_owned(r[2])]


def allowed_roots():
    """允许删除/读写的根目录白名单。

    安全要点：**只放当前用户自己的 4 个目录**。
    全局项目目录（uploads / capability_outputs）只在管理员/未登录（_shared）时加入，
    否则任何注册用户都能删到公共目录里的历史文件（越权删除）。
    """
    roots = []
    try:
        for d in (_up(), _out(), _img_up(), _img_out()):
            try:
                rd = d.resolve()
            except Exception:
                continue
            if rd not in roots:
                roots.append(rd)
    except Exception:
        pass
    if not roots:  # user_ctx 不可用时的兜底，保证站点仍能删自己的文件
        roots = [UPLOAD_DIR.resolve(), OUT_DIR.resolve()]
    try:
        import user_ctx as U
        if U.user_key() == "_shared":
            for d in (UPLOAD_DIR, OUT_DIR):
                rd = d.resolve()
                if rd not in roots:
                    roots.append(rd)
    except Exception:
        pass
    return roots

for _s, _k, d in all_folders():
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

router = APIRouter(prefix="/ctl/wb")
public_router = APIRouter()  # 无前缀：对外暴露文件，供口型同步 API 拉取 + 前端预览/下载

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}

SIG_KEY_FILE = ROOT / ".file_sign_key"
DL_LOG = ROOT / ".download_log.jsonl"
CLEAN_LOG = ROOT / ".cleanup_log.jsonl"
DL_MARK_FILE = ROOT / ".downloaded_marks.json"


def keep_seconds() -> int:
    """生成结果最短保留期（秒）。默认 10 分钟，可用 WB_KEEP_MINUTES 调。"""
    try:
        return max(60, int(float(os.environ.get("WB_KEEP_MINUTES", "10")) * 60))
    except Exception:
        return 600


def _marks_read() -> dict:
    try:
        return json.loads(DL_MARK_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_MARK_LOCK = threading.RLock()


def _mark_key(name: str) -> str:
    """下载标记的 key：用户 + 文件名。

    不能只用文件名——两个账号都有 tts_1.mp3 时会互相覆盖，
    导致 A 下载后 B 的作品被当成"已下载"提前回收（跨用户串台）。
    """
    try:
        import user_ctx as U
        uk = U.user_key()
    except Exception:
        uk = "_shared"
    return f"{uk}/{Path(name).name}"


def _mark_downloaded(name: str):
    """记一笔「这份作品被下载过」，用于下载后延迟回收（按用户隔离 + 原子写）。"""
    try:
        with _MARK_LOCK:
            m = _marks_read()
            m[_mark_key(name)] = int(time.time())
            if len(m) > 2000:
                for k in sorted(m, key=lambda x: m[x])[:-2000]:
                    m.pop(k, None)
            tmp = DL_MARK_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
            tmp.replace(DL_MARK_FILE)
    except Exception:
        pass


def _downloaded_at(name: str) -> int:
    try:
        return int(_marks_read().get(_mark_key(name), 0) or 0)
    except Exception:
        return 0


# ==================== 文件访问签名（给外部 API 用，不给陌生人用）====================
# 背景：/files/xxx 早先是公开的，任何人拿到链接就能看/下你的作品。
# 现在：浏览器访问必须登录（带 Cookie）；腾讯云口型同步这类外部服务没法带 Cookie，
#      所以用「带过期时间和 HMAC 签名的 URL」放行，链接几小时后自动失效。

def _sig_key() -> bytes:
    """签名密钥：首次运行随机生成并落盘，重启不变，别人猜不到。"""
    try:
        if SIG_KEY_FILE.exists():
            k = SIG_KEY_FILE.read_bytes().strip()
            if len(k) >= 16:
                return k
        k = os.urandom(32).hex().encode()
        SIG_KEY_FILE.write_bytes(k)
        try:
            os.chmod(SIG_KEY_FILE, 0o600)
        except Exception:
            pass
        return k
    except Exception:
        # 落盘失败的极端情况：用项目路径派生，保证进程内一致
        return hashlib.sha256(str(ROOT).encode()).digest()


def file_signature(name: str, expire: int) -> str:
    msg = f"{Path(name).name}|{expire}".encode()
    return hmac.new(_sig_key(), msg, hashlib.sha256).hexdigest()[:32]


def signed_file_url(name: str, ttl: int = 7200) -> str:
    """生成带签名的 /files/ 链接，默认 2 小时有效。"""
    exp = int(time.time()) + max(60, int(ttl))
    return f"/files/{quote(Path(name).name)}?e={exp}&s={file_signature(name, exp)}"


def verify_file_signature(name: str, e: str, s: str) -> bool:
    try:
        exp = int(e)
    except Exception:
        return False
    if exp < time.time():
        return False
    return hmac.compare_digest(s or "", file_signature(name, exp))


def _classify(name, source, folder_kind=""):
    """归类。优先按扩展名，扩展名认不出时用目录类型兜底（图片目录里的一定是图片）。"""
    ext = Path(name).suffix.lower()
    if ext in IMG_EXT:
        return "original_image" if source == "upload" else "generated_image"
    if source == "upload":
        if ext in AUDIO_EXT:
            return "voice_sample"
        if ext in VIDEO_EXT:
            return "original_video"
        return "original_image" if folder_kind == "image" else "other"
    if ext in AUDIO_EXT:
        return "generated_audio"
    low = name.lower()
    if "tts" in low or "doubao" in low or "eleven" in low or "fish" in low or "audio" in low:
        return "generated_audio"
    return "generated_image" if folder_kind == "image" else "generated_video"


def _safe_path(path_str):
    """路径必须在允许根目录内，否则拒绝（防误删/穿越）。"""
    try:
        p = Path(path_str).resolve()
    except Exception:
        return None
    for root in allowed_roots():
        try:
            p.relative_to(root)
            return p
        except ValueError:
            continue
    return None


def _in_use(p: Path):
    """判断文件是否仍被使用：最近 60 秒内访问/生成的文件保护。
    2026-12-08 修：中间文件（_ 开头）不再永久豁免，否则剪辑碎片永远清不掉；
    改由 direct_api.is_scrap_file 精确识别中间产物，超过保护期统一删除。"""
    try:
        age = time.time() - p.stat().st_mtime
        return age < 60
    except Exception:
        return False


@router.get("/whoami")
def whoami():
    """串台诊断（2026-12-07）：浏览器直接打开，看当前请求解析出的身份和数据目录。

    正常情况：每个登录账号的 phone 不同、key = 自己手机号、dirs 都在自己手机号目录下。
    若 phone 是空串 → 登录 Cookie 没送达（域名不一致 / CDN 剥 Cookie）；
    若 phone 不同但仍看到别人素材 → CDN 在按 URL 缓存接口响应。
    """
    import user_ctx as U
    key = U.user_key()
    try:
        vu, vo = U.dirs()
        iu, io = U.img_dirs()
        dirs_s = [str(x) for x in (vu, vo, iu, io)]
    except Exception as e:
        dirs_s = [f"目录解析错误：{e}"]
    return {"ok": True, "version": "2026-12-07b", "phone": U.CURRENT_PHONE.get(),
            "admin": bool(U.CURRENT_ADMIN.get()), "key": key, "dirs": dirs_s}


_LAST_ASSETS_ERROR = {"ts": 0, "error": "", "trace": ""}


@router.get("/assets")
def assets():
    """列出所有文件资产（带兜底：任何异常都不返回 500，诊断见 /ctl/wb/diag）。"""
    global _LAST_ASSETS_ERROR
    try:
        # 列表前兜底清一次「有字幕成片还留着无字幕中间版」的重复视频（历史遗留）。
        # protect=0：用户打开作品列表就是要看干净结果，孤儿中间版立即清，不留保护期。
        try:
            import direct_api as _DA
            _DA.purge_orphan_dubbed(_out(), protect=0)
            # 顺手清拟合音频（doubao_tts_xxx_fit.mp3 / lsfit_*.mp3）等剪辑碎片，
            # 这类文件永远不会被用户选用，却又会在「配音音频」里占一条，看着像"多生成了一份"。
            _DA.purge_scraps(_out(), protect=120)
        except Exception:
            pass
        return _assets_impl()
    except Exception as e:
        try:
            import traceback
            _LAST_ASSETS_ERROR = {"ts": int(time.time()),
                                  "error": f"{type(e).__name__}: {e}",
                                  "trace": traceback.format_exc()[-2500:]}
        except Exception:
            pass
        return []


@router.get("/diag")
def diag():
    """素材库自检：看 assets 最近一次异常，便于线上定位 500。"""
    return {"ok": True, "version": "2026-12-07c",
            "last_assets_error": _LAST_ASSETS_ERROR}


def _assets_impl():
    """列出所有文件资产并分类（视频根 + 图片根，共 4 个目录）；生成结果附带云端剩余保留时间。"""
    items = []
    out_ttl = _env_int("WB_OUTPUT_TTL_HOURS", 168) * 3600
    up_ttl = _env_int("WB_UPLOAD_TTL_HOURS", 168) * 3600
    seen = set()   # 目录回落成同一个时（如都没权限），避免同一文件列两遍
    for source, cls, folder in all_folders():
        if not folder.exists():
            continue
        for f in folder.iterdir():
            if not f.is_file() or f.name.startswith("."):
                continue
            # 中间碎片不是作品：拟合音频、切片、拼接文件等永不出现在「我的作品」。
            # 物理清理由定时任务负责，这里再兜一层，避免任务尚未清理时用户看到重复配音。
            try:
                import direct_api as _DAPI
                if _DAPI.is_scrap_file(f.name):
                    continue
            except Exception:
                pass
            try:
                st = f.stat()
                rp = str(f.resolve())
            except OSError:
                continue
            if rp in seen:
                continue
            seen.add(rp)
            row = {
                "path": str(f), "name": f.name, "size": st.st_size,
                "mtime": st.st_mtime, "source": source,
                "kind": _classify(f.name, source, cls),
                "in_use": _in_use(f),
            }
            if source == "generated":
                dl = _downloaded_at(f.name)
                # 下载过也照样保留满 7 天（客户可能换设备再下，不能提前删）
                left = (st.st_mtime + out_ttl) - time.time()
                row["downloaded"] = bool(dl)
                row["keep_left"] = max(0, int(left))
                row["keep_min"] = int(round(max(0, left) / 60))
                row["keep_days"] = round(max(0, left) / 86400, 1)
            elif source == "upload":
                # 上传素材同样只保留 7 天（声音样本除外，克隆要反复用）
                if f.suffix.lower() in AUDIO_EXT:
                    row["keep_left"] = -1          # -1 = 长期保留
                    row["keep_days"] = -1
                else:
                    left = (st.st_mtime + up_ttl) - time.time()
                    row["keep_left"] = max(0, int(left))
                    row["keep_min"] = int(round(max(0, left) / 60))
                    row["keep_days"] = round(max(0, left) / 86400, 1)
            items.append(row)
    items.sort(key=lambda x: -x["mtime"])
    # 文案记录也作为资产的一类
    scripts = _read_scripts()
    for s in scripts:
        items.append({
            "id": s.get("id"), "name": s.get("keywords") or "未命名文案",
            "text": (s.get("text") or "")[:200], "size": len((s.get("text") or "").encode()),
            "mtime": s.get("ts", 0), "source": "script", "kind": "script", "in_use": False,
        })
    return items


@router.get("/library")
def library():
    """素材库：当前用户自己的全部素材（视频 / 图片 / 音频），含分组统计与磁盘根路径。

    - 视频/音频根：/data/www/mp4/<手机号>/{uploads,outputs}
    - 图片根：    /data/www/image/<手机号>/{uploads,outputs}
    """
    rows = [x for x in assets() if x.get("kind") != "script"]
    groups = {"video": [], "image": [], "audio": []}
    for r in rows:
        k = r.get("kind") or ""
        if k in ("original_video", "generated_video"):
            groups["video"].append(r)
        elif k in ("original_image", "generated_image"):
            groups["image"].append(r)
        elif k in ("generated_audio", "voice_sample"):
            groups["audio"].append(r)
    def pack(lst):
        return {"count": len(lst), "bytes": sum(int(x.get("size") or 0) for x in lst)}
    try:
        import user_ctx as U
        rv, ri = str(U.video_root()), str(U.image_root())
    except Exception:
        rv, ri = str(UPLOAD_DIR.parent), str(UPLOAD_DIR.parent)
    return {
        "ok": True,
        "roots": {"video": rv, "image": ri},
        "paths": {"video_upload": str(_up()), "video_output": str(_out()),
                  "image_upload": str(_img_up()), "image_output": str(_img_out())},
        "counts": {"video": pack(groups["video"]), "image": pack(groups["image"]),
                   "audio": pack(groups["audio"]),
                   "total": len(rows), "total_bytes": sum(int(x.get("size") or 0) for x in rows)},
        "videos": groups["video"], "images": groups["image"], "audio": groups["audio"],
    }


class DeleteBody(BaseModel):
    kind: str  # file | script
    path: str = ""
    id: str = ""
    force: bool = False   # 用户在界面上确认过的删除：跳过「刚生成 60 秒」保护


@router.post("/delete")
def delete_asset(body: DeleteBody):
    """真实删除：磁盘文件 + 记录。前端必须先二次确认。"""
    if body.kind == "script":
        scripts = _read_scripts()
        before = len(scripts)
        scripts = [s for s in scripts if str(s.get("id")) != str(body.id)]
        if len(scripts) == before:
            raise HTTPException(404, "文案记录不存在")
        _write_scripts(scripts)
        return {"ok": True, "deleted": "script", "id": body.id}

    p = _safe_path(body.path)
    if p is None:
        raise HTTPException(400, "路径不在允许目录内，拒绝删除")
    if not p.exists() or not p.is_file():
        raise HTTPException(404, "文件不存在")
    if _in_use(p) and not body.force:
        raise HTTPException(423, "该文件刚生成/可能正在被任务使用，等 1 分钟再删，或点「强制删除」")
    try:
        p.unlink()
    except Exception as e:
        raise HTTPException(500, f"删除失败: {e}")
    # 清理可能残留的空临时文件
    return {"ok": True, "deleted": "file", "path": str(p)}


class DeleteManyBody(BaseModel):
    items: list  # [{kind, path, id}]


@router.post("/delete-many")
def delete_many(body: DeleteManyBody):
    """批量真实删除；返回每项结果，失败的不影响其他。"""
    results = []
    for it in body.items:
        try:
            results.append(delete_asset(DeleteBody(**it)))
        except HTTPException as e:
            results.append({"ok": False, "error": e.detail, **it})
    return results


@router.get("/download/{name}")
def download_and_purge(name: str):
    """下载（记录"已下载"，便于统计；文件统一保留 7 天，到期由定时任务回收）。"""
    from fastapi.responses import FileResponse as FR
    base = Path(name).name
    target, source = None, None
    # 视频根/图片根都要找，否则从素材库下载图片会 404
    order = [(_out(), "generated"), (_img_out(), "generated"),
             (_up(), "upload"), (_img_up(), "upload")]
    for folder, tag in order:
        cand = folder / base
        try:
            if cand.is_file():
                target, source = cand, tag
                break
        except Exception:
            continue
    if target is None:
        best, best_tag = None, None
        for folder, tag in order:
            try:
                cands = [f for f in folder.glob("*" + glob.escape("_" + base)) if f.is_file()]
            except Exception:
                cands = []
            if cands:
                best = max(cands, key=lambda f: f.stat().st_mtime)
                best_tag = tag
                break
        target, source = best, best_tag
    if target is None:
        raise HTTPException(404, "文件不存在或已被清理")

    if source == "generated":
        _mark_downloaded(target.name)
        try:
            with open(DL_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": int(time.time()), "name": target.name,
                                    "size": target.stat().st_size,
                                    "action": "downloaded"},
                                   ensure_ascii=False) + "\n")
        except Exception:
            pass
    return FR(target, filename=target.name)


@router.get("/file-url")
def file_url(name: str, ttl: int = 7200):
    """返回带签名的临时文件链接（给腾讯云口型同步这类外部 API 拉取用）。
    普通浏览器预览直接走 /files/xxx（登录 Cookie 即可），不需要签名。"""
    base = Path(name).name
    ok = (_out() / base).is_file() or (_up() / base).is_file()
    if not ok:
        for f in _up().glob("*" + glob.escape("_" + base)):
            if f.is_file():
                ok = True
                break
    if not ok:
        raise HTTPException(404, "文件不存在")
    return {"ok": True, "url": signed_file_url(base, ttl=ttl), "expires_in": ttl}


# ---------- 云端自动清理：下载完的、过期的作品不留存 ----------

def _env_int(name, default):
    try:
        v = os.environ.get(name)
        if v:
            return int(float(v))
    except Exception:
        pass
    return default


def cleanup_once(force: bool = False):
    """清理过期文件：生成作品 / 上传素材统一只保留 7 天（2026-12-08 用户要求：
    全站所有用户素材 7 天到期自动删除，声音样本也不再长期保留）。
    force=True 时忽略保留期，清空所有生成结果。"""
    out_ttl = _env_int("WB_OUTPUT_TTL_HOURS", 168) * 3600   # 生成作品保留 7 天
    up_ttl = _env_int("WB_UPLOAD_TTL_HOURS", 168) * 3600    # 上传素材保留 7 天
    keep = keep_seconds()
    now = time.time()
    removed = []
    for folder, ttl, key in ((_out(), out_ttl, "generated"), (_up(), up_ttl, "upload"),
                             (_img_out(), out_ttl, "generated"), (_img_up(), up_ttl, "upload")):
        if not folder.exists():
            continue
        for f in folder.iterdir():
            if not f.is_file() or f.name.startswith("."):
                continue
            try:
                st = f.stat()
                age = now - st.st_mtime
            except OSError:
                continue
            if age < keep:          # ① 10 分钟保护期：force 也不动
                continue
            if _in_use(f):
                continue
            if key == "generated":
                if age < out_ttl and not force:   # 统一按 7 天保留
                    continue
            elif age < ttl and not force:
                continue
            try:
                size = f.stat().st_size
                f.unlink()
                removed.append({"name": f.name, "size": size, "type": key,
                                "age_hours": round(age / 3600, 1)})
            except OSError:
                pass
    if removed:
        try:
            with open(CLEAN_LOG, "a", encoding="utf-8") as fp:
                fp.write(json.dumps({"ts": int(time.time()), "removed": removed},
                                    ensure_ascii=False) + "\n")
        except Exception:
            pass
    return removed


def cleanup_all_users(hours: int = 0):
    """全站清理：遍历每一个账号目录，把超过保留期（默认 7 天）的素材/作品真删。

    与 cleanup_once 的区别：那个只处理"当前请求用户"；这个是给**定时任务**用的，
    不依赖登录态，逐个账号目录扫。只删 uploads / outputs 里的文件，不动目录结构。
    """
    keep_h = int(hours or _env_int("WB_PURGE_HOURS", 168))
    keep = max(keep_h, 1) * 3600
    protect = keep_seconds()          # 刚生成 10 分钟内的文件不碰
    now = time.time()
    removed = []
    try:
        import user_ctx as U
        roots = [U.video_root(), U.image_root()]
    except Exception:
        roots = []
    for root in roots:
        try:
            if not root.exists():
                continue
            users = [d for d in root.iterdir() if d.is_dir()]
        except Exception:
            continue
        for ud in users:
            for sub in ("uploads", "outputs"):
                folder = ud / sub
                if not folder.is_dir():
                    continue
                for f in folder.iterdir():
                    if not f.is_file() or f.name.startswith("."):
                        continue
                    try:
                        st = f.stat()
                        age = now - st.st_mtime
                    except OSError:
                        continue
                    if age < keep or age < protect:
                        continue
                    if _in_use(f):
                        continue
                    try:
                        size = st.st_size
                        f.unlink()
                        removed.append({"phone": ud.name, "name": f.name, "size": size,
                                        "type": sub, "age_hours": round(age / 3600, 1)})
                    except OSError:
                        pass
            # 剪辑中间碎片：不等 7 天，合成完成 2 分钟后即可删（不占用户 3G 空间）
            if sub == "outputs":
                try:
                    import direct_api as _D
                    _c, _b, _names = _D.purge_scraps(folder, protect=120)
                    for _n in _names:
                        removed.append({"phone": ud.name, "name": _n, "size": 0,
                                        "type": "scrap", "age_hours": 0})
                except Exception:
                    pass
    if removed:
        try:
            with open(CLEAN_LOG, "a", encoding="utf-8") as fp:
                fp.write(json.dumps({"ts": int(time.time()), "auto": True,
                                     "removed": removed}, ensure_ascii=False) + "\n")
        except Exception:
            pass
    return removed


@router.post("/cleanup")
def cleanup_now():
    """手动触发清理（等同定时清理，但立刻执行）。"""
    removed = cleanup_once()
    return {"ok": True, "removed": removed, "count": len(removed),
            "freed_mb": round(sum(r["size"] for r in removed) / 1048576, 2)}


@router.get("/purge-log")
def purge_log(limit: int = 50):
    """查看"已下载即删 / 自动清理"记录，让删除行为可追溯。"""
    rows = []
    for fp, kind in ((DL_LOG, "downloaded"), (CLEAN_LOG, "auto-clean")):
        if not fp.exists():
            continue
        try:
            for line in fp.read_text(encoding="utf-8", errors="ignore").splitlines()[-limit:]:
                if line.strip():
                    d = json.loads(line)
                    d["kind"] = kind
                    rows.append(d)
        except Exception:
            pass
    rows.sort(key=lambda x: -x.get("ts", 0))
    return rows[:limit]


def _cleanup_loop():
    """后台常驻：每小时清一次过期作品，避免服务器越堆越满。"""
    while True:
        try:
            if os.environ.get("WB_AUTO_CLEAN", "1") not in ("0", "false", "off"):
                cleanup_once()
        except Exception:
            pass
        time.sleep(300)


try:
    _th = threading.Thread(target=_cleanup_loop, name="wb-cleanup", daemon=True)
    _th.start()
except Exception:
    pass


@router.post("/session-reset")
def session_reset():
    """会话重置（前端已不再自动调用，仅保留接口）。

    ⚠ 重要变更：上传的素材属于「我的素材库」，这里**不再删除任何素材文件**，
    只清理抽帧等临时中间文件。素材只能由用户在素材库里主动删除，避免刷新页面误删。
    """
    deleted = []
    for folder in (_up() / "_frame_cache", _img_up() / "_frame_cache"):
        if not folder.exists():
            continue
        try:
            for f in folder.iterdir():
                if f.is_file():
                    try:
                        f.unlink()
                        deleted.append(f.name)
                    except OSError:
                        pass
        except OSError:
            pass
    return {"ok": True, "deleted": deleted, "kept": ["素材库文件已保留（改由用户在素材库手动删除）"]}


@router.post("/clear-all")
def clear_all(force: bool = True):
    """把当前账号「我的作品」这一页全清空：上传素材 + 生成的成片 + 配音音频 + 声音样本 + 文案记录。

    只在自己账号的目录里操作：
      /data/www/mp4/<手机号>/uploads   上传的视频、声音样本
      /data/www/mp4/<手机号>/outputs   生成的成片（mp4）、配音（mp3）、对齐中间文件
      /data/www/image/<手机号>/uploads 上传的图片
      /data/www/mp4/<手机号>/scripts.json 文案记录
    别人的目录一律不碰；账号根目录本身不删，只删里面的文件。
    克隆出来的音色 ID（S_xxx）存在用户配置里，不在文件系统，所以清空后仍可继续用。
    """
    stats, skipped = {}, []
    targets = [("视频/声音素材", _up()), ("成片与配音", _out()), ("图片素材", _img_up())]
    for label, folder in targets:
        n = 0
        try:
            if folder.exists():
                for f in sorted(folder.rglob("*")):
                    if not f.is_file() or f.name.startswith("."):
                        continue
                    try:
                        f.unlink()
                        n += 1
                    except Exception as e:
                        skipped.append(f"{f.name}（{e}）")
        except Exception as e:
            skipped.append(f"{label}：（{e}）")
        stats[label] = n
    # 文案记录
    try:
        sf = _scripts_file()
        if sf.exists() and sf.is_file():
            sf.unlink()
            stats["文案记录"] = 1
        else:
            stats["文案记录"] = 0
    except Exception as e:
        skipped.append(f"文案记录：（{e}）")
    return {"ok": True, "stats": stats, "deleted": sum(stats.values()),
            "skipped": skipped, "count": sum(stats.values())}


@router.post("/clear-originals")
def clear_originals(force: bool = False):
    """一键清理当前账号上传的原始视频：真实删除，不动生成结果。

    force=False（默认）：60 秒内刚上传的跳过，防止删掉正在被任务使用的素材；
    force=true：用户已二次确认「包括刚上传的」，全部真删。
    只删当前账号自己的目录（_up()），别人的素材一律不碰。
    """
    video_ext = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
    deleted, skipped = [], []
    folder = _up()
    if folder.exists():
        for f in sorted(folder.iterdir()):
            if not f.is_file() or f.suffix.lower() not in video_ext:
                continue
            if not force and _in_use(f):
                skipped.append(f.name)
                continue
            try:
                f.unlink()
                deleted.append(f.name)
            except Exception as e:
                skipped.append(f"{f.name}（{e}）")
    return {"ok": True, "deleted": deleted, "skipped": skipped,
            "count": len(deleted), "forced": bool(force)}


@router.post("/clean-audio-junk")
def clean_audio_junk(all: bool = False):
    """清理「空配音」残渣：时长 < 0.5 秒的 TTS 文件（历史上探测/失败调用留下的 7KB 空音频）。

    只动当前账号的生成结果目录里**音频**文件，正常配音（≥0.5 秒）一律不删；
    没装 ffprobe 时退化为按大小判断（< 12KB 视为空）。

    all=True：清除该目录下**所有**配音音频（含 >0.5 秒的正常合成配音），
    供「清理配音」按钮一键清干净。声音样本在 uploads 目录、视频成片是 mp4，
    都不在本接口的扫描范围，绝不会被误删。
    """
    import subprocess
    deleted, skipped, freed = [], [], 0

    def _dur(p):
        try:
            import direct_api as DA
            r = subprocess.run([DA.ffprobe_bin(), "-v", "error", "-show_entries",
                                "format=duration", "-of", "default=nw=1:nk=1", str(p)],
                               capture_output=True, text=True, timeout=20)
            return float((r.stdout or "0").strip() or 0)
        except Exception:
            return None

    for folder in (_out(),):
        if not folder.exists():
            continue
        for f in list(folder.iterdir()):
            if not f.is_file() or f.suffix.lower() not in AUDIO_EXT:
                continue
            try:
                sz = f.stat().st_size
            except OSError:
                continue
            if _in_use(f):
                skipped.append(f.name)
                continue
            # all=False：只删「空」残渣（时长 <0.5s / 大小 <12KB）
            # all=True ：不判时长，目录里的配音音频全部清除（含正常合成配音）
            if not all:
                dur = _dur(f)
                junk = (dur is not None and dur < 0.5) or (dur is None and sz < 12 * 1024)
                if not junk:
                    continue
            try:
                f.unlink()
                deleted.append(f.name)
                freed += sz
            except Exception as e:
                skipped.append(f"{f.name}（{e}）")
    return {"ok": True, "deleted": deleted, "skipped": skipped,
            "count": len(deleted), "freed": freed,
            "mode": "all" if all else "junk"}


@router.post("/clear-outputs")
def clear_outputs(force: bool = False):
    """一键清空本账号的「生成结果」：outputs（视频根 + 图片根）里自己的成片全删。

    - 只动当前账号自己的 outputs，别人的一律不碰；uploads（原始素材）也不动
    - force=false：跳过最近 60 秒内生成 / 正被任务使用的文件（防误删生成中的产物）
    - force=true：用户已二次确认，全部真删
    """
    deleted, skipped = [], []
    for folder in (_out(), _img_out()):
        if not folder.exists():
            continue
        for f in sorted(folder.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            if not force and _in_use(f):
                skipped.append(f.name)
                continue
            try:
                f.unlink()
                deleted.append(f.name)
            except Exception as e:
                skipped.append(f"{f.name}（{e}）")
    return {"ok": True, "deleted": deleted, "skipped": skipped,
            "count": len(deleted), "forced": bool(force)}


@router.post("/clear-uploads")
def clear_uploads(force: bool = True, with_audio: bool = False):
    """一键清理「预传素材」：把本账号上传的视频/图片删掉，方便从头再来。

    - 只动当前账号自己的 uploads（视频根 + 图片根），别人的一律不碰
    - 声音样本（uploads 里的 mp3/wav）始终保留——克隆音要反复用
    - with_audio=True（视频制作页「重置」按钮）：额外删掉 outputs 里生成的配音音频
      （文字转语音 doubao_tts_*.mp3 等），但视频成片保留；不传则生成结果一律不动
    - force 默认 True：客户点这个就是要清干净，包括刚上传的
    """
    media_ext = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
                 ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")
    deleted, skipped = [], []
    for folder in (_up(), _img_up()):
        if not folder.exists():
            continue
        for f in sorted(folder.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            if f.suffix.lower() not in media_ext:
                continue        # 声音样本（mp3/wav 等）保留，克隆要复用
            if not force and _in_use(f):
                skipped.append(f.name)
                continue
            try:
                f.unlink()
                deleted.append(f.name)
            except Exception as e:
                skipped.append(f"{f.name}（{e}）")
    # 重置按钮：连「文字转语音生成的配音音频」一起删；只删音频，视频成片不动
    if with_audio:
        for folder in (_out(), _img_out()):
            if not folder.exists():
                continue
            for f in sorted(folder.iterdir()):
                if not f.is_file() or f.name.startswith("."):
                    continue
                if f.suffix.lower() not in AUDIO_EXT:
                    continue    # 非音频（视频成片）一律保留
                if not force and _in_use(f):
                    skipped.append(f.name)
                    continue
                try:
                    f.unlink()
                    deleted.append(f.name)
                except Exception as e:
                    skipped.append(f"{f.name}（{e}）")
    return {"ok": True, "deleted": deleted, "skipped": skipped,
            "count": len(deleted), "forced": bool(force), "with_audio": bool(with_audio)}


@router.get("/storage")
def storage():
    """存储占用统计（真实磁盘数据）+ 本账号 3G 虚拟配额进度。"""
    def size_of(folder):
        total = 0
        count = 0
        if folder.exists():
            for f in folder.rglob("*"):
                if f.is_file():
                    total += f.stat().st_size
                    count += 1
        return {"bytes": total, "files": count}
    ups, imgs, gen, geni = size_of(_up()), size_of(_img_up()), size_of(_out()), size_of(_img_out())
    used = ups["bytes"] + imgs["bytes"] + gen["bytes"] + geni["bytes"]
    try:
        quota = int(os.environ.get("WB_USER_QUOTA_MB", "3072") or 3072) * 1024 * 1024
    except Exception:
        quota = 3072 * 1024 * 1024
    pct = (used / quota * 100) if quota > 0 else 0
    return {
        "uploads": ups,
        "images": imgs,
        "generated": gen,
        "generated_images": geni,
        "scripts": {"bytes": _scripts_file().stat().st_size if _scripts_file().exists() else 0, "files": len(_read_scripts())},
        "quota": {"bytes": quota, "used": used, "free": max(0, quota - used),
                  "percent": round(min(100.0, pct), 1),
                  "full": bool(quota > 0 and used >= quota * 0.95),
                  "over": bool(quota > 0 and used >= quota)},
        "disk": (lambda s: {"total": s.total, "used": s.used, "free": s.free})(shutil.disk_usage(ROOT)),
    }


def _scripts_file() -> Path:
    """文案记录按账号存：/data/www/mp4/<手机号>/scripts.json（旧全局文件不再显示）。"""
    try:
        import user_ctx as U
        k = U.user_key()
        if k and k != "_shared":
            d = U.video_root() / k
            d.mkdir(parents=True, exist_ok=True)
            return d / "scripts.json"
    except Exception:
        pass
    return SCRIPTS_FILE


def _read_scripts():
    f = _scripts_file()
    if not f.exists():
        return []
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_scripts(rows: list):
    try:
        _scripts_file().write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
    except Exception:
        pass


class ScriptBody(BaseModel):
    id: str = ""
    keywords: str = ""
    text: str = ""
    language: str = "zh"
    ts: int = 0


@router.get("/scripts")
def scripts_list():
    return _read_scripts()


@router.post("/script/save")
def script_save(body: ScriptBody):
    scripts = _read_scripts()
    sid = body.id or str(int(time.time() * 1000))
    rec = {"id": sid, "keywords": body.keywords, "text": body.text,
           "language": body.language, "ts": body.ts or int(time.time())}
    found = False
    for i, s in enumerate(scripts):
        if str(s.get("id")) == sid:
            scripts[i] = rec
            found = True
            break
    if not found:
        scripts.insert(0, rec)
    _write_scripts(scripts)
    return {"ok": True, "id": sid}


@public_router.get("/files/{name}")
def public_file(name: str, e: str = "", s: str = ""):
    """对外文件服务：把 uploads / outputs 的文件以公网 URL 暴露，
    供腾讯云口型同步等 API 拉取（本地文件没有公网 URL 时用它），也供前端预览/下载。

    隔离规则（三层）：
    - 已登录用户：只在自己目录里找（拿别人的文件名也 404）
    - 无登录态：必须带系统签发的签名链接（?e=&s=），否则 401
      —— 以前匿名请求会在所有用户目录里找同名文件，等于谁猜到名字就能看别人的片子
    - 外部服务（口型同步等）调用一律用 signed_file_url() 生成的链接
    """
    from fastapi.responses import FileResponse as FR
    base = Path(name).name
    if not base:
        raise HTTPException(404, "文件不存在")
    folders = [_up(), _out(), _img_up(), _img_out()]

    # 无登录上下文 = 外部服务用签名链接来拉：必须验签，且只在有归属的目录里找
    cross = False
    try:
        import user_ctx as _U
        cross = not (_U.CURRENT_PHONE.get() or "").strip()
        is_admin = bool(_U.CURRENT_ADMIN.get())
        if cross and not is_admin and not verify_file_signature(base, e, s):
            raise HTTPException(401, "未登录访问需要有效的签名链接")
        if cross:
            for root in (_U.video_root(), _U.image_root()):
                try:
                    subs = list(root.iterdir())
                except Exception:
                    continue
                for sub in subs:
                    if sub.is_dir() and sub.name != "_shared":
                        folders += [sub / "uploads", sub / "outputs"]
    except Exception:
        pass

    target = None
    hits = []
    for folder in folders:
        try:
            cand = folder / base
            if cand.is_file():
                hits.append(cand)
                if not cross:
                    break
        except Exception:
            continue
    if hits:
        # 跨用户查找时同名文件可能有多份：取最新的一份，保证结果确定
        # （签名链接是系统刚为某个文件生成的，一定是最新那个）
        target = max(hits, key=lambda f: f.stat().st_mtime) if cross else hits[0]
    if target is None:
        # 模糊匹配「*_原名」（/ctl/upload 存盘带时间戳前缀），取最新的一份
        suffix = "_" + base
        cands = []
        for folder in folders:
            try:
                cands += [f for f in folder.glob("*" + glob.escape(suffix)) if f.is_file()]
            except Exception:
                continue
        if cands:
            target = max(cands, key=lambda f: f.stat().st_mtime)
    if target is None:
        raise HTTPException(404, "文件不存在")
    media = {
        ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
        ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
        ".aac": "audio/aac", ".ogg": "audio/ogg", ".flac": "audio/flac",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif",
    }.get(target.suffix.lower())
    return FR(str(target), media_type=media)


@router.get("/lock-status")
def lock_status():
    """工作台总开关状态（只读，含自定义提示文字）。
    开关只由服务器脚本 switch.sh 控制（创建/删除 .workbench_lock 锁文件），
    故意不提供 HTTP 切换接口——防止别人拿到网址就能自己解锁。
    锁定时不影响本状态查询。"""
    locked = (ROOT / ".workbench_lock").exists()
    msg = ""
    if locked:
        try:
            msg = (ROOT / ".workbench_lock_msg").read_text(encoding="utf-8", errors="ignore").strip()
        except Exception:
            msg = ""
    return {"locked": locked, "message": msg or "系统维护中，请稍后再来"}


@router.get("/model-health")
def model_health():
    """多模型链路健康状态（给后台/自检用）：哪家冷却中、最近切了谁、还剩多少秒恢复。"""
    try:
        import llm_router as R
        return R.health()
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@router.get("/services")
def services():
    """各服务配置状态（布尔），不暴露 Key。兼容旧前端调用。"""
    import cn_services as CN
    st = CN.service_status()
    labels = {
        "deepseek": "DeepSeek（文案生成）",
        "doubao": "豆包语音（配音/克隆）",
        "tencent": "腾讯云数智人（口型同步）",
        "volc_mediakit": "火山 MediaKit（口型备用）",
        "elevenlabs": "ElevenLabs（备用）",
        "fish": "Fish Audio（备用）",
        "kling": "可灵（备用）",
    }
    out = {k: {"name": labels.get(k, k), "configured": bool(v)} for k, v in st.items()}
    # 声音复刻（约 138 元/个的预付费音色槽位）是否允许：默认关闭。
    # 前端据此把「克隆此声音」挡在请求之前，不让用户误触产生费用。
    try:
        out["_flags"] = {"clone_allowed": bool(CN._allow_clone())}
    except Exception:
        out["_flags"] = {"clone_allowed": False}
    return out


@router.get("/providers")
def providers():
    """模型接口对接清单（只读）：公司/用途/接口地址/申请注册/配置状态。
    唯一登记处在后端 model_providers.py，前端只展示，不提供编辑、不含任何 Key 明文。"""
    import model_providers as MP
    return MP.catalog()


# ==================== 配音与声音（克隆声音管理 + 配音生成，全部真实调用）====================
# 旧版：所有账号共用一个文件（会串台），只保留给迁移用
VOICES_FILE = ROOT / "workbench_voices.json"

LANG_NAMES = {
    "zh": "中文", "yue": "粤语", "en": "英语", "ja": "日语", "ko": "韩语",
    "de": "德语", "fr": "法语", "es": "西班牙语", "pt": "葡萄牙语", "it": "意大利语",
    "ru": "俄语", "ar": "阿拉伯语", "hi": "印地语", "id": "印尼语", "vi": "越南语",
    "th": "泰语", "tr": "土耳其语", "ms": "马来语", "fil": "菲律宾语",
    "pl": "波兰语", "hu": "匈牙利语",
}


def _voices_file() -> Path:
    """每个账号自己的克隆音记录：/data/www/mp4/<手机号>/voices.json。

    以前是全局一个 workbench_voices.json，A 用户克隆的声音会出现在 B 的
    「口播声音」里 —— 现在按账号分开存，删除也只影响本人。
    """
    try:
        import user_ctx as U
        k = U.user_key()
        if k and k != "_shared":
            d = U.video_root() / k
            d.mkdir(parents=True, exist_ok=True)
            return d / "voices.json"
    except Exception:
        pass
    return VOICES_FILE


def _voice_key() -> str:
    """当前账号标识（手机号）；管理员/未登录为 _shared。"""
    try:
        import user_ctx as U
        return U.user_key()
    except Exception:
        return "_shared"


def _archive_orphans(f: Path, items: list):
    """把「没有归属」的旧克隆音挪到 voices.legacy.json 备份（前台不再显示，可人工找回）。"""
    if not items:
        return
    try:
        af = f.with_name("voices.legacy.json")
        old = []
        if af.exists():
            try:
                old = json.loads(af.read_text(encoding="utf-8")) or []
            except Exception:
                old = []
        if not isinstance(old, list):
            old = []
        old.extend(items)
        af.write_text(json.dumps(old, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _read_voices() -> list:
    """只返回**属于当前账号**的克隆音。

    归属规则（防止串台）：
    - 记录里 owner 等于当前手机号 → 显示
    - owner 是别人 → 不显示（也不动人家的数据）
    - 没有 owner（旧版写入的公共记录）→ 不显示，并归档到 voices.legacy.json
    管理员（_shared）不过滤，方便排查。
    """
    f = _voices_file()
    key = _voice_key()
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        data = None
    if not isinstance(data, list):
        data = _migrate_legacy_voices() if f != VOICES_FILE else []
    rows = [v for v in (data or []) if isinstance(v, dict) and v.get("voice_type")]
    if key == "_shared":
        return rows
    mine, orphan = [], []
    for v in rows:
        ow = str(v.get("owner") or "").strip()
        if not ow:
            orphan.append(v)
        elif ow == key:
            mine.append(v)
    if orphan:
        _archive_orphans(f, orphan)
        try:
            _write_voices(mine)      # 库里清掉无主记录，只留自己的
        except Exception:
            pass
    return mine


def _migrate_legacy_voices() -> list:
    """旧版全局记录（workbench_voices.json）默认**不认领、不显示** —— 没有归属就是无主资源。

    确实要归给某个账号时，在 .env 里写 WB_VOICES_LEGACY_OWNER=手机号，
    只有这个账号访问时才把旧记录迁给他（迁完旧文件改名，只发生一次）。
    """
    want = (os.environ.get("WB_VOICES_LEGACY_OWNER") or "").strip()
    if not want or want != _voice_key():
        return []
    try:
        legacy = json.loads(VOICES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(legacy, list):
        return []
    legacy = [v for v in legacy if isinstance(v, dict) and v.get("voice_type")]
    if not legacy:
        return []
    for v in legacy:
        v["owner"] = want
    try:
        _write_voices(legacy)
        VOICES_FILE.replace(VOICES_FILE.with_name("workbench_voices.migrated.json"))
    except Exception:
        return []
    return legacy


def _write_voices(v):
    try:
        _voices_file().write_text(json.dumps(v, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
    except Exception as e:
        raise HTTPException(500, f"保存克隆声音记录失败: {e}")


@router.get("/voice/samples")
def voice_samples():
    """已上传的声音样本（uploads 里的音频），供克隆声音页展示：名称 + 删除/重新上传。"""
    items = []
    if _up().exists():
        for f in _up().iterdir():
            if f.is_file() and f.suffix.lower() in AUDIO_EXT and not f.name.startswith("."):
                items.append({"path": str(f), "name": f.name,
                              "size": f.stat().st_size, "mtime": f.stat().st_mtime})
    items.sort(key=lambda x: -x["mtime"])
    return items


class CloneBody(BaseModel):
    path: str          # 声音样本文件路径（voice/samples 返回的）
    name: str = ""     # 克隆声音名称（默认用文件名）
    language: str = "zh"  # 这个声音要念的语种（21 语种之一）


@router.post("/voice/clone")
def voice_clone(body: CloneBody):
    """用上传的声音样本真实调用豆包声音复刻创建克隆音色。
    成功后把音色记录持久化（voice_type/名称/语种/样本），后续配音直接用，无需手动填 ID。"""
    import cn_services as CN
    import idempotent as IDEM
    p = _safe_path(body.path)
    if p is None or not p.exists() or p.suffix.lower() not in AUDIO_EXT:
        raise HTTPException(400, "声音样本不存在或不是音频文件")
    if body.language not in LANG_NAMES:
        raise HTTPException(400, "不支持的语种代码: " + body.language)
    name = (body.name or p.stem or "我的声音").strip()[:30]
    k = IDEM.key("voice-clone", {"path": str(p), "name": name, "lang": body.language})
    cached, busy = IDEM.check(k)
    if cached is not None:
        # 自愈：缓存命中但声音记录已不在列表里（如重启/清理过记录文件）→ 自动补写，
        # 避免"提示克隆成功但列表看不到"的假成功。
        try:
            rec = dict(cached.get("voice") or {})
            rec["owner"] = rec.get("owner") or _voice_key()
            vt = rec.get("voice_type")
            if vt:
                vs = _read_voices()
                if not any(str(v.get("voice_type")) == str(vt) for v in vs):
                    vs.insert(0, rec)
                    _write_voices(vs)
        except Exception:
            pass
        return {**cached, "dedup": True}
    if busy or not IDEM.start(k):
        raise HTTPException(429, "这个样本正在克隆中，请勿重复点击")
    result = None
    try:
        r = CN.doubao_clone_voice(name, [str(p)])
        if not r.get("ok"):
            raise HTTPException(502, r.get("error") or "豆包克隆失败")
        rec = {"id": str(int(time.time() * 1000)), "voice_type": r["data"]["voice_type"],
               "name": name, "language": body.language, "sample": p.name,
               "ts": int(time.time()), "owner": _voice_key()}
        vs = _read_voices()
        vs.insert(0, rec)
        _write_voices(vs)
        result = {"ok": True, "voice": rec}
    finally:
        IDEM.finish(k, result)
    return result


@router.get("/voice/cloned")
def voice_cloned():
    """已克隆的声音列表（真实豆包克隆返回的音色记录）。
    历史记录没有 @clone@ 标记的，这里自动补上（内存层），保证后续配音能被
    识别成克隆音、绝不换成系统配音员；合成时由 cn_services.clone_real_id 剥离还原。"""
    import cn_services as CN
    rows = _read_voices()
    changed = False
    for v in rows:
        vt = str(v.get("voice_type") or "")
        if vt and not vt.startswith(CN.CLONE_PREFIX):
            v["voice_type"] = CN.CLONE_PREFIX + vt
            changed = True
    if changed:
        try:
            _write_voices(rows)
        except Exception:
            pass
    return rows


class ClonedDelBody(BaseModel):
    id: str


@router.post("/voice/cloned-delete")
def voice_cloned_delete(body: ClonedDelBody):
    """删除克隆声音记录（本地记录删除；豆包侧音色不再被引用）。"""
    vs = _read_voices()
    before = len(vs)
    vs = [v for v in vs if str(v.get("id")) != str(body.id)]
    if len(vs) == before:
        raise HTTPException(404, "克隆声音记录不存在")
    _write_voices(vs)
    return {"ok": True, "deleted": body.id}


def _prune_old_audios(keep_name: str):
    """替换式配音：删掉本账号输出目录里除 keep_name 外的所有配音音频。

    只动 outputs 里的音频文件（generated_audio）；声音样本在 uploads、视频成片是 .mp4，
    一律不碰。这样无论从哪个入口生成配音，账号里永远只保留最新一条，不会出现多份。
    """
    for folder in (_out(), _img_out()):
        if not folder.exists():
            continue
        for f in list(folder.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            if f.name == keep_name:
                continue
            if f.suffix.lower() in AUDIO_EXT:
                try:
                    f.unlink()
                except OSError:
                    pass


class VoiceTTSBody(BaseModel):
    text: str
    voice_type: str            # 克隆音色 ID 或预置音色（如 BV001_streaming）
    language: str = "zh"
    speed: float = 1.0
    text_language: str = ""    # 传入文字本身的语言（已是目标语则跳过翻译）
    video_s: float = 0.0       # 视频真实时长：翻译/合成前按此裁剪文本，保证配音≈视频长度


class FreeTTSBody(BaseModel):
    text: str                       # 要朗读的文字（译文或中文稿）
    language: str = "en"            # en/es/pt/zh...
    video_name: str = ""            # 传了按「视频时长-2.5 秒」控长
    voice: str = ""                 # 可选：edge 音色名
    name_hint: str = ""


@router.post("/free-tts")
def free_tts(body: FreeTTSBody):
    """🎙 免费机器朗读：把译文念成 mp3 —— 不调豆包、不扣积分、不复刻音色。

    生成的 mp3 落在本人 uploads 目录，返回文件名；前端把它当「客户原声」
    交给 /direct-dub 换音轨，整条链路 0 模型费用。
    通道：edge-tts（装了包就优先用，音质自然）→ Google 朗读（零依赖兜底）。
    """
    import free_tts as FT
    import direct_api as DA
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "没有可朗读的文字：请先生成文案或翻译")
    target = 0.0
    if body.video_name.strip():
        vp = DA._resolve_upload(body.video_name)
        if vp and vp.exists():
            try:
                vd = float(DA.media_duration_s(vp) or 0)
            except Exception:
                vd = 0.0
            if vd > 3:
                target = max(2.0, vd - 2.5)   # 与「精简到视频-2 秒」同一口径
    up = _up()
    up.mkdir(parents=True, exist_ok=True)
    name = "freevoice_%d.mp3" % int(time.time())
    res = FT.synth(text, lang=body.language, voice=body.voice,
                   target_s=target, out_path=str(up / name))
    if not res.get("ok"):
        raise HTTPException(500, res.get("error") or "免费朗读失败")
    return {"ok": True, "name": name, "duration_s": res.get("duration_s", 0),
            "engine": res.get("engine"), "chars": res.get("chars", 0),
            "target_s": round(target, 2), "note": res.get("note", ""),
            "cost": 0}


class DirectDubBody(BaseModel):
    video_name: str                 # uploads 里的原视频
    audio_name: str                 # 客户上传/选中的原声
    mix_original: float = 0.0       # 0=成片只留客户原声；0.25=再叠一层原视频声音
    subtitle: bool = False          # 需要字幕才开（要传 subtitle_text）
    subtitle_text: str = ""
    subtitle_size: int = 46
    subtitle_language: str = "zh"


@router.post("/direct-dub")
def direct_dub(body: DirectDubBody):
    """⚡ 免费直合：把客户自己预录的声音直接贴到视频上（纯 FFmpeg）。

    这条路径**不调任何模型**：不写文案、不翻译、不做语音合成、不克隆音色。
    因此 0 API 费用、0 字符费，画面流 copy 不重编码（画质/码率/帧率全不变），秒级出片。
    时长硬锁视频长度：原声短了补静音，长了淡出裁掉，绝不会「画面结束还有声音」。
    """
    import direct_api as DA
    if not body.video_name.strip():
        raise HTTPException(400, "请先选择原视频")
    if not body.audio_name.strip():
        raise HTTPException(400, "请先上传并选择客户原声")
    vp = DA._resolve_upload(body.video_name)
    ap = DA._resolve_upload(body.audio_name)
    if not vp or not vp.exists():
        raise HTTPException(400, f"原视频不存在：{body.video_name}")
    if not ap or not ap.exists():
        raise HTTPException(400, f"客户原声不存在：{body.audio_name}")
    if ap.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
        raise HTTPException(400, f"原声必须是音频文件（mp3/wav/m4a/aac/flac/ogg），收到 {ap.suffix}")

    out = _out() / f"dubbed_{int(time.time())}.mp4"
    rd = DA.ffmpeg_replace_audio(str(vp), str(ap), output_path=str(out),
                                 mix_original=float(body.mix_original or 0))
    if not rd.get("ok"):
        raise HTTPException(500, rd.get("error") or "音轨替换失败")
    final = Path(rd["data"]["output"])
    sub_note = ""
    if body.subtitle and body.subtitle_text.strip():
        rs = DA.call("ffmpeg_burn_subtitles",
                     {"video_path": str(final), "subtitle_text": body.subtitle_text,
                      "audio_path": str(ap), "language": body.subtitle_language or "zh",
                      "font_size": int(body.subtitle_size or 46), "position": "bottom"})
        if rs.get("ok") and rs["data"].get("output"):
            newp = Path(rs["data"]["output"])
            try:
                final.unlink()
            except OSError:
                pass
            final = newp
            sub_note = f" · 字幕 {rs['data'].get('segments', 0)} 条"
        else:
            sub_note = " · 字幕烧录失败（成片不受影响）"
    try:
        dur = round(DA.media_duration_s(final), 2)
    except Exception:
        dur = 0
    return {"ok": True, "output": final.name, "path": str(final),
            "bytes": final.stat().st_size if final.exists() else 0,
            "duration_s": dur, "voice_source": "customer_file",
            "audio": ap.name, "cost": 0, "note": "纯 FFmpeg 合成，未调用任何模型" + sub_note}


@router.post("/voice/tts")
def voice_tts(body: VoiceTTSBody):
    """配音生成（豆包语音合成，扣积分接口）。
    防重复扣积分：相同文案+音色+语速 15 分钟内直接复用上次音频，刷新/重试不再扣费。"""
    import cn_services as CN
    import idempotent as IDEM
    if not body.text.strip():
        raise HTTPException(400, "配音文案必填")
    if not body.voice_type:
        raise HTTPException(400, "voice_type 必填（克隆音色或预置音色）")
    k = IDEM.key("voice-tts", {"t": body.text, "v": body.voice_type,
                               "lang": body.language, "sp": round(float(body.speed), 2),
                               "vs": round(float(getattr(body, "video_s", 0) or 0), 2)})
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}
    if busy or not IDEM.start(k):
        raise HTTPException(429, "同样的配音正在生成中，请勿重复点击")
    result = None
    try:
        text_for_tts = body.text
        # 选了外语：先自动翻译成该国语言再合成（与「文字转语音·多国语音」同一条翻译链路）
        # 但如果传入的文案本身已经是目标语言（本页结果框已切译文），就不再重复翻译
        src_lang = (getattr(body, "text_language", "") or "").strip()
        if body.language and body.language != "zh" and src_lang != body.language:
            try:
                import app as APP
                tr = APP.script_translate({"text": body.text, "language": body.language,
                                           "video_s": float(getattr(body, "video_s", 0) or 0)})
                if tr.get("ok") and tr.get("text"):
                    text_for_tts = tr["text"]
            except Exception:
                pass  # 翻译失败按原文合成，不让配音直接失败
        # 音画时长对齐：按视频真实时长裁剪文本（含已是目标语/手写译文超长的情况）
        if float(getattr(body, "video_s", 0) or 0) > 0:
            try:
                import app as APP
                text_for_tts, _c, _e = APP.trim_translation_to_duration(
                    text_for_tts, body.language, float(body.video_s))
            except Exception:
                pass
        voice_for_tts = body.voice_type
        lang_param = None
        if body.language and body.language != "zh":
            spec_v = CN.DOUBAO_LANG_VOICE.get(body.language)
            if spec_v:
                # 语种参数对【所有】音色都要传：v3 靠 explicit_language 念外语。
                # 克隆音色也必须传，否则 v3 不知道念哪种语言 → 容易合成失败 → 被误判成
                # 需要兜底换系统配音员。音色本身永远保持用户所选：
                # - 模型音色(BV 1.0 小模型) → 换成该语种官方音色
                # - 克隆音色 / 2.0 大模型音色 → 保持原音色，只传语种
                lang_param = spec_v["language"]
                if any(body.voice_type == v["voice_type"] for v in CN.DOUBAO_VOICES):
                    voice_for_tts = spec_v["voice_type"]
                elif CN.is_clone_voice(body.voice_type):
                    voice_for_tts = body.voice_type   # 克隆音：音色不变，只加语种参数
        r = CN.doubao_tts(text_for_tts, voice_type=voice_for_tts,
                          speed=float(body.speed), language=lang_param)
        if not r.get("ok"):
            raise HTTPException(502, r.get("error") or "豆包语音合成失败")
        _out_name = Path(r["data"].get("output") or "").name
        # 替换式配音：只保留刚生成的这条，删掉本账号输出目录里的其他配音音频。
        # 声音样本在 uploads（voice_sample），视频成片是 .mp4，都不会被碰到。
        try:
            if _out_name:
                _prune_old_audios(_out_name)
        except Exception:
            pass
        result = {"ok": True, "artifacts": r.get("artifacts", []),
                  "text_used": text_for_tts, "language": body.language,
                  "data": {"output": r["data"].get("output"),
                           "voice_type": body.voice_type, "language": body.language,
                           "size": r["data"].get("size")}}
    finally:
        IDEM.finish(k, result)
    return result


class KeyBody(BaseModel):
    key: str
    value: str = ""


@router.post("/service-key")
def set_service_key(body: KeyBody):
    """保存服务 Key 到服务器 .env（明文只在服务器），允许的服务名白名单。"""
    allowed = {
        "DOUBAO_APP_ID", "DOUBAO_ACCESS_TOKEN",
        "TENCENT_APPKEY", "TENCENT_SECRETKEY", "TENCENT_ACCESS_TOKEN",
        "VOLC_ACCESS_KEY_ID", "VOLC_SECRET_ACCESS_KEY", "VOLC_MEDIAKIT_ACTION",
        "VOLC_MEDIAKIT_VERSION", "VOLC_REGION", "VOLC_SERVICE",
        "ELEVENLABS_API_KEY", "FISH_AUDIO_API_KEY", "KLING_API_KEY",
        "WAV2LIP_PATH", "WAV2LIP_CHECKPOINT",
    }
    if body.key not in allowed:
        raise HTTPException(400, "不允许的 Key 名")
    env_path = ROOT / ".env"
    lines = []
    if env_path.exists():
        lines = [ln for ln in env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                 if not ln.strip().startswith(body.key + "=")]
    if body.value:
        lines.append(f"{body.key}={body.value}")
        os.environ[body.key] = body.value
    else:
        os.environ.pop(body.key, None)
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "key": body.key, "set": bool(body.value)}


# ==================== Key 全链路自检（真实探测，绿点显示） ====================

# 探测结果缓存（2026-12-08 修 BUG）：
# 以前前端每次进「图片做视频」页 / 每次刷新都会重跑一遍探测，其中豆包探针是
# **真实 TTS 合成**，于是每刷新一次就烧一次额度、还往用户目录里落一个 doubao_tts_*.mp3，
# 作品库里越堆越多。现在：① 探测结果服务端缓存（默认 10 分钟，KEYS_CHECK_TTL 可调）；
# ② 豆包探针不再合成（只查配置 + 复用已确认资源）；③ 同一时刻只允许一个探测在跑。
_KEYS_CACHE = {"ts": 0, "data": None}
_KEYS_LOCK = __import__("threading").Lock()


@router.get("/keys-check")
def keys_check(force: bool = False):
    """逐个探测各 API Key 通路（默认走缓存，force=1 才重新探测）。
    - 豆包语音：只看配置 + 复用已确认资源（**不再真实合成，避免每次刷新烧额度**）
    - 可灵：用假任务 ID 查询，401=Key 无效，其余（404/400）=鉴权通过
    - 方舟 Seedance：空参数建任务，401=Key 无效，400=鉴权已过
    - 文案引擎：DeepSeek 余额接口（免计费）
    - 万相备用：只看 Key 是否已配置
    - 抠图 rembg：看依赖是否可导入"""
    try:
        ttl = int(os.environ.get("KEYS_CHECK_TTL", "600") or 600)
    except Exception:
        ttl = 600
    now = time.time()
    if not force and _KEYS_CACHE["data"] and (now - _KEYS_CACHE["ts"]) < ttl:
        return {**_KEYS_CACHE["data"], "cached": True,
                "age": int(now - _KEYS_CACHE["ts"])}
    with _KEYS_LOCK:                      # 并发请求排队，只跑一轮
        now = time.time()
        if not force and _KEYS_CACHE["data"] and (now - _KEYS_CACHE["ts"]) < ttl:
            return {**_KEYS_CACHE["data"], "cached": True,
                    "age": int(now - _KEYS_CACHE["ts"])}
        data = _keys_check_impl()
        _KEYS_CACHE["ts"] = time.time()
        _KEYS_CACHE["data"] = data
        return data


def _keys_check_impl():
    out = {}
    import requests as _rq
    from urllib.parse import urlparse as _up

    def _probe(name, fn):
        t0 = time.time()
        try:
            ok, code, note = fn()
        except Exception as e:
            ok, code, note = False, "ERR", str(e)[:120]
        out[name] = {"ok": bool(ok), "code": code, "note": note,
                     "ms": int((time.time() - t0) * 1000)}

    def _env(n):
        return (os.environ.get(n) or "").strip()

    def _load_env():
        """Key 来源合并：api_keys.json（后台保存）+ .env，都注入 os.environ（不覆盖已有）。"""
        cfgp = ROOT / "api_keys.json"
        if cfgp.exists():
            try:
                for k, v in json.loads(cfgp.read_text(encoding="utf-8")).items():
                    if isinstance(v, str) and v.strip() and k not in os.environ:
                        os.environ[k] = v.strip()
            except Exception:
                pass
        envp = ROOT / ".env"
        if envp.exists():
            for ln in envp.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "=" in ln and not ln.strip().startswith("#"):
                    k, v = ln.split("=", 1)
                    if k.strip() and k.strip() not in os.environ:
                        os.environ[k.strip()] = v.strip()

    _load_env()

    # ---- 豆包语音（只看配置，不合成 → 零额度消耗）----
    def _doubao2():
        key = _env("DOUBAO_API_KEY") or _env("DOUBAO_TTS_KEY")
        if not key:
            return False, "NOKEY", "未配置豆包语音 Key（后台 → 服务配置）"
        try:
            import cn_services as _CNS
            res = (_CNS._DOUBAO_RES_CACHE or {}).get("res")
        except Exception:
            res = ""
        if res:
            return True, "OK", f"语音合成已就绪（资源 {res}）"
        return True, "OK", "语音合成 Key 已配置（未做合成测试，避免消耗额度；要真实测一次请点「语音自检」）"

    # ---- 可灵（假任务 ID 查询鉴权）----
    def _kling():
        key = _env("KLING_API_KEY")
        if not key:
            return False, "NOKEY", "未配置 KLING_API_KEY"
        base = _env("KLING_API_BASE_URL") or "https://api-singapore.klingai.com"
        r = _rq.get(base + "/v1/videos/__keycheck__",
                    headers={"Authorization": "Bearer " + key}, timeout=15)
        if r.status_code == 401:
            return False, "401", "Key 无效或过期"
        if r.status_code in (400, 404, 422):
            return True, "OK", "鉴权通过（Key 有效）"
        return r.status_code < 500, str(r.status_code), r.text[:120]

    # ---- 方舟 Seedance（空参数建任务，只看鉴权）----
    def _ark():
        key = _env("ARK_API_KEY")
        if not key:
            return False, "NOKEY", "未配置 ARK_API_KEY"
        base = _env("ARK_BASE") or "https://ark.cn-beijing.volces.com/api/v3"
        model = _env("ARK_SEED_MODEL") or "doubao-seedance-1-0-lite-i2v-250428"
        r = _rq.post(base + "/contents/generations/tasks",
                     headers={"Authorization": "Bearer " + key,
                              "Content-Type": "application/json"},
                     json={"model": model, "content": []}, timeout=15)
        if r.status_code == 401:
            return False, "401", "Key 无效或过期"
        if r.status_code in (400, 422):
            return True, "OK", "鉴权通过（Key 有效）"
        if r.status_code == 200:
            return True, "OK", "鉴权通过"
        return False, str(r.status_code), r.text[:120]

    # ---- 文案引擎（DeepSeek 余额接口，免计费）----
    def _copy():
        key = _env("DEEPSEEK_API_KEY") or _env("ANTHROPIC_AUTH_TOKEN")
        if not key:
            return False, "NOKEY", "未配置文案引擎 Key"
        r = _rq.get("https://api.deepseek.com/user/balance",
                    headers={"Authorization": "Bearer " + key}, timeout=15)
        if r.status_code == 200:
            try:
                b = (r.json().get("balance_infos") or [{}])[0]
                return True, "OK", "Key 有效 · 余额 " + str(b.get("total_balance", "?")) + " 元"
            except Exception:
                return True, "OK", "Key 有效"
        if r.status_code == 401:
            return False, "401", "Key 无效或过期"
        return False, str(r.status_code), r.text[:120]

    # ---- 万相备用（只看配置）----
    def _wan():
        if _env("DASHSCOPE_API_KEY"):
            return True, "OK", "Key 已配置（备用引擎可用）"
        return False, "NOKEY", "未配置 DASHSCOPE_API_KEY（备用引擎不可用，不影响主力链路）"

    # ---- 抠图 rembg（服务端推理 · 依赖 + 模型就绪检查）----
    def _matting():
        try:
            import direct_api as _DA
            return _DA.matting_health()
        except Exception:
            try:
                import rembg  # noqa
                return True, "OK", "rembg 依赖已安装"
            except Exception:
                return False, "NODEP", "服务器未安装 rembg（pip install rembg onnxruntime）"

    _probe("doubao", _doubao2)
    _probe("kling", _kling)
    _probe("ark", _ark)
    _probe("copy", _copy)
    _probe("wan", _wan)
    _probe("matting", _matting)
    return {"ok": True, "services": out}
