# -*- coding: utf-8 -*-
"""
================================================================================
voice_center_api.py —— 「AI 声音中心」后端路由 /ctl/voice/*
================================================================================
独立 APIRouter，接入 app.py 一行 include_router 即可，不改任何现有配音/剪辑业务。

提供：
  GET    /ctl/voice/config        配置状态（只返回布尔与模型名，绝不下发 Key）
  GET    /ctl/voice/voices        我的声音库（按 user_id 隔离）
  POST   /ctl/voice/upload        上传录音样本（私有目录，校验格式/大小/时长）
  POST   /ctl/voice/create        创建专属音色（免费、异步、幂等防重复创建）
  GET    /ctl/voice/status/{vid}  轮询音色状态 DEPLOYING → OK
  DELETE /ctl/voice/voices/{vid}  删除音色（阿里云侧 + 本地记录 + 私有录音）
  POST   /ctl/voice/tts           用我的声音念文案（扣积分/失败退款/幂等）
  POST   /ctl/voice/dub           念文案 + FFmpeg 换音轨，一次出完整片
  GET    /ctl/voice/stats         调用统计（管理员）

硬规则：
  - 所有真实 API 调用前先过 ali_voice.configured()：未配置 → 零联网零费用，明确报错。
  - 用户数据严格按 user_ctx.user_key() 隔离，A 用户永远看不到 B 的音色。
  - 录音私有存档（模型切换要重建音色），公开 URL 临时副本用完即删。
  - 失败任务不扣积分；同一请求幂等复用结果，刷新/双击不重复扣费。
================================================================================
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, UploadFile, File, Form
from pydantic import BaseModel

import ali_voice as AV

router = APIRouter(prefix="/ctl/voice", tags=["voice-center"])

_LOCK = threading.Lock()
_RATE = {}                       # 简单内存限流：{(uid, action): [ts,...]}
MAX_VOICES_PER_USER = int(os.environ.get("ALI_VOICE_MAX_PER_USER", "5") or "5")
ALLOWED_SUFFIX = (".wav", ".mp3", ".m4a")
MAX_BYTES = 10 * 1024 * 1024
MIN_SECONDS = 5.0                # 官方：至少 5 秒连续清晰人声
MAX_SECONDS = 60.0
RECOMMEND_MIN, RECOMMEND_MAX = 10.0, 20.0


# ────────────────────────── 用户隔离存储 ──────────────────────────
def _uid() -> str:
    try:
        import user_ctx as U
        return U.user_key()
    except Exception:
        return "_shared"


def _root() -> Path:
    """每个账号一个独立目录；录音样本私有，不放在 /capfile 可读目录。"""
    try:
        import user_ctx as U
        base = U.dirs()[0].parent / "voice_center" / _uid()
    except Exception:
        base = Path(__file__).resolve().parent / "userdata" / "voice_center" / _uid()
    try:
        (base / "samples").mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return base


def _voices_file() -> Path:
    return _root() / "voices.json"


def _load_voices() -> list:
    p = _voices_file()
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d.get("voices", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
    except Exception:
        return []


def _save_voices(rows: list):
    p = _voices_file()
    with _LOCK:
        p.write_text(json.dumps({"voices": rows}, ensure_ascii=False, indent=1),
                     encoding="utf-8")


def _log(name: str, row: dict):
    """任务/计费台账：JSONL 追加，跨重启保留。"""
    try:
        p = _root() / name
        with _LOCK:
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps({**row, "ts": int(time.time()),
                                    "user_id": _uid()}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _rate_ok(action: str, limit: int, window: int) -> bool:
    k = (_uid(), action)
    now = time.time()
    with _LOCK:
        arr = [t for t in _RATE.get(k, []) if now - t < window]
        if len(arr) >= limit:
            _RATE[k] = arr
            return False
        arr.append(now)
        _RATE[k] = arr
    return True


def _public_out() -> Path:
    """公开投递目录（/capfile 读的就是当前用户 outputs）。"""
    try:
        import direct_api as DAPI
        return Path(DAPI._outdir())
    except Exception:
        import user_ctx as U
        return U.out_dir()


def _probe(path: Path) -> dict:
    """本地 ffprobe 读时长/采样率，零 API 费用。"""
    info = {"duration_s": 0.0, "sample_rate": 0}
    try:
        import direct_api as DAPI
        info["duration_s"] = float(DAPI.media_duration_s(path) or 0)
    except Exception:
        pass
    try:
        import subprocess
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=sample_rate", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=20)
        info["sample_rate"] = int((out.stdout or "0").strip().splitlines()[0] or 0)
    except Exception:
        pass
    return info


def _magic_ok(head: bytes) -> bool:
    """按文件头判断真实类型，防止改后缀上传恶意文件。"""
    if head.startswith(b"RIFF") and b"WAVE" in head[:16]:
        return True
    if head.startswith(b"ID3") or (len(head) > 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return True
    if len(head) > 12 and head[4:8] == b"ftyp":
        return True
    return False


# ────────────────────────── 接口 ──────────────────────────
@router.get("/config")
def voice_config():
    c = AV.config()
    return {"ok": True, **c, "max_voices": MAX_VOICES_PER_USER,
            "lang_names": AV.LANG_NAMES,
            "need": [] if c["configured"] else ["DASHSCOPE_API_KEY", "ALI_WORKSPACE_ID"]}


@router.get("/voices")
def voice_list():
    rows = _load_voices()
    return {"ok": True, "voices": rows, "count": len(rows),
            "max": MAX_VOICES_PER_USER, "configured": AV.configured()}


@router.post("/upload")
async def voice_upload(request: Request):
    """录音样本上传。沿用 /ctl/upload 的 raw-body 方式（前端已有现成代码），
    这里只做二次校验并搬进私有目录；返回 sample_id 供 create 使用。"""
    raw_name = Path(request.query_params.get("name", "")).name
    suffix = Path(raw_name).suffix.lower()
    if suffix not in ALLOWED_SUFFIX:
        raise HTTPException(400, f"录音格式不支持：{suffix or '未知'}（仅 WAV / MP3 / M4A）")
    cl = int(request.headers.get("content-length") or 0)
    if cl > MAX_BYTES:
        raise HTTPException(400, "录音超过 10MB，请压缩后再上传")

    sample_id = "smp_" + uuid.uuid4().hex[:12]
    dest = _root() / "samples" / (sample_id + suffix)
    size = 0
    try:
        with dest.open("wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(400, "录音超过 10MB")
                out.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(500, f"写入失败：{e}")
    if size < 1024:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "录音内容为空或过短")

    head = dest.open("rb").read(16)
    if not _magic_ok(head):
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "文件内容不是有效的音频（文件头校验未通过）")

    info = _probe(dest)
    dur = info["duration_s"]
    if dur and dur < MIN_SECONDS:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, f"录音只有 {dur:.1f} 秒，至少需要 {MIN_SECONDS:.0f} 秒连续清晰人声")
    if dur and dur > MAX_SECONDS:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, f"录音 {dur:.1f} 秒超过上限 {MAX_SECONDS:.0f} 秒")
    if info["sample_rate"] and info["sample_rate"] < 16000:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, f"采样率 {info['sample_rate']}Hz 低于 16kHz 要求")

    quality = ("推荐时长，效果最好" if RECOMMEND_MIN <= dur <= RECOMMEND_MAX
               else "可用，但推荐录 10–20 秒效果更好") if dur else "时长未能读取（仍可尝试创建）"
    return {"ok": True, "sample_id": sample_id, "sample_name": dest.name,
            "size": size, "duration_s": dur, "sample_rate": info["sample_rate"],
            "quality": quality}


class CreateBody(BaseModel):
    sample_id: str
    voice_name: str = "我的声音"
    language: str = "zh"
    authorized: bool = False
    sample_ref: str = ""          # 可选：指向已有的私有录音，用于「切换模型批量重建」


def _make_public_value(sample: Path):
    """返回 (audio_value, 临时公开文件路径或 None)。

    默认走公网 URL：把私有录音复制一份到 outputs，让阿里云通过 /capfile 拉取；
    调用方用完必须删掉这份公开副本（私有原件长期保留）。
    若 ALI_VOICE_BASE64=1，则直接返回 Data URI，不产生公开副本。
    """
    if os.environ.get("ALI_VOICE_BASE64", "").strip() in ("1", "true", "yes"):
        return AV.audio_to_public_value(str(sample)), None
    pub = _public_out() / ("alisample_" + uuid.uuid4().hex[:10] + sample.suffix.lower())
    shutil.copy2(sample, pub)
    from urllib.parse import quote
    return AV.public_base() + "/capfile/" + quote(pub.name), pub


@router.post("/create")
def voice_create(body: CreateBody):
    cfg = AV.config()
    if not cfg["configured"]:
        raise HTTPException(503, "阿里云百炼未配置：请在服务器 .env 填 DASHSCOPE_API_KEY 与 "
                                "ALI_WORKSPACE_ID 后执行 pm2 restart studio。当前未发起任何请求、零费用。")
    if not body.authorized:
        raise HTTPException(400, "请先确认你拥有该录音的使用授权（不允许未经授权克隆他人声音）")
    rows = _load_voices()
    if len(rows) >= MAX_VOICES_PER_USER:
        raise HTTPException(400, f"每个账号最多 {MAX_VOICES_PER_USER} 个专属声音，请先删除不用的")
    if not _rate_ok("create", 3, 60):
        raise HTTPException(429, "创建太频繁，请稍后再试")

    ref = (body.sample_ref or body.sample_id or "").strip()
    sample = None
    for p in (_root() / "samples").glob(ref + ".*"):
        if p.suffix.lower() in ALLOWED_SUFFIX:
            sample = p
            break
    if sample is None:
        # 兼容：sample_id 可能就是完整文件名
        cand = _root() / "samples" / ref
        if cand.exists() and cand.suffix.lower() in ALLOWED_SUFFIX:
            sample = cand
    if sample is None:
        raise HTTPException(400, "录音样本不存在或已删除，请重新上传")

    # 幂等：同一份录音 + 同一模型只创建一个音色，杜绝刷新/双击重复建、占配额
    model = cfg["model"]
    for r in rows:
        if r.get("sample_ref") == sample.name and r.get("target_model") == model \
                and r.get("status") not in ("FAILED",):
            return {"ok": True, "dedup": True, "voice": r,
                    "note": "这份录音已经创建过音色，直接复用，未重复创建、未产生费用"}

    audio_value, pub = _make_public_value(sample)
    try:
        r = AV.create_voice(audio_value, prefix="hunjian", model=model)
    finally:
        if pub is not None:
            try:
                pub.unlink(missing_ok=True)
            except Exception:
                pass
    if not r.get("ok"):
        _log("voice_tasks.jsonl", {"action": "create", "ok": False,
                                   "error": r.get("error"), "sample_ref": sample.name})
        raise HTTPException(502, r.get("error") or "创建音色失败")

    vid = AV.ALI_PREFIX + r["voice_id"]
    rec = {
        "id": vid, "voice_id": r["voice_id"], "name": (body.voice_name or "我的声音").strip()[:24],
        "target_model": model, "language": body.language or "zh",
        "status": "DEPLOYING", "created_at": int(time.time()),
        "sample_ref": sample.name, "field_used": r.get("field_used"),
        "request_id": r.get("request_id", ""),
    }
    rows.append(rec)
    _save_voices(rows)
    _log("voice_tasks.jsonl", {"action": "create", "ok": True, "voice_id": vid,
                               "model": model, "field_used": r.get("field_used")})
    # 后台轮询 8 次（约 16 秒），就绪即落盘；前端也可以主动点「刷新状态」
    try:
        import app as APP
        threading.Thread(target=_bg_wait, args=(vid, model, _uid()),
                         daemon=True, name="ali-voice-wait").start()
    except Exception:
        pass
    return {"ok": True, "dedup": False, "voice": rec,
            "note": "音色创建已提交（官方创建免费），正在部署；就绪后即可用于配音"}


def _bg_wait(vid, model, uid):
    r = AV.wait_ready(AV.ali_real_id(vid), model, tries=8, interval=2.0)
    if r.get("ok"):
        _set_status(uid, vid, "OK")
    elif r.get("status") not in ("", "DEPLOYING"):
        _set_status(uid, vid, r.get("status") or "FAILED")


def _set_status(uid: str, vid: str, status: str):
    """后台线程按 uid 定位文件（线程里 user_ctx 可能已切走，不能依赖 _root()）。"""
    try:
        import user_ctx as U
        p = U.video_root() / uid / "voice_center" / uid / "voices.json"
    except Exception:
        p = Path(__file__).resolve().parent / "userdata" / "voice_center" / uid / "voices.json"
    try:
        if not p.exists():
            return
        d = json.loads(p.read_text(encoding="utf-8"))
        rows = d.get("voices", [])
        for x in rows:
            if x.get("id") == vid:
                x["status"] = status
                x["ready_at"] = int(time.time())
        with _LOCK:
            p.write_text(json.dumps({"voices": rows}, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    except Exception:
        pass


@router.get("/status/{vid}")
def voice_status(vid: str):
    rows = _load_voices()
    rec = next((x for x in rows if x.get("id") == vid or x.get("voice_id") == vid), None)
    if rec is None:
        raise HTTPException(404, "音色不存在")
    if not AV.configured():
        return {"ok": True, "voice": rec, "note": "未配置凭证，仅显示本地记录"}
    q = AV.query_voice(rec["voice_id"], rec.get("target_model", ""))
    st = q.get("status") or ""
    if st and st != rec.get("status"):
        rec["status"] = st
        if st == "OK":
            rec["ready_at"] = int(time.time())
        _save_voices(rows)
    return {"ok": True, "voice": rec, "remote_status": st,
            "ready": rec.get("status") == "OK",
            "note": "已就绪，可用于配音" if rec.get("status") == "OK" else
                    "部署中，稍后再刷新一次" if rec.get("status") == "DEPLOYING" else
                    "尚未就绪"}


@router.delete("/voices/{vid}")
def voice_delete(vid: str):
    rows = _load_voices()
    rec = next((x for x in rows if x.get("id") == vid or x.get("voice_id") == vid), None)
    if rec is None:
        raise HTTPException(404, "音色不存在")
    remote = {"ok": True, "note": "未配置凭证，跳过云端删除"}
    if AV.configured():
        remote = AV.delete_voice(rec["voice_id"], rec.get("target_model", ""))
    # 云端删除失败也允许清本地记录，但如实回报
    _save_voices([x for x in rows if x.get("id") != vid])
    try:
        (_root() / "samples" / (rec.get("sample_ref") or "")).unlink(missing_ok=True)
    except Exception:
        pass
    _log("voice_tasks.jsonl", {"action": "delete", "ok": True, "voice_id": vid,
                               "remote_ok": remote.get("ok")})
    return {"ok": True, "remote": remote,
            "note": "本地记录与私有录音已删除" +
                    ("" if remote.get("ok") else "；阿里云侧删除未成功，请到百炼控制台手动核对")}


class TTSBody(BaseModel):
    text: str
    voice_id: str
    language: str = "zh"
    speed: float = 1.0
    volume: float = 1.0


def _resolve_voice(voice_id: str) -> dict:
    rows = _load_voices()
    rec = next((x for x in rows if x.get("id") == voice_id
                or AV.ALI_PREFIX + x.get("voice_id", "") == voice_id
                or x.get("voice_id") == AV.ali_real_id(voice_id)), None)
    if rec is None:
        raise HTTPException(404, "找不到这个专属声音，请到「AI 声音中心」重新选择")
    if rec.get("status") != "OK":
        raise HTTPException(409, f"这个声音还在部署中（{rec.get('status')}），点「刷新状态」就绪后再用")
    return rec


def _do_synth(text: str, voice_id: str, language: str = "zh", speed: float = 1.0) -> dict:
    """真实合成 + 按 60% 毛利真扣积分 / 幂等 / 失败原路退款 / 台账。
    返回统一结果（供 tts 与 dub 共用，一次出片只扣一次）。"""
    import idempotent as IDEM
    import user_store as US
    import user_ctx as UCTX
    rec = _resolve_voice(voice_id)
    k = IDEM.key("ali-voice-tts", {"t": text, "v": rec["voice_id"],
                                   "lang": language, "sp": round(float(speed), 2)})
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}          # 幂等命中：复用结果，绝不重复扣费
    if busy or not IDEM.start(k):
        raise HTTPException(429, "同样的配音正在生成中，请勿重复点击")
    if not _rate_ok("tts", 15, 60):
        IDEM.finish(k, {"ok": False, "error": "限流"})
        raise HTTPException(429, "配音太频繁，请稍候再试")

    # ── 定价：阿里云实际字符成本 → 毛利率 60% → 应收积分 ──
    bill = AV.billing(text)
    ctx = UCTX.current()
    phone, is_admin = (ctx.get("phone") or "").strip(), bool(ctx.get("admin"))
    charged = 0
    if not is_admin:
        if not phone:
            IDEM.finish(k, {"ok": False, "error": "未登录"})
            raise HTTPException(401, "请先登录后再生成配音")
        pay = US.spend(phone, bill["credits"], "阿里云专属声音配音")
        if not pay.get("ok") or pay.get("anonymous"):
            IDEM.finish(k, {"ok": False, "error": "积分不足"})
            raise HTTPException(402, pay.get("error") or "积分不足，请先充值")
        charged = bill["credits"]

    out = _public_out() / ("myvoice_" + uuid.uuid4().hex[:10] + ".mp3")
    try:
        r = AV.synthesize(text, rec["voice_id"], language=language, speed=speed,
                          out_path=str(out), model=rec.get("target_model", ""))
    except Exception as e:
        r = {"ok": False, "error": repr(e)}
    if not r.get("ok"):
        if charged:
            US.add_credits(phone, charged, "退回：配音失败")   # 失败不扣费，原路退回
        err = r.get("error") or "语音合成失败"
        _log("voice_tasks.jsonl", {"action": "tts", "ok": False,
                                   "voice_id": rec["voice_id"], "error": err})
        _log("voice_billing.jsonl", {"action": "tts", "ok": False, "cost_cny": 0,
                                     "chars": len(text), "credits": 0, "note": "失败不计费"})
        IDEM.finish(k, {"ok": False, "error": err})
        raise HTTPException(502, err + (" · " + r["hint"] if r.get("hint") else ""))

    from urllib.parse import quote
    name = out.name
    cost = r.get("cost_cny") or bill["cost_cny"]
    res = {"ok": True, "name": name, "url": "/capfile/" + quote(name),
           "voice_id": rec["voice_id"], "voice_name": rec["name"],
           "model": rec.get("target_model"), "chars": len(text),
           "cost_cny": cost, "price_yuan": bill["price_yuan"],
           "profit_yuan": bill["profit_yuan"], "margin": bill["margin"],
           "credits": charged, "provider": "aliyun", "charged": charged}
    _log("voice_tasks.jsonl", {"action": "tts", "ok": True, "voice_id": rec["voice_id"],
                               "chars": len(text), "out": name})
    _log("voice_billing.jsonl", {"action": "tts", "ok": True, "chars": len(text),
                                 "cost_cny": cost, "price_yuan": bill["price_yuan"],
                                 "profit_yuan": bill["profit_yuan"], "margin": bill["margin"],
                                 "credits": charged, "model": rec.get("target_model")})
    IDEM.finish(k, res)
    return res


@router.post("/tts")
def voice_tts(body: TTSBody):
    if not AV.configured():
        raise HTTPException(503, "阿里云百炼未配置，当前零费用、未发起请求")
    if not (body.text or "").strip():
        raise HTTPException(400, "文案不能为空")
    return _do_synth(body.text.strip(), body.voice_id, body.language, body.speed)


class DubBody(BaseModel):
    text: str
    voice_id: str
    video_name: str
    language: str = "zh"
    speed: float = 1.0


@router.post("/dub")
def voice_dub(body: DubBody):
    """闭环：念文案 → 用 FFmpeg 把音轨贴到原视频（画面一帧不改、时长硬锁）→ 出完整片。"""
    if not AV.configured():
        raise HTTPException(503, "阿里云百炼未配置，当前零费用、未发起请求")
    if not (body.text or "").strip():
        raise HTTPException(400, "文案不能为空")
    r = _do_synth(body.text.strip(), body.voice_id, body.language, body.speed)
    try:
        import direct_api as DAPI
        out = _public_out() / ("myvoice_video_" + uuid.uuid4().hex[:10] + ".mp4")
        d = DAPI.ffmpeg_replace_audio(body.video_name, r["name"], str(out))
        if not d.get("ok"):
            raise HTTPException(502, d.get("error") or "音画合成失败")
        from urllib.parse import quote
        return {**r, "video_name": out.name,
                "video_url": "/capfile/" + quote(out.name),
                "note": "配音 + 画面已合成完整片，可直接下载"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"音画合成异常：{e}")


@router.get("/stats")
def voice_stats():
    """调用统计：只看当前账号自己的台账，管理员也按自己账号统计。"""
    def tail(name, n=200):
        p = _root() / name
        if not p.exists():
            return []
        try:
            return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()[-n:]
                    if x.strip()]
        except Exception:
            return []
    tasks, bills = tail("voice_tasks.jsonl"), tail("voice_billing.jsonl")
    ok_bills = [b for b in bills if b.get("ok")]
    return {"ok": True, "voices": len(_load_voices()),
            "tts_calls": len([t for t in tasks if t.get("action") == "tts"]),
            "failed": len([t for t in tasks if not t.get("ok")]),
            "chars": sum(b.get("chars", 0) for b in ok_bills),
            "cost_cny": round(sum(b.get("cost_cny", 0) for b in ok_bills), 4),
            "price_cny": round(sum(b.get("price_yuan", 0) for b in ok_bills), 4),
            "profit_cny": round(sum(b.get("profit_yuan", 0) for b in ok_bills), 4),
            "margin": AV.margin(),
            "credits_charged": sum(b.get("credits", 0) for b in ok_bills),
            "recent_tasks": tasks[-20:], "configured": AV.configured()}
