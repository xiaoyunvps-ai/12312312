# -*- coding: utf-8 -*-
"""
OpenMontage Studio —— 单端口前置代理 + 创作台后端 + 工具直调桥

架构：FastAPI 监听 127.0.0.1:4890，nginx 一条 location / 反代到本端口。
  - /ctl/*                 创作台自有 API（制作/日志/停止/上传/素材/状态）
  - /ctl/tools*            官方 193 个工具清单 / schema / 直调执行（v3 新增）
  - /                      创作台前端页面（web/index.html）
  - /api /thumb /media     反向代理到 Backlot(4750)，Host:localhost 绕过 DNS 重绑定
  - /p /ui                 反向代理到 Backlot 官方看板页面/静态资源

v3 关键变化：把官方 tools/ 里 180+ Python 工具做成「可点、可填参数、可直调」的入口。
口型同步 / 声音克隆 / 混剪这些此前藏在 agent 黑盒里的能力，现在有专用路由与表单。
"""
import shlex
import subprocess
import hashlib
import threading
import time
import uuid
import json
import os
import random
import re
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, Response, HTMLResponse
from pydantic import BaseModel, Field

# 项目目录 = app.py 所在目录
PROJECT_DIR = Path(os.environ.get("OM_PROJECT_DIR") or Path(__file__).resolve().parent)
LOG_DIR = PROJECT_DIR / "studio_logs"
UPLOAD_DIR = PROJECT_DIR / "uploads"
TOOL_LOG_DIR = PROJECT_DIR / "tool_logs"


def _ctx_thread(target, args=(), name: str = "bg-task"):
    """启动后台线程，并让它继承【当前请求的用户上下文】。

    为什么必须这样做（2026-12-07）：
      user_ctx 用 ContextVar 存手机号，而 threading.Thread 不继承 ContextVar。
      直接在请求里 threading.Thread(...) → 线程里 U.current() 是空的 →
      _UP() 回落成公共 uploads 目录 → 后台任务「找不到用户刚上传的视频」，
      成片也会落到公共目录（别人能看到），任务等于白跑。
    """
    import contextvars
    import traceback
    ctx = contextvars.copy_context()

    def _wrap():
        try:
            ctx.run(target, *args)
        except Exception:
            traceback.print_exc()

    t = threading.Thread(target=_wrap, name=name, daemon=True)
    t.start()
    return t


def _me_phone() -> str:
    try:
        return UCTX.current().get("phone") or ""
    except Exception:
        return ""


def _is_admin_ctx() -> bool:
    try:
        return bool(UCTX.current().get("admin"))
    except Exception:
        return False


def _can_see(job) -> bool:
    """任务归属判断：只能看自己的任务，管理员可看全部。

    老任务没有 phone 字段（多用户上线前产生的）按公共处理，避免升级后历史任务全变不可见。
    """
    if _is_admin_ctx():
        return True
    owner = str((job or {}).get("phone") or "")
    if not owner:
        return True
    return owner == _me_phone()


def _UP(name: str = "") -> Path:
    """当前登录用户的上传目录。

    - 视频/音频 → /data/www/mp4/<手机号>/uploads
    - 图片     → /data/www/image/<手机号>/uploads
    传入文件名时按扩展名自动选根；不传则落视频根。未登录回落项目 uploads。
    """
    try:
        import user_ctx as U
        d = U.upload_dir_for(name) if name else U.upload_dir("video")
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        return UPLOAD_DIR


def _UP_DIRS():
    """当前用户的两个上传目录：视频根 + 图片根（混剪可以视频/图片混装）。"""
    dirs = []
    try:
        import user_ctx as U
        for kind in ("video", "image"):
            d = U.upload_dir(kind)
            try:
                d.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            if d not in dirs:
                dirs.append(d)
    except Exception:
        dirs = []
    if not dirs:
        dirs = [_UP()]
    return dirs


def _FIND_UP(name: str):
    """按文件名在上传目录里找真实路径（视频根 → 图片根，兼容时间戳前缀），找不到返回 None。"""
    base = Path(str(name or "")).name
    if not base:
        return None
    dirs = _UP_DIRS()
    for d in dirs:
        p = d / base
        if p.is_file():
            return p
    for d in dirs:
        try:
            cands = [f for f in d.iterdir() if f.is_file() and f.name.endswith("_" + base)]
        except Exception:
            continue
        if cands:
            return max(cands, key=lambda f: f.stat().st_mtime)
    return None


def _OWN_ROOTS():
    """当前用户可读写的全部目录（素材 + 作品，视频根 + 图片根）。"""
    roots = []
    try:
        import user_ctx as U
        for d in U.all_dirs():
            try:
                r = d.resolve()
                if r not in roots:
                    roots.append(r)
            except Exception:
                continue
    except Exception:
        pass
    return roots


def _own_file(p) -> bool:
    """路径必须是当前用户自己目录内且真实存在的文件（防读别人作品/任意路径）。"""
    if not p:
        return False
    try:
        rp = Path(str(p)).resolve()
    except Exception:
        return False
    if not rp.is_file():
        return False
    roots = _OWN_ROOTS()
    if not roots:           # user_ctx 不可用时不阻断，保持旧行为
        return True
    for r in roots:
        try:
            rp.relative_to(r)
            return True
        except ValueError:
            continue
    return False


for d in (LOG_DIR, UPLOAD_DIR, TOOL_LOG_DIR):
    d.mkdir(parents=True, exist_ok=True)

BACKLOT = "http://127.0.0.1:4750"
BACKLOT_HEADERS = {"Host": "localhost"}
PY_BIN = PROJECT_DIR / ".venv" / "bin" / "python"
if not PY_BIN.exists():
    PY_BIN = Path("python3")
RUNNER = Path(__file__).resolve().parent / "tool_runner.py"

app = FastAPI(title="OpenMontage Studio UI")
# 进程启动指纹：/ctl/build 用它判断「代码已更新但进程没重启」（见 build_info）
_BOOT_TS = time.time()
_BOOT_ID = time.strftime("%Y%m%d_%H%M%S", time.localtime(_BOOT_TS))

# ===== 真人视频口播工作台：接线（不改核心流程，仅注册新能力/路由）=====
import direct_api as DAPI           # 独立能力服务（提前导入，供能力表注册）
import montage_engine as ME         # 分镜/混剪引擎（自动分镜与逐镜合成要用）
import llm_router as LLM             # 多模型自动切换（主链报错/欠费自动走备用）
import cn_services as CNS           # 国内服务：豆包语音 / 腾讯云口型 / 火山MediaKit
import workbench_api as WB          # 工作台专用接口：资产/删除/存储/文案/服务状态
import admin_api as ADM             # 后台登录鉴权 + 管理接口（站点开关/总览）
import idempotent as IDEM           # 防重复扣积分：相同请求直接复用结果
import user_ctx as UCTX             # 当前用户上下文（数据目录按用户隔离）
import user_api as UAPI             # 用户注册/登录/积分/充值
import user_store as UST            # 用户数据（手机号/积分/流水）
import music_api as MUSIC           # BGM：AI 生成 / 外部 API / 直链下载
import bgm_library as BGM           # BGM：系统自带曲库（本地合成，无版权）
import voice_center_api as VCENTER  # AI 声音中心：阿里云百炼 CosyVoice 复刻（创建免费）
DAPI.CAPABILITIES.update(CNS.CAPABILITIES_CN)   # 国内能力并入现有 /ctl/caps、/ctl/cap/run
app.include_router(VCENTER.router)              # /ctl/voice/* 声音复刻与智能配音
app.include_router(WB.router)                    # /ctl/wb/* 工作台接口
app.include_router(ADM.router)                   # /ctl/admin/* 登录鉴权 + 后台管理
app.include_router(UAPI.router)                  # /ctl/user/* 注册/登录/用户中心/充值
app.include_router(UAPI.admin_router)            # /ctl/admin/users 等用户管理
app.include_router(WB.public_router)             # /files/* 公网文件服务
# ================================================================

_jobs = {}
_jobs_lock = threading.Lock()
_tool_jobs = {}
_tool_jobs_lock = threading.Lock()

PIPELINES = [
    ("animated-explainer", "动画解说", "概念讲解、科普、产品介绍"),
    ("animation", "二维动画", "角色/图形动画短片"),
    ("avatar-spokesperson", "数字人口播", "虚拟主播（HeyGen/SadTalker）"),
    ("character-animation", "角色动画", "角色表演类动画"),
    ("cinematic", "电影感短片", "镜头语言、氛围渲染"),
    ("clip-factory", "长视频切片", "一条长素材切多条短视频"),
    ("documentary-montage", "纪录片混剪", "真实素材主题混剪"),
    ("hybrid", "混合（原素材+辅助画面）", "产品实拍+图形/字幕叠加"),
    ("localization-dub", "多语言翻译配音", "翻译→配音→口型同步"),
    ("podcast-repurpose", "播客/直播切片", "长音频/直播转短片"),
    ("screen-demo", "屏幕演示", "软件教程、录屏解说"),
    ("talking-head", "真人口播", "真人出镜+口型同步"),
    ("framework-smoke", "框架冒烟测试", "流程自检"),
]

# 核心能力工具（前端做专用表单；其余工具走通用 schema 表单）
FEATURED = [
    ("lip_sync", "本地口型同步（Wav2Lip）", "avatar", "video_path + audio_path → 音画对齐的口型视频"),
    ("kling_lip_sync", "云端口型同步（可灵）", "avatar", "视频URL + 音频 + 选脸，云端渲染，免 GPU"),
    ("fish_audio_tts", "声音克隆·Fish Audio", "tts", "reference_id 复用已克隆声音，text 直接说话"),
    ("elevenlabs_tts", "声音克隆·ElevenLabs", "tts", "voice_id 指定克隆声音，多语言合成"),
    ("heygen_voice_convert", "声音转换·HeyGen", "voice_conversion", "voice_id 音色转换"),
    ("talking_head", "数字人·SadTalker", "avatar", "人像图 + 音频 → 会说话的数字人"),
    ("kling_avatar", "数字人·可灵", "avatar", "云端数字人播报"),
    ("heygen_avatar", "数字人·HeyGen", "avatar", "云端虚拟主播"),
    ("bgm_montage_lite", "BGM 卡点混剪", "video_post", "多素材 + 音乐 → 卡点混剪"),
    ("video_stitch", "视频拼接", "video_post", "多段视频拼接成一条"),
    ("video_trimmer", "视频裁剪", "video_post", "按时间裁剪片段"),
    ("subtitle_gen", "字幕生成", "subtitle", "转录→SRT/VTT 字幕"),
]


class ProduceBody(BaseModel):
    prompt: str


class ToolRunBody(BaseModel):
    tool: str
    inputs: dict = {}


def _run_job(job_id: str, prompt: str):
    log_path = LOG_DIR / f"job_{job_id}.log"
    cmd = (
        f"cd {shlex.quote(str(PROJECT_DIR))} && "
        f"source .venv/bin/activate &&"
        f" claude -p {shlex.quote(prompt)} --dangerously-skip-permissions"
        f" > {shlex.quote(str(log_path))} 2>&1"
    )
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(f"[start] {time.strftime('%F %T')}\n[prompt] {prompt}\n\n")
        lf.flush()
        proc = subprocess.Popen(["bash", "-lc", cmd], stdout=lf, stderr=lf)
    job = _jobs[job_id]
    job["proc"] = proc
    proc.wait()
    job["finished"] = time.time()
    job["exit_code"] = proc.returncode
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(f"\n[end] {time.strftime('%F %T')} exit={proc.returncode}\n")


def _runner(*args, timeout=120):
    """调用 tool_runner.py，返回解析后的 JSON dict。"""
    cmd = f"cd {shlex.quote(str(PROJECT_DIR))} && {shlex.quote(str(PY_BIN))} {shlex.quote(str(RUNNER))} " + " ".join(shlex.quote(str(a)) for a in args)
    try:
        r = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, timeout=timeout)
        lines = [ln for ln in r.stdout.splitlines() if ln.strip().startswith("{")]
        if not lines:
            return {"ok": False, "error": (r.stderr or "无输出")[-400:]}
        return json.loads(lines[-1])
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"桥接超时（{timeout}s）"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _run_tool_job(job_id: str, tool: str, inputs: dict):
    """后台执行工具，输出写日志，完成后解析最后一行 JSON 存 result。"""
    log_path = TOOL_LOG_DIR / f"tool_{job_id}.log"
    inp_path = TOOL_LOG_DIR / f"tool_{job_id}.inputs.json"
    inp_path.write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
    cmd = (
        f"cd {shlex.quote(str(PROJECT_DIR))} && "
        f"{shlex.quote(str(PY_BIN))} {shlex.quote(str(RUNNER))} run {shlex.quote(tool)} "
        f"{shlex.quote('@'+str(inp_path))} > {shlex.quote(str(log_path))} 2>&1"
    )
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(f"[start] {time.strftime('%F %T')}\n[tool] {tool}\n[inputs] {json.dumps(inputs,ensure_ascii=False)[:600]}\n\n")
        lf.flush()
        proc = subprocess.Popen(["bash", "-lc", cmd], stdout=lf, stderr=lf)
    j = _tool_jobs[job_id]
    j["proc"] = proc
    proc.wait()
    j["finished"] = time.time()
    j["exit_code"] = proc.returncode
    # 解析工具输出 JSON 作为结果
    try:
        data = log_path.read_text(encoding="utf-8", errors="ignore")
        lines = [ln for ln in data.splitlines() if ln.strip().startswith("{")]
        j["result"] = json.loads(lines[-1]) if lines else {"ok": False, "error": "无结构化输出"}
    except Exception as e:
        j["result"] = {"ok": False, "error": f"结果解析失败: {e}"}
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(f"\n[end] {time.strftime('%F %T')} exit={proc.returncode}\n")


# ==================== 创作台自有路由 ====================

# ===== 工作台总开关（防他人消耗 API 额度）=====
# 锁文件存在 = 锁定。开关只由服务器脚本 switch.sh 控制：
#   关闭: bash /www/OpenMontage/switch.sh off 可带自定义提示文字
#   开启: bash /www/OpenMontage/switch.sh on
# 锁定后：首页与 /studio 只显示自定义文字；所有消耗额度的接口返回 423 拒绝。
WORKBENCH_LOCK = PROJECT_DIR / ".workbench_lock"
WORKBENCH_LOCK_MSG = PROJECT_DIR / ".workbench_lock_msg"
LOCKED_PATHS = {"/ctl/write-copy", "/ctl/ai-montage-plan", "/ctl/cap/run", "/ctl/tts-multi",
                "/ctl/montage/plan", "/ctl/montage/run", "/ctl/montage/revise",
                "/ctl/deep/analyze", "/ctl/deep/plan", "/ctl/deep/render", "/ctl/deep/auto",
                "/ctl/script/storyboard", "/ctl/montage/storyboard", "/ctl/montage/storyboard-run",
                "/ctl/video/analyze", "/ctl/script/translate",
                "/ctl/pipeline/run",
                "/ctl/tool/run", "/ctl/tool/dryrun", "/ctl/produce", "/ctl/upload"}


def lock_message():
    """锁定时显示的自定义文字（switch.sh off 时写入 .workbench_lock_msg）。"""
    try:
        if WORKBENCH_LOCK_MSG.exists():
            t = WORKBENCH_LOCK_MSG.read_text(encoding="utf-8", errors="ignore").strip()
            if t:
                return t
    except Exception:
        pass
    return "系统维护中，请稍后再来"


# ==================== 全局限流防刷（防异常请求浪费算力，2026-12-07 加固） ====================
_RATE = {}          # {bucket: [timestamps deque]}
_RATE_LOCK = threading.Lock()

# 桶规则：{桶名: (窗口秒, 窗口内最大次数)} —— 超出直接 429，一秒几百次也拦得住
_RATE_RULES = [
    ("global", (10, 60)),      # 全局：单 IP 10 秒最多 60 次（正常页面/轮询足够用）
    ("heavy", (60, 8)),        # 生成类：单 IP 每分钟最多 8 次（每次都要花真金白银）
    ("login", (60, 10)),       # 登录/注册：防爆破
]
# 计入 heavy 桶的接口（真实消耗大模型/算力）
HEAVY_PATHS = {
    "/ctl/cap/run", "/ctl/montage/run", "/ctl/montage/plan", "/ctl/pipeline/run",
    "/ctl/tts-multi", "/ctl/write-copy", "/ctl/video/analyze", "/ctl/script/storyboard",
    "/ctl/script/translate", "/ctl/deep/analyze", "/ctl/deep/plan", "/ctl/deep/render",
    "/ctl/montage/storyboard", "/ctl/montage/storyboard-run",
    "/ctl/deep/auto", "/ctl/tool/run", "/ctl/produce",
}
LOGIN_PATHS = {"/ctl/user/login", "/ctl/user/register", "/admin/auth-login"}


def _rate_hit(bucket: str, ident: str, win: int, cap: int) -> bool:
    """滑动窗口计数。True=放行，False=超限。"""
    import collections as _cl
    now = time.time()
    key = (bucket, ident)
    with _RATE_LOCK:
        dq = _RATE.get(key)
        if dq is None:
            dq = _cl.deque()
            _RATE[key] = dq
        while dq and now - dq[0] > win:
            dq.popleft()
        if len(dq) >= cap:
            return False
        dq.append(now)
        # 内存回收：桶总量过大时清理过期项
        if len(_RATE) > 20000:
            for k2 in [k2 for k2, v2 in _RATE.items() if not v2 or now - v2[-1] > win * 2]:
                _RATE.pop(k2, None)
        return True


@app.middleware("http")
async def rate_limit_guard(request, call_next):
    """防刷第一道闸：按 IP 限流，异常高频请求直接 429，到不了模型层，不烧算力。"""
    try:
        path = request.url.path
        # 静态资源不计数
        if path.startswith(("/files/", "/capfile", "/assets", "/storage", "/favicon")):
            return await call_next(request)
        # nginx 反代后面 client.host 是 127.0.0.1 —— 所有用户会共享一个桶；
        # 必须优先取转发头里的真实 IP，取不到才回落 client.host
        ip = (request.headers.get("x-forwarded-for") or
              request.headers.get("x-real-ip") or "").split(",")[0].strip()
        if ip:
            ident = "ip:" + ip
        elif request.client and request.client.host in ("127.0.0.1", "::1"):
            # 同机反代未转发真实 IP：改按登录身份限流（每个注册账号独立桶），
            # 未登录请求不拦（避免把全站未登录访客锁死）；有真实 IP 时一律按 IP 限。
            who = (request.cookies.get("wb_user") or "").strip()
            if not who:
                return await call_next(request)
            ident = "u:" + who
        else:
            ident = "ip:" + ((request.client.host if request.client else "") or "unknown")
        for bucket, (win, cap) in _RATE_RULES:
            hot = (path in HEAVY_PATHS and bucket == "heavy") or \
                  (path in LOGIN_PATHS and bucket == "login") or bucket == "global"
            if hot and not _rate_hit(bucket, ident, win, cap):
                if path.startswith("/ctl/") or path.startswith("/admin"):
                    return JSONResponse({"ok": False, "rate_limited": True,
                                         "error": "请求过于频繁，请稍后再试（防刷保护）"},
                                        status_code=429,
                                        headers={"Retry-After": str(win)})
                return JSONResponse({"error": "请求过于频繁"}, status_code=429,
                                    headers={"Retry-After": str(win)})
    except Exception:
        pass  # 限流器自身故障绝不挡正常业务
    return await call_next(request)


@app.middleware("http")
async def workbench_lock_guard(request, call_next):
    """硬拦截：锁定时，消耗 API 额度/计算资源的接口一律拒绝，绕过前端也没用。"""
    if WORKBENCH_LOCK.exists() and request.url.path in LOCKED_PATHS:
        return JSONResponse({"ok": False, "locked": True,
                             "error": "系统已锁定（总开关关闭），制作功能暂停。开启请在服务器执行: bash /www/OpenMontage/switch.sh on"},
                            status_code=423)
    # ---- 登录门 ----
    # 规则（2026-12-07 加固）：
    #   ① 页面：密码门开着就必须登录（.pwd_gate_off 存在 = 允许访客看界面）；
    #   ② 资产：/files、/ctl/wb/*（作品列表/删除/下载）、/assets —— 无论密码门开没开，
    #      都必须登录才给，避免别人拿到网址就翻你的素材和成片；
    #   ③ 例外：带有效签名(?e=&s=)的 /files 链接放行 —— 只给腾讯云口型同步这类
    #      外部服务用，链接几小时自动失效。
    # ---- 用户身份：必须最先落位（2026-12-07 串台事故修复）----
    # 身份识别放在所有可能抛异常的步骤之前、单独容错：
    # 一旦漏设身份，所有请求都会掉进公共区 _shared，造成用户互相看到对方素材的串台事故。
    import user_api as _UAPI
    import user_ctx as _UCTX
    uphone = ""
    try:
        uphone = _UAPI.phone_from(request)
    except Exception:
        uphone = ""
    _UCTX.set_user(uphone, admin=False)   # 先按普通用户落位；确认是管理员后再补设
    try:
        import admin_api as ADM
        import workbench_api as WB

        path = request.url.path
        pwd = ADM._password()
        logged = ADM.valid_auth(request, pwd)
        if logged:
            _UCTX.set_user(uphone, admin=True)
        signed_ok = False
        if path.startswith("/files/"):
            e = request.query_params.get("e", "")
            s = request.query_params.get("s", "")
            if e and s and WB.verify_file_signature(path[len("/files/"):], e, s):
                signed_ok = True
        # 花钱/耗算力的接口也强制登录：即使密码门被关掉，别人也不能拿你的额度跑任务
        costly = path.startswith(("/ctl/deep/", "/ctl/cap/", "/ctl/montage/", "/ctl/pipeline/",
                                 "/ctl/voice/", "/ctl/upload")) or path.startswith("/ctl/music/") or path in (
            "/ctl/tts-multi", "/ctl/script/storyboard",   # 文案本身免费且允许未登录试用
            "/ctl/video/analyze", "/ctl/ai-montage-plan", "/ctl/tool/run", "/ctl/produce")
        # ---- 用户身份已在中间件最前面落位（uphone/_UCTX），这里不再重复 ----

        # ---- 积分门槛（2026-12-07 定稿规则）----
        # ① 文案创作永久免费（登录即可用）；
        # ② 其他耗算力功能：账号积分 ≥ 门槛（默认 50）才解锁；
        # ③ 只拦「新提交任务」。已经排队/正在生成的任务，其进度查询、取结果、下载、取消
        #    一律放行 —— 中途因为扣分跌破 50 也绝不断线，保证用户把这条视频跑完；
        # ④ 用户要「重新生成/再开一条」时才判断积分，不够就提示充值，充到 50 立即解锁。
        SUBMIT_PATHS = {
            "/ctl/cap/run", "/ctl/produce", "/ctl/pipeline/run",
            "/ctl/montage/plan",
            "/ctl/montage/revise", "/ctl/montage/run",
            "/ctl/deep/analyze", "/ctl/deep/plan", "/ctl/deep/render", "/ctl/deep/auto",
            "/ctl/tts-multi", "/ctl/ai-montage-plan", "/ctl/tool/run",
            "/ctl/script/storyboard", "/ctl/montage/storyboard", "/ctl/montage/storyboard-run",
            # 注意：/ctl/video/analyze 故意不在这里 —— 它只做「看画面 + 判断风格」，
            # 属于文案环节的辅助，和文案创作一样免费；否则积分不足时连风格都判断不出来。
            "/ctl/wb/voice/tts", "/ctl/wb/voice/clone",
            "/ctl/voice/create", "/ctl/voice/tts", "/ctl/voice/dub",
            "/ctl/music/generate", "/ctl/music/from-url",
            "/ctl/upload",          # 上传也要够 50 分解锁，防止低分账号灌满磁盘
        }
        is_submit = (request.method == "POST" and path in SUBMIT_PATHS)
        if is_submit and uphone and not logged:
            try:
                import user_store as _US
                _min = _US.min_unlock()
                _have = _US.credits_of(uphone)
                if _have < _min:
                    return JSONResponse({"ok": False, "need_unlock": True,
                                         "min": _min, "credits": _have,
                                         "error": f"该功能需账号积分 ≥ {_min} 分才解锁"
                                                  f"（你现在 {_have} 分）。文案创作一直免费；"
                                                  f"已经开始的生成任务会继续跑完、不会中断，"
                                                  f"充值到 {_min} 分后即可解锁全部功能。"},
                                        status_code=403)
            except Exception:
                pass

        is_asset = (path.startswith("/files/") or path.startswith("/ctl/wb/")
                    or path.startswith("/capfile") or path in ("/assets", "/storage")
                    or costly)
        public = (path in ADMIN_PAGE_PUBLIC
                  or path == "/" + ADMIN_PATH
                  or path == "/favicon.ico"
                  or path.endswith(".txt") or path.startswith("/.well-known/"))

        authed = bool(logged) or bool(uphone)

        if signed_ok:
            return await call_next(request)
        if not public and not authed and is_asset:
            if path.startswith("/ctl/") or path.startswith("/files/") or is_asset:
                return JSONResponse({"ok": False, "auth": True, "error": "请先登录"},
                                    status_code=401)
            from fastapi.responses import RedirectResponse
            return RedirectResponse("/login", status_code=307)

        # ---- 用户门：没注册/登录的用户不许用接口，但页面照常打开（登录入口在右上角弹层）----
        user_gate = os.environ.get("WB_USER_GATE", "1") not in ("0", "false", "off")
        pub_user = (path in ("/auth", "/login", "/favicon.ico",
                             "/ctl/user/register", "/ctl/user/login", "/ctl/user/me",
                             "/ctl/user/logout", "/ctl/user/plans", "/ctl/admin/auth-login",
                             "/ctl/wb/lock-status", "/ctl/proxy-status", "/ctl/wb/services",
                             "/ctl/voice/config",   # 只返回布尔与模型名，不下发任何密钥
                             "/ctl/copy-styles", "/ctl/languages",   # 静态清单，未登录也放行，保证下拉同源
                             # 未登录只能用「文案创作」这一件事（其余包括上传都要求登录 + 50 积分）
                             "/ctl/write-copy", "/ctl/copy-style-pick")
                    or path.startswith("/ctl/admin/") or path.startswith("/.well-known/")
                    or path.endswith(".txt"))
        if user_gate and not logged and not uphone and not pub_user:
            if path.startswith(("/ctl/", "/files/", "/capfile")):
                return JSONResponse({"ok": False, "need_user": True,
                                     "error": "请先注册或登录（手机号登录）"}, status_code=401)
            # 页面不跳转：未登录也能看到界面，点右上角「登录 / 注册」弹出窗口即可
            return await call_next(request)
    except Exception:
        pass  # 鉴权模块异常时不阻断正常访问
    return await call_next(request)


# ==================== CDN / 浏览器缓存：私有数据一律不缓存 ====================
# 背景：站点前面套了 CDN，如果 CDN 缓存了 /ctl/user/me、素材列表、后台接口，
# 换个账号就会看到**别人的**用户中心和后台数据（严重串台）。
# 这里统一给所有动态响应加 no-store，并声明 Vary: Cookie，让 CDN 不按 URL 复用。
_NO_CACHE_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico",
                 ".woff", ".woff2", ".ttf", ".webmanifest", ".map")


@app.middleware("http")
async def private_no_cache(request, call_next):
    resp = await call_next(request)
    try:
        p = request.url.path.lower()
        last = p.rsplit("/", 1)[-1]
        is_static = bool(last) and last.endswith(_NO_CACHE_EXT) and not p.startswith(
            ("/files/", "/capfile", "/ctl/"))
        if not is_static:
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private, max-age=0"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
            resp.headers["Vary"] = "Cookie"
            resp.headers["CDN-Cache-Control"] = "no-store"
            resp.headers["Surrogate-Control"] = "no-store"
            for h in ("etag", "last-modified", "age"):
                try:
                    del resp.headers[h]
                except Exception:
                    pass
    except Exception:
        pass
    return resp


def _lock_page():
    """锁定时整站只显示这一页自定义文字（无任何功能入口）。"""
    import html as _html
    msg = _html.escape(lock_message())
    return HTMLResponse(f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>系统维护中</title><style>
body{{margin:0;background:#0d1117;color:#e6edf3;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
min-height:100vh;display:flex;align-items:center;justify-content:center;}}
.box{{text-align:center;padding:30px;max-width:640px;}}
.ic{{font-size:52px;margin-bottom:16px;}}
.msg{{font-size:20px;font-weight:600;line-height:1.8;word-break:break-all;}}</style></head>
<body><div class="box"><div class="ic">&#128274;</div><div class="msg">{msg}</div></div></body></html>""")


@app.get("/")
def index():
    if WORKBENCH_LOCK.exists():
        return _lock_page()
    return FileResponse(Path(__file__).parent / "web" / "index.html")


@app.get("/login")
def login_page():
    """前台登录页：锁站时也保持可用（管理员靠它进后台解锁）。"""
    return FileResponse(Path(__file__).parent / "web" / "login.html")


@app.get("/auth")
def auth_page():
    """注册/登录不再单独开页面：统一回首页，由首页内部弹层处理（2026-12-07）。"""
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/", status_code=307)


ADMIN_PATH = (os.environ.get("ADMIN_PATH") or "admin").strip("/")
ADMIN_PAGE_PUBLIC = ("/login", "/ctl/admin/auth-login", "/ctl/admin/auth-status")


@app.get("/" + ADMIN_PATH, include_in_schema=False)
def admin_page():
    """后台管理页：访问路径可用环境变量 ADMIN_PATH 自定义（如 ADMIN_PATH=my-panel-881 → /my-panel-881）。
    自定义后旧 /admin 一律 404，防止扫描爆破。锁站时不锁定——管理员通过密码登录后在这里解锁网站。"""
    return FileResponse(Path(__file__).parent / "web" / "admin.html")


if ADMIN_PATH != "admin":
    @app.get("/admin", include_in_schema=False)
    def admin_page_blocked():
        """后台已启用自定义路径，旧地址不再暴露。"""
        raise HTTPException(404, "Not Found")


@app.get("/studio")
def studio_legacy():
    """原有 OpenMontage 创作台（v5 八视图）完整保留，从 /studio 进入，不影响原功能。"""
    if WORKBENCH_LOCK.exists():
        return _lock_page()
    p = Path(__file__).parent / "web" / "studio.html"
    if not p.exists():
        raise HTTPException(404, "原创作台页面不存在")
    return FileResponse(p)


# ---- 域名验证文件（微信/企业微信/抖音/百度/搜索引擎等平台验证）----
# 用法：把平台给的验证 txt 上传到服务器 /www/OpenMontage/web/verify/ 目录，
# 即可通过 https://ai.98jf.cn/文件名.txt 访问，无需重启。
VERIFY_DIR = Path(__file__).parent / "web" / "verify"


def _safe_verify_name(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and ".." not in name \
        and not name.startswith(".") and name.replace("-", "").replace("_", "") \
        .replace(".", "").isalnum()


@app.get("/{vfile}.txt")
def verify_txt(vfile: str):
    if not _safe_verify_name(vfile):
        raise HTTPException(404, "Not Found")
    p = VERIFY_DIR / f"{vfile}.txt"
    if not p.is_file():
        raise HTTPException(404, "Not Found")
    return Response(p.read_text(encoding="utf-8", errors="ignore"),
                    media_type="text/plain; charset=utf-8")


@app.get("/.well-known/{rest:path}")
def well_known(rest: str):
    """部分平台验证走 /.well-known/ 路径，对应服务器 /www/OpenMontage/web/verify/.well-known/ 子目录。"""
    if ".." in rest or rest.startswith("/"):
        raise HTTPException(404, "Not Found")
    p = VERIFY_DIR / ".well-known" / rest
    if not p.is_file() or not p.resolve().is_relative_to((VERIFY_DIR / ".well-known").resolve()):
        raise HTTPException(404, "Not Found")
    return Response(p.read_bytes())


@app.get("/ctl/claude-status")
def claude_status():
    try:
        v = subprocess.run(["bash", "-lc", "claude --version 2>&1 || echo MISSING"],
                           capture_output=True, text=True, timeout=15)
        out = (v.stdout or "").strip()
        return {"installed": bool(out) and "MISSING" not in out, "version": out[:200]}
    except Exception as e:
        return {"installed": False, "version": str(e)}


@app.get("/ctl/system")
def system():
    def run(cmd):
        try:
            r = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, timeout=12)
            return (r.returncode == 0, (r.stdout or r.stderr or "").strip()[:90])
        except Exception as e:
            return (False, str(e)[:90])
    claude_ok, claude_v = run("claude --version 2>/dev/null")
    ff_ok, ff_v = run("ffmpeg -version 2>/dev/null | head -1")
    node_ok, node_v = run("node -v 2>/dev/null")
    py_ok, py_v = run(f"{shlex.quote(str(PY_BIN))} -c 'import fastapi,uvicorn;print(\"deps ok\")' 2>/dev/null")
    try:
        backlot_ok = requests.get(BACKLOT + "/api/health", headers=BACKLOT_HEADERS, timeout=4).status_code == 200
    except Exception:
        backlot_ok = False
    tools_ok = RUNNER.exists()
    direct_ok = (Path(__file__).resolve().parent / "direct_api.py").exists()
    return {
        "claude": {"ok": claude_ok, "info": claude_v},
        "ffmpeg": {"ok": ff_ok, "info": ff_v},
        "node": {"ok": node_ok, "info": node_v},
        "deps": {"ok": py_ok, "info": py_v},
        "backlot": {"ok": backlot_ok, "info": "127.0.0.1:4750"},
        "tools": {"ok": tools_ok, "info": "tool_runner.py" if tools_ok else "缺失，请上传 tool_runner.py"},
        "direct": {"ok": direct_ok, "info": "direct_api.py（独立API直连）" if direct_ok else "缺失，请上传 direct_api.py"},
    }


@app.get("/ctl/proxy-status")
def proxy_status():
    try:
        r = requests.get(BACKLOT + "/api/health", headers=BACKLOT_HEADERS, timeout=5)
        return {"ok": r.status_code == 200, "status": r.status_code,
                "body": r.text[:200], "upstream": BACKLOT}
    except Exception as e:
        return {"ok": False, "status": 0, "body": str(e)[:200], "upstream": BACKLOT}


@app.get("/ctl/build")
def build_info():
    """自证接口：告诉前端「当前跑着的是哪一版代码、进程是什么时候起的」。
    用户改完代码只传文件不重启 pm2，跑的还是老进程 —— stale=True 就是这个情况。
    前端拿这个在顶部亮红条，避免「改了十几遍全没生效」再发生。"""
    code_mtime = 0.0
    try:
        code_mtime = os.path.getmtime(__file__)
    except OSError:
        pass
    return {"ok": True,
            "boot": _BOOT_ID,
            "started_at": round(_BOOT_TS, 3),
            "uptime_s": int(time.time() - _BOOT_TS),
            "code_mtime": round(code_mtime, 3),
            # 代码比进程新 → 进程还在跑旧代码，必须 pm2 restart 才生效
            "stale": bool(code_mtime and code_mtime > _BOOT_TS + 2),
            "features": ["clone_no_fallback", "single_audio", "single_video",
                         "duration_align", "mix_original", "slim_button"]}


@app.get("/ctl/cost")
def cost_status():
    """今日真实外呼用量（配音字符/次数、文案翻译次数、成片次数）与上限。
    前端显示一行小字，让用户自己看得见花了多少，不用猜。"""
    try:
        import cost_guard as _CG
        return {"ok": True, **_CG.snapshot()}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.get("/ctl/pipelines")
def pipelines():
    return [{"id": i, "name": n, "desc": d} for i, n, d in PIPELINES]


@app.post("/ctl/produce")
def produce(body: ProduceBody):
    if not body.prompt.strip():
        raise HTTPException(400, "需求内容不能为空")
    try:
        v = subprocess.run(["bash", "-lc", "command -v claude"],
                           capture_output=True, text=True, timeout=10)
        if v.returncode != 0:
            raise HTTPException(500, "服务器未安装 claude 命令")
    except subprocess.TimeoutExpired:
        raise HTTPException(500, "检查 claude 命令超时")
    job_id = uuid.uuid4().hex[:10]
    job = {"id": job_id, "prompt": body.prompt, "started": time.time(),
           "log": f"/studio_logs/job_{job_id}.log", "proc": None,
           "finished": None, "exit_code": None, "phone": _me_phone()}
    with _jobs_lock:
        _jobs[job_id] = job
    _ctx_thread(_run_job, (job_id, body.prompt), "produce-job")
    return {"ok": True, "job_id": job_id}


@app.get("/ctl/jobs")
def jobs():
    out = []
    for j in _jobs.values():
        if not _can_see(j):
            continue
        running = j.get("finished") is None and j.get("proc") is not None
        out.append({"id": j["id"], "prompt": j["prompt"][:120], "started": j["started"],
                    "running": running, "finished": j.get("finished"), "exit_code": j.get("exit_code")})
    out.sort(key=lambda x: -x["started"])
    return out


@app.get("/ctl/jobs/{job_id}/log")
def job_log(job_id: str, offset: int = 0):
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if not _can_see(job):
        raise HTTPException(403, "无权查看该任务")
    log_path = LOG_DIR / f"job_{job_id}.log"
    if not log_path.exists():
        return {"text": "", "offset": 0, "running": True}
    data = log_path.read_text(encoding="utf-8", errors="ignore")
    text = data[offset:] if offset < len(data) else ""
    return JSONResponse({"text": text, "offset": len(data),
                         "running": job.get("finished") is None,
                         "exit_code": job.get("exit_code")})


@app.post("/ctl/stop/{job_id}")
def stop_job(job_id: str):
    job = _jobs.get(job_id)
    if not job or job.get("proc") is None:
        raise HTTPException(404, "任务不存在或已结束")
    if not _can_see(job):
        raise HTTPException(403, "无权停止该任务")
    subprocess.run(["bash", "-lc", f"pkill -P {job['proc'].pid}; kill {job['proc'].pid}"],
                   capture_output=True)
    return {"ok": True}


# ==================== 独立能力 API 直连（v4 新增，不依赖官方 tools）====================

CONFIG_PATH = PROJECT_DIR / "api_keys.json"


@app.get("/ctl/caps")
def caps_list():
    """独立能力清单（声音克隆/口型同步/混剪）。"""
    out = {k: {"name": v["name"], "cat": v["cat"], "fields": v["fields"]}
           for k, v in DAPI.CAPABILITIES.items()}
    return {"ok": True, "capabilities": out,
            "note": "直接对接第三方 API，不依赖官方 agent/tools"}


@app.get("/ctl/keys")
def keys_get():
    """读取已配置的 API Key（返回掩码 + 是否已配置）。"""
    cfg = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    env_keys = ["ELEVENLABS_API_KEY", "FISH_AUDIO_API_KEY", "KLING_API_KEY", "HEYGEN_API_KEY"]
    out = {}
    import os
    for k in env_keys:
        val = cfg.get(k) or os.environ.get(k, "")
        out[k] = {"set": bool(val), "mask": (val[:4] + "****" + val[-4:]) if len(val) > 8 else ("****" if val else "")}
    return {"ok": True, "keys": out}


@app.post("/ctl/keys")
def keys_set(body: dict):
    """保存 API Key 到 api_keys.json（同时注入 os.environ 和 .env）。"""
    cfg = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    changed = 0
    for k, v in body.items():
        if k.endswith("_API_KEY") and isinstance(v, str):
            v = v.strip()
            if v:
                cfg[k] = v
                os.environ[k] = v
                changed += 1
            elif k in cfg:
                cfg.pop(k)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    # 同步写入 .env（供子进程/工具读取）
    env_path = PROJECT_DIR / ".env"
    lines = []
    if env_path.exists():
        lines = [ln for ln in env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                 if not any(ln.strip().startswith(k + "=") for k in cfg)]
    for k, v in cfg.items():
        lines.append(f"{k}={v}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "saved": changed, "keys": list(cfg.keys())}


class CapRunBody(BaseModel):
    capability: str
    params: dict = {}


def _charge_refund(cinfo, result, label):
    """扣分失败退回：result 非 ok 时把本次扣的积分原路退回（幂等：cost<=0 不动）。"""
    try:
        _cost = int((cinfo or {}).get("cost") or 0)
        _ph = (cinfo or {}).get("phone") or ""
        if _cost > 0 and _ph and not (result or {}).get("ok"):
            import user_store as _US
            _US.add_credits(_ph, _cost, f"退回：{label}")
    except Exception:
        pass


def _charge_deny(cinfo):
    """扣分失败时给前端的标准拒绝返回体。"""
    return {"ok": False, "need_credits": True, "need_unlock": bool(cinfo.get("need_unlock")),
            "min": cinfo.get("min"), "error": cinfo.get("error") or "积分不足，请先充值",
            "need": cinfo.get("need"), "credits": cinfo.get("credits")}


# 能力级备用链路：主能力报错/欠费/超时 → 自动换一家同样能干的活
CAP_FALLBACK = {
    "ark_seedance_t2v": ["kling_text2video"],
    "kling_text2video": ["ark_seedance_t2v"],
    "kling_image2video": ["ark_seedance_i2v"],
    "ark_seedance_i2v": ["kling_image2video"],
    "doubao_tts": ["xfyun_tts"],
    "kling_photo_talk": ["photo_talk_hybrid", "wan_photo_talk"],
    "photo_talk_hybrid": ["kling_photo_talk", "wan_photo_talk"],
}


def _cap_fallback_params(cap, target, p):
    """把主能力的参数翻译成备用能力认的参数；翻不了就返回 None（不硬塞）。"""
    p = dict(p or {})
    if {cap, target} <= {"ark_seedance_t2v", "kling_text2video"}:
        return {"prompt": p.get("prompt") or "", "duration": str(int(float(p.get("duration") or 5))),
                "aspect_ratio": p.get("ratio") or p.get("aspect_ratio") or "9:16",
                "output_path": p.get("output_path")}
    if {cap, target} <= {"kling_image2video", "ark_seedance_i2v"}:
        out = {"image_path": p.get("image_path"), "prompt": p.get("prompt") or "",
               "duration": int(float(p.get("duration") or 5)),
               "output_path": p.get("output_path")}
        if target == "ark_seedance_i2v":
            out["ratio"] = p.get("aspect_ratio") or p.get("ratio") or "9:16"
        else:
            out["aspect_ratio"] = p.get("ratio") or p.get("aspect_ratio") or "9:16"
        return out if out.get("image_path") else None
    if cap == "doubao_tts" and target == "xfyun_tts":
        return {"text": p.get("text") or "", "speed": 50}
    if cap in ("kling_photo_talk", "photo_talk_hybrid", "wan_photo_talk") and             target in ("kling_photo_talk", "photo_talk_hybrid", "wan_photo_talk"):
        return {"image_path": p.get("image_path"), "audio_path": p.get("audio_path"),
                "prompt": p.get("prompt") or "", "duration": int(float(p.get("duration") or 10)),
                "aspect_ratio": p.get("ratio") or p.get("aspect_ratio") or "9:16",
                "output_path": p.get("output_path")}
    return None


@app.post("/ctl/cap/run")
def cap_run(body: CapRunBody, request: Request):
    """直接调用独立能力（同步；混剪/口型同步耗时较长，前端显示加载态）。
    防重复扣积分：相同 capability+params 的请求在 TTL 内只真实执行一次，
    网络卡了/双击/刷新重提交 → 直接复用刚才的结果或提示任务进行中。
    扣分顺序（2026-12-07 修）：先查重、再校验、最后扣分；执行失败原路退回。"""
    k = IDEM.key("cap:" + body.capability, body.params)
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}          # 复用结果 → 一分不扣
    if busy:
        return {"ok": False, "busy": True,
                "error": "相同的任务正在处理中，请勿重复点击（防重复扣积分）"}
    # 原子占位必须早于扣分：双击/并发请求只有一条能进入真实调用，
    # 避免旧版 check 与 start 之间出现竞态导致重复生成、重复扣费。
    if not IDEM.start(k):
        return {"ok": False, "busy": True,
                "error": "相同的任务正在处理中，请勿重复点击（防重复扣积分）"}
    # 视频类能力按时长加价：10 秒（>5s）按 2 个计费单位（成本随秒数线性涨）
    _qty = 1
    try:
        if body.capability in ("kling_photo_talk", "kling_image2video", "wan_photo_talk", "photo_talk_hybrid"):
            _d = float((body.params or {}).get("duration") or 5)
            _qty = 2 if _d > 5.5 else 1
    except Exception:
        _qty = 1
    # 抠图「预览」免扣分（2026-12-08）：用户切背景要先看到效果再决定生成，
    # 预览只跑本地 rembg（几秒 CPU，无外部费用），不能因为反复试背景扣积分。
    # 只允许 photo_matting 走 preview，其它能力照常计费；仍受 heavy 桶限流。
    _pv = bool((body.params or {}).get("preview")) and body.capability == "photo_matting"
    if _pv:
        okc, cinfo = True, {"cost": 0, "phone": ""}
    else:
        okc, cinfo = UAPI.charge(request, body.capability, _qty)
    if not okc:
        IDEM.finish(k, None)   # 未真正调用，释放占位，允许充值后重试
        return {"ok": False, "need_credits": True,
                "need_unlock": bool(cinfo.get("need_unlock")),
                "min": cinfo.get("min"),
                "error": cinfo.get("error") or "积分不足，请先充值",
                "need": cinfo.get("need"), "credits": cinfo.get("credits")}
    result = {"ok": False, "error": "调用失败"}
    # 音画时长对齐（全站强制规则）：口型同步链路先把配音拟合到源视频时长再提交
    if body.capability == "tencent_lipsync" and \
            str((body.params or {}).get("driver") or "") == "OriginalVoice":
        try:
            from pathlib import Path as _P
            _p2 = dict(body.params or {})
            _vd = DAPI.media_duration_s(_p2.get("ref_video_url") or "")
            _au = str(_p2.get("audio_url") or "")
            _ap = DAPI._resolve_upload(_au.split("?")[0].rsplit("/", 1)[-1]) if _au else None
            if _vd > 1.0 and _ap:
                _out = DAPI._outdir() / ("lsfit_" + _P(_ap).name)
                _fr = DAPI.fit_audio_duration(_ap, _vd, out_path=str(_out))
                if _fr.get("ok") and _fr["data"].get("path") and \
                        _fr["data"].get("mode") not in ("skip", "as_is"):
                    _base = (os.environ.get("P2V_PUBLIC_BASE") or "https://ai.98jf.cn").rstrip("/")
                    _p2["audio_url"] = f"{_base}/capfile/{_P(_fr['data']['path']).name}"
                    body.params = _p2
        except Exception:
            pass
    try:
        result = DAPI.call(body.capability, body.params)
        # 主能力失败（欠费/Key失效/超时/5xx）→ 自动切备用能力，用户无感
        if not (result or {}).get("ok") and LLM.should_retry((result or {}).get("error")):
            for _tgt in CAP_FALLBACK.get(body.capability, []):
                _fp = _cap_fallback_params(body.capability, _tgt, body.params)
                if _fp is None:
                    continue
                try:
                    _r2 = DAPI.call(_tgt, _fp)
                except Exception as _e:
                    _r2 = {"ok": False, "error": str(_e)[:200]}
                if (_r2 or {}).get("ok"):
                    _d = dict(_r2.get("data") or {})
                    if not _d.get("output") and _d.get("file"):
                        _d["output"] = _d["file"]          # 兼容讯飞等返回字段
                    _r2["data"] = _d
                    _r2["fallback_from"] = body.capability
                    _r2["fallback_to"] = _tgt
                    result = _r2
                    break
                result = _r2
        return result
    except Exception as e:
        result = {"ok": False, "error": str(e)[:300]}
        return result
    finally:
        # 没跑成功就不该扣分：原路退回（避免网络/参数问题白扣用户积分）
        try:
            _cost = int(cinfo.get("cost") or 0)
            _ph = cinfo.get("phone") or ""
            if _cost > 0 and _ph and not (result or {}).get("ok"):
                import user_store as _US
                _US.add_credits(_ph, _cost, f"退回：{body.capability} 未执行成功")
        except Exception:
            pass
        IDEM.finish(k, result if (result or {}).get("ok") else None)


class WriteCopyBody(BaseModel):
    keywords: str = ""
    scene: str = ""
    language: str = "zh"
    duration: int = 60
    video_s: float = 0.0          # 上传视频的真实时长（秒），>0 时优先
    video_name: str = ""          # 上传视频文件名；video_s 缺失时后端本地 ffprobe 兜底
    style: str = ""
    platform: str = ""
    extra: str = ""
    voiceover: bool = True      # False = 无口播模式（只写画面+字幕，不写台词）


# ===== 音画时长对齐：按目标配音语种反推中文字数上限（2026-12-08）=====
# 场景：外贸老板中文写稿 → 翻译成英/西/葡等外语 → TTS 朗读。翻译后字数会膨胀，
# 若仍按「中文 4 字/秒」写稿，外语配音一定超出视频画面。
# 下表 = 每秒允许的中文字数（已含翻译膨胀系数），宁短勿长：短了末尾留白自然，
# 长了声音会拖到画面外（用户核心痛点）。纯本地计算，不调用任何大模型。
_SPEECH_RATE_ZH = {
    "zh": 4.0, "yue": 3.8,
    "ja": 3.3, "ko": 3.3,
    "en": 3.0, "de": 2.8, "fr": 2.8, "es": 2.9, "pt": 2.9, "it": 2.9,
    "ru": 2.7, "nl": 2.8, "pl": 2.8, "hu": 2.7, "tr": 2.9,
    "ar": 2.8, "hi": 2.9, "id": 3.0, "vi": 3.0, "th": 2.9,
    "ms": 3.0, "fil": 3.0,
}


def copy_char_limit(video_s, lang="zh", safety=0.92):
    """视频真实时长 → 该语种的字数/字符数上限。safety 留 8% 给句间停顿与 TTS 首尾静音。

    2026-12-08 修正：语速统一用 _SPEECH_RATE_TARGET（含空格字符/秒，实测口径）。
    以前这里取 _SPEECH_RATE_ZH（en=3.0），英文被当成「每秒 3 个字符」，
    算出来的篇幅只有实际的 1/4，模型写不够就自己加长，最后还是念不完。
    """
    try:
        v = float(video_s or 0)
    except Exception:
        v = 0.0
    if v <= 0:
        return 0
    l = (lang or "zh").lower()
    rate = _SPEECH_RATE_TARGET.get(l) or _SPEECH_RATE_ZH.get(l, 3.0)
    return max(8, int(v * rate * safety))


def trim_copy_to_limit(text, limit):
    """生成后本地按句裁剪到字数上限（不切半句、不调用模型）。
    返回 (裁剪后文案, 是否裁剪过)。"""
    t = (text or "").strip()
    if limit <= 0 or len(t) <= limit:
        return t, False
    import re as _re
    # 按句末标点切，保留标点（中英标点都要认，否则英文只能硬切、会切碎单词）
    parts = _re.split(r'(?<=[。！？!?；;，,、.：:\n])', t)
    buf = ""
    for seg in parts:
        if len(buf) + len(seg) > limit:
            break
        buf += seg
    if len(buf) >= int(limit * 0.6):
        return buf.strip(), True
    # 首句就超长：硬切到上限，尽量落在最后一个标点
    cut = t[:limit]
    m = list(_re.finditer(r'[。！？!?；;，,、.：:]', cut))
    if m and m[-1].end() >= int(limit * 0.5):
        cut = cut[:m[-1].end()]
    else:
        sp = cut.rfind(" ")          # 英文按词退一格，别切出半截单词
        if sp >= int(limit * 0.7):
            cut = cut[:sp]
    return cut.strip(), True


# ===== 音画时长对齐 · 翻译/译文侧（2026-12-08）=====
# 和上面的 _SPEECH_RATE_ZH（写中文稿时每秒允许多少中文字）不同：这里算的是
# 「任意语种文本」用正常语速朗读每秒多少字符（含空格），用来判断译文会不会超时。
# 用户核心诉求：10 秒视频 → 中文稿和翻成任何语言的译文，朗读时长都要≈10 秒；
# 译文超长时必须输出「精简版译文」，不能拖到画面外。
_SPEECH_RATE_TARGET = {
    "zh": 4.2, "yue": 4.0, "ja": 5.5, "ko": 4.6,
    # 拉丁语系实测：TTS 正常语速约每分钟 140-155 词的量级，折成「含空格字符/秒」约 12.5-13。
    # 以前写 15 是偏乐观的，估出来 27 秒、真念出来 31 秒，用户看到的就是「还是比视频长」。
    "en": 13.0, "es": 13.0, "pt": 13.0, "it": 13.0,
    "fr": 12.5, "de": 12.5, "ru": 12.5, "nl": 12.5,
    "pl": 12.5, "hu": 12.5, "tr": 12.5, "ar": 12.0,
    "hi": 12.0, "id": 13.0, "vi": 13.0, "th": 9.5,
    "ms": 13.0, "fil": 13.0,
}

# 「精简」一步到位：不留刚好卡满，直接压到比视频短 2.5 秒，给首尾静音和换气留余地。
SLIM_MARGIN_S = 2.5


def speech_target_s(video_s, margin=SLIM_MARGIN_S):
    """视频时长 → 朗读时长目标（默认比视频短 2.5 秒，最少 3 秒）。"""
    try:
        v = float(video_s or 0)
    except Exception:
        v = 0.0
    if v <= 0:
        return 0.0
    return max(3.0, v - float(margin or 0))


def est_speech_seconds(text, lang="zh"):
    """估算一段文本用目标语种正常语速朗读需要多少秒（纯本地，不调模型）。"""
    t = str(text or "").strip()
    if not t:
        return 0.0
    rate = _SPEECH_RATE_TARGET.get((lang or "zh").lower(), 14.0)
    return len(t) / max(0.5, rate)


def speech_char_budget(video_s, lang="zh", safety=0.92):
    """视频真实时长 → 该语种允许的最大字符数（含 8% 余量，宁短勿长）。"""
    try:
        v = float(video_s or 0)
    except Exception:
        v = 0.0
    if v <= 0:
        return 0
    rate = _SPEECH_RATE_TARGET.get((lang or "zh").lower(), 14.0)
    return max(8, int(v * rate * safety))


def trim_translation_to_duration(text, lang="zh", video_s=0.0, safety=0.98):
    """把译文按「目标语种朗读时长 ≤ 视频时长」本地裁剪（按句切、不切半句、不调模型）。
    返回 (裁剪后文本, 是否裁剪过, 估算朗读秒数)。video_s<=0 时原样返回。
    这是翻译/手写译文超长时的最后一道本地兜底（前置还有模型「精简翻译」）。"""
    t = (text or "").strip()
    est = est_speech_seconds(t, lang)
    if video_s <= 0 or not t:
        return t, False, round(est, 1)
    budget = speech_char_budget(video_s, lang, safety=safety)
    if budget <= 0 or len(t) <= budget:
        return t, False, round(est, 1)
    import re as _re
    # 中英标点都切（英文靠 . ! ? ; ,）
    parts = _re.split(r'(?<=[。！？!?；;，,、\.\n])', t)
    buf = ""
    for seg in parts:
        if len(buf) + len(seg) > budget:
            break
        buf += seg
    if len(buf) >= int(budget * 0.55):
        cut = buf.strip()
    else:
        cut = t[:budget].strip()
        m = list(_re.finditer(r'[。！？!?；;，,、\.]', cut))
        if m and m[-1].end() >= int(budget * 0.5):
            cut = cut[:m[-1].end()].strip()
    return cut, True, round(est_speech_seconds(cut, lang), 1)


# 多语言映射（代码 -> 中文名称）：覆盖外贸常用的亚洲/东南亚/欧洲语种。
# 前端文案页语言下拉与此表一一对应；语言代码同时用于 DeepSeek 文案生成。
LANGUAGE_NAMES = {
    "zh": "中文", "yue": "粤语", "en": "英语", "ja": "日语", "ko": "韩语",
    "de": "德语", "fr": "法语", "es": "西班牙语", "pt": "葡萄牙语", "it": "意大利语",
    "ru": "俄语", "ar": "阿拉伯语", "hi": "印地语", "id": "印尼语", "vi": "越南语",
    "th": "泰语", "tr": "土耳其语", "ms": "马来语", "fil": "菲律宾语", "pl": "波兰语",
    "hu": "匈牙利语", "nl": "荷兰语",
}


# ==================== 文案风格注册表（传给大模型的硬指令，不是摆设） ====================
# 每种风格的 rules 是给模型的强制写法规则：结构、开头、语气全部不同，保证
# 客户选不同风格出来的是完全不同的文案。新增风格在这里加一条即可，前端自动同步。
COPY_STYLES = {
    "科普型": {
        "label": "科普型（讲原理讲知识）",
        "rules": (
            "【科普型风格 · 必须严格执行】\n"
            "- 开头：用一个大多数人不知道的冷知识或常见误区切入（如「90%的人都以为…其实错了」），不许用「家人们」「宝子」这类叫卖词。\n"
            "- 中间：讲清楚产品背后的原理或知识（为什么这样做、材料/工艺/参数意味着什么），至少讲 2 个知识点，要用具体数字或事实支撑，不许空喊「质量好」。\n"
            "- 语气：客观、像懂行的朋友给你讲明白一件事，不用感叹号轰炸。\n"
            "- 结尾：一句「看懂了再选不吃亏」式的收尾 + 引导联系咨询。"
        ),
    },
    "工厂实拍型": {
        "label": "工厂实拍型（带你逛工厂）",
        "rules": (
            "【工厂实拍型风格 · 必须严格执行】\n"
            "- 开头：用第一人称带观众视角切入（如「今天带你们直接进车间，看看这批货是怎么做出来的」），画面感强，仿佛镜头就在车间里。\n"
            "- 中间：按生产流程顺序讲（原料→机器/工艺→半成品→质检→打包发货），至少走 3 个环节，每个环节点出真实细节（机器在干什么、工人怎么检、包装怎么保护）。\n"
            "- 必须强调：源头工厂自产自销、没有中间商、批发的价格优势来自省掉的环节。\n"
            "- 结尾：一句「厂里直发，随时来看厂验货」式的收尾 + 引导联系拿货。"
        ),
    },
    "对比测评": {
        "label": "对比测评（货比三家）",
        "rules": (
            "【对比测评风格 · 必须严格执行】\n"
            "- 开头：直接抛出对比悬念（如「同样是XX，为什么价格能差三倍？今天拆开给你看」）。\n"
            "- 中间：做横向对比，至少对比 3 个维度（如面料/克重/做工/耐用度/价格逻辑），每个维度先说普通产品什么样、再说我们的产品什么样，用「普通款 vs 这款」的句式，必须给判断标准（教观众怎么一眼分辨好坏）。\n"
            "- 语气：像测评博主，讲证据讲标准，不贬低同行不夸大。\n"
            "- 结尾：一句「记住这几点，买回去不吃亏」式总结 + 引导联系拿样品对比。"
        ),
    },
    "问答型": {
        "label": "问答型（客户问什么答什么）",
        "rules": (
            "【问答型风格 · 必须严格执行】\n"
            "- 全文结构就是连续的自问自答：选 3-4 个客户最关心的问题，每个问题单独成段。\n"
            "- 问题必须真实像客户会问的（如「能不能机洗？」「起订量多少？」「和市面上的有什么区别？」「发货运费谁出？」），问题用问句原样呈现。\n"
            "- 每个回答 2-3 句：先直接给答案，再补一句原因或细节，不许绕弯子。\n"
            "- 开头一句引入（如「关于XX，被问得最多的就这几个问题，一次说清楚」），结尾一句引导（还有其他问题直接联系我们）。"
        ),
    },
    "价值干货": {
        "label": "价值干货（收藏向避坑指南）",
        "rules": (
            "【价值干货风格 · 必须严格执行】\n"
            "- 定位是纯干货分享，先给价值再带产品：开头承诺「看完这条你能省下不少冤枉钱/少踩坑」，让观众想收藏。\n"
            "- 中间：给一条可操作的清单或避坑指南（如「挑选XX记住这 4 点：第一…第二…第三…第四…」），每一点都要具体可执行（教摸手感、看标签、问克重这类动作），不许只讲自己产品。\n"
            "- 产品只在结尾自然带出：这样挑的东西我们工厂就是这么做的，顺势引出优势。\n"
            "- 结尾：一句「收藏起来慢慢看，拿货前先对一遍」式收尾 + 引导联系。"
        ),
    },

    # ================= 以下 8 种为新增风格 =================
    "场景种草型": {
        "label": "场景种草型（居家搭配 · 氛围感）",
        "rules": (
            "【场景种草型风格 · 必须严格执行】\n"
            "【风格内核】你不是在卖产品，你是在让观众想住进这个画面里。产品是生活场景的一部分，先给氛围，再给产品。\n"
            "【写法】\n"
            "- 开头不要提产品，先把镜头放进一个真实的居家瞬间：清晨拉开窗帘、午后靠在床头、深夜开一盏小灯、周末窝在沙发。用时间、光线、声音、温度这些具体细节立住氛围。\n"
            "- 中段让产品在这个场景里自然出现，讲它给这一刻带来什么改变（手按下去的回弹、靠上去的支撑、颜色和床品的搭配），只讲感受和画面，不堆参数。\n"
            "- 参数最多带一句，且要包在场景里说（如「这个厚度靠在床头看书刚刚好」），不许单独念规格。\n"
            "- 结尾把氛围收回产品，用一句轻引导（想把这个卧室搬回家，可以联系我们看色卡/搭配方案）。\n"
            "【禁止】叫卖词、促销口号、价格、清仓、感叹号轰炸、参数罗列。\n"
            "【灵活度】场景由你按产品品类自选最贴切的一个（卧室、客厅、客房、民宿、样板间都可以），句式、顺序、比喻你自由组织，但必须让人读完脑海里有一间房子，而不是一串卖点。"
        ),
    },
    "福利引流型": {
        "label": "福利引流型（现货清仓 · 主打性价比）",
        "rules": (
            "【福利引流型风格 · 必须严格执行】\n"
            "【风格内核】让观众在 3 秒内产生「这个现在不拿就亏了」的判断。靠的是实惠和紧迫，不是抒情。\n"
            "【写法】\n"
            "- 第一句直接抛福利：现货、清仓、活动价、整批出清、限量、加赠，任选其一开门见山，不铺垫。\n"
            "- 紧接着回答观众心里的疑问「便宜是不是有问题」，给 2 到 3 个成立的理由（工厂直发没有中间环节、库存周转一次性出清、整批走量所以压价、老款换季让利），把便宜的来源讲清楚。\n"
            "- 给明确的行动指令和限制条件（什么货、多少量、什么时候截止、怎么拿），让人知道下一步做什么。\n"
            "- 结尾一句催促但要体面（数量就这些，先报先留），引导立即联系报数量。\n"
            "【禁止】编造具体价格数字、编造库存数量、编造截止日期；不煽情、不讲原理长篇。价格一律用「活动价/清仓价」表述，具体报价交给私聊。\n"
            "【灵活度】福利点挑哪个由你按产品判断（清库存、换季、走量、尾货、组合装），句式自己组织，但每一句都要往「现在拿划算」这个方向推。"
        ),
    },
    "细节工艺型": {
        "label": "细节工艺型（面料 · 走线 · 拉链做工）",
        "rules": (
            "【细节工艺型风格 · 必须严格执行】\n"
            "【风格内核】用看得见的细节代替形容词，让懂行的人一眼服气。全程像镜头在放大，观众跟着你的手指看。\n"
            "【写法】\n"
            "- 开场直接给一个特写动作：手指划过缝线、拉链来回拉两次、面料对折按压、翻出内里、扯一下包边。先有动作，再有话。\n"
            "- 按工艺顺序走：面料（成分、克重、手感、透气/亲肤）→ 走线（针距密度、双线还是单线、直线是否歪）→ 拉链五金（顺滑度、齿距、拉头）→ 收边和内里（包边、锁边、有无线头）→ 耐用测试（水洗、揉搓、承重）。至少走 3 处，每处给一个可验证的判断标准。\n"
            "- 用对比或实测代替夸赞：不说「质量很好」，说「这一圈走下来针距是一样的，没有一处突然变稀」。\n"
            "- 结尾一句「细节经得起放大看」，邀请拿样、验货、来厂里看。\n"
            "【禁止】空喊质量好、高端、顶级；不许出现没做过的测试结论；不许把参数堆成清单念。\n"
            "【灵活度】挑哪几处细节讲由你按产品决定（有的产品重点在面料，有的在五金），但每一处都必须落到一个具体动作或具体标准上。"
        ),
    },
    "情感治愈型": {
        "label": "情感治愈型（舒适放松 · 卧室幸福感）",
        "rules": (
            "【情感治愈型风格 · 必须严格执行】\n"
            "【风格内核】观众买的不是产品，是「被好好照顾」的感觉。你要让他放松下来，而不是被推销。这一条面向终端消费者，不用批发口吻。\n"
            "【写法】\n"
            "- 语速放慢，句子短，多用第二人称你，像在耳边说话。\n"
            "- 从一个具体的疲惫瞬间切入：加班回家、深夜哄睡、肩膀发僵、翻来覆去睡不着。不要一上来讲产品。\n"
            "- 用触感、温度、气味、声音这些感官细节去写产品带来的改变（陷进去的那一下、贴着皮肤的温度、翻身没有声音）。\n"
            "- 把产品写成「给自己或家人一点照顾」的载体，而不是一件商品。\n"
            "- 结尾温柔收束，轻轻引导（想睡个好觉，可以从换一个枕头开始），不要喊立刻下单。\n"
            "【禁止】叫卖词、促销词、价格、清仓、感叹号、夸张承诺（治好失眠这类）、参数罗列。\n"
            "【灵活度】切入点按产品选（睡眠、颈椎、亲子、独居、老人），比喻和场景你自由写，但整篇必须让人情绪往下沉、身体放松，读起来不能有一点推销感。"
        ),
    },
    "外贸B端供货型": {
        "label": "外贸 B 端供货型（OEM · 起订量 · 供应链）",
        "rules": (
            "【外贸 B 端供货型风格 · 必须严格执行】\n"
            "【风格内核】读者是采购、进口商、品牌方、批发商，他们不关心好不好看，只关心这家工厂能不能长期稳定交货。你要给的是确定性和专业度。\n"
            "【写法】\n"
            "- 开头直接亮身份和能力：源头工厂、主营品类、OEM/ODM 能力、出口市场或合作模式，一句话交代清楚你能接什么单。\n"
            "- 中段按采购决策顺序给信息：产品线范围 → 可定制项（面料、尺寸、克重、颜色、包装、logo、洗标）→ 起订量与打样流程 → 交期与产能 → 品控方式（验货、抽检标准、装柜）→ 可提供的认证或检测报告。至少覆盖 3 项。\n"
            "- 用商务口吻，句子干净，多用名词、名词短语和数字，少用形容词和情绪词。\n"
            "- 结尾一个明确的商务邀约（发规格书、寄样、视频看厂、安排验厂），并说明联系方式在简介/私信。\n"
            "【禁止】编造未提供的产能、认证、起订量、客户名单、出口国家；这些信息没有就写「可按您的要求确认」，绝不许瞎报。不许用 C 端叫卖语气。\n"
            "【灵活度】重点讲哪几项由你按品类判断（面料类重定制，成品类重交期和品控），结构自己组织，但读起来必须像一个靠谱的供应商在谈合作，而不是主播在带货。"
        ),
    },
    "爆款钩子型": {
        "label": "爆款钩子型（开头直击卖点 · 节奏快）",
        "rules": (
            "【爆款钩子型风格 · 必须严格执行】\n"
            "【风格内核】信息密度压到最高，3 秒抓停，一句话一个点，不留任何废话。\n"
            "【写法】\n"
            "- 第一句就是最强卖点或反差结论，控制在 12 个字以内，不许有任何铺垫和自我介绍。\n"
            "- 之后每一句独立成立，单独截出来做字幕也看得懂；一句只讲一件事。\n"
            "- 节奏短促，多用动词和数字，每 2 到 3 句给一个新信息，不重复同一个意思。\n"
            "- 全篇最多 3 个卖点，砍掉所有形容词铺垫和过渡句。\n"
            "- 结尾一句极短的行动指令（要的扣 1、私信我、点下面），不超过 8 个字。\n"
            "【禁止】长句、背景铺垫、客套开头（大家好/今天给大家介绍）、抒情、解释性从句。\n"
            "【灵活度】钩子用哪种（反问、反差、数字、结论前置、痛点直击）由你按产品选最狠的那个，但第一句必须让人停手，全篇不许出现一句可以把删掉还不影响理解的话。"
        ),
    },
    "口碑证言型": {
        "label": "口碑证言型（客户反馈 · 实拍返图）",
        "rules": (
            "【口碑证言型风格 · 必须严格执行】\n"
            "【风格内核】让第三方替你说，用别人的嘴消除疑虑。你说的每句好话都要有来源。\n"
            "【写法】\n"
            "- 开头直接抛一句客户原话或一个真实场景（上次有个做批发的客户说、有个客户拿回去第二天又来补单），把观众拉进别人的判断里。\n"
            "- 中段给 2 到 3 条不同类型的反馈，覆盖不同角色：老客户复购、新客户第一单、终端用户用完的感受。每条都要落到具体细节（他为什么回头、哪一点打动他、返图里能看到什么）。\n"
            "- 允许描述返图/实拍的画面（客户发来的照片里床头那一排、微信里那段语音），让证据可见。\n"
            "- 结尾一句「他们都在回头拿，你也可以先拿样试」，引导联系。\n"
            "【禁止】编造具体人名、具体销量、精确复购率、假截图内容；表述要用「有客户反馈」「不少客户提到」这类站得住的写法，不许伪造精确数字和对话细节。\n"
            "【灵活度】反馈的组合方式由你按产品选（批发客户 + 终端用户、老客 + 新客、好评 + 小抱怨后转好），但每一条都必须像真的有人这么说过，不能写成自我表扬。"
        ),
    },
    "新品首发型": {
        "label": "新品首发型（上新介绍 · 新款预览）",
        "rules": (
            "【新品首发型风格 · 必须严格执行】\n"
            "【风格内核】制造「你先看到了」的新鲜感，把新在哪讲清楚，让人有想看实物、想先挑的冲动。\n"
            "【写法】\n"
            "- 开头直接亮新品（新款到了、这批新花色刚下机、首发先给你们看），语气带一点抢先感。\n"
            "- 中段按「新在哪」来讲：花色/颜色的变化 → 面料或工艺的升级 → 规格或结构的调整 → 和上一代或市面常见款的区别 → 适合什么季节、什么客群。至少讲 2 个具体变化点。\n"
            "- 描述颜色和面料要有画面词（奶油白、雾霾蓝、低饱和、磨毛的哑光感、带一点肌理），不要说「很好看」「很高级」。\n"
            "- 说明现货情况（已备货、可先看样、色卡可发），给出先挑的路径。\n"
            "- 结尾一句「新款数量就这些，先看的先挑」，引导联系拿样或看色卡。\n"
            "【禁止】编造花色数量、库存数量、上市时间；没有的信息不写。不许把新品写成促销清仓。\n"
            "【灵活度】重点讲哪个变化由你按产品决定（花色款重颜色和搭配，功能款重面料和结构），句式自由，但必须让人感觉到「这是新的东西」，而不是旧款换个说法。"
        ),
    },
}

# 风格执行总规则：插到每条文案 prompt 里，要求模型先理解风格内核再动笔，写完自检是否串味
STYLE_DISCIPLINE = (
    "\n【风格执行 · 最高优先级】\n"
    "本条文案必须严格按「{style}」这一种风格来写，风格优先级高于其他所有要求，风格之间不得混用。\n"
    "动笔前先在内部想清楚三件事：① 这个风格的内核是什么、读者是谁、要打动他哪一点；"
    "② 用什么结构、句式、节奏去实现它（不要套用其他风格的模板）；"
    "③ 这个产品有哪些具体细节能支撑这个风格（用真实细节，不许空喊）。\n"
    "写完做一次自检：如果这篇文案换到另一个风格下也能用，说明风格没写到位，必须重写到只有这个风格才成立为止。\n"
    "风格规则给的是内核和边界，具体句子、顺序、比喻由你按产品特点灵活组织，不要写成填空模板。"
)


@app.get("/ctl/languages")
def languages():
    """前端语言下拉数据源（代码 -> 中文名），与文案生成映射保持一致。"""
    return LANGUAGE_NAMES


@app.get("/ctl/copy-styles")
def copy_styles():
    """前端文案风格下拉数据源（key -> 显示名），与模型风格指令注册表保持一致。"""
    return [{"key": k, "label": v["label"]} for k, v in COPY_STYLES.items()]


class StylePickBody(BaseModel):
    keywords: str = ""
    scene: str = ""
    text: str = ""


@app.post("/ctl/copy-style-pick")
def copy_style_pick(body: StylePickBody):
    """按用户填的关键词/文案，自动推荐一个最合适的文案风格。
    纯分类、不写文案，所以免费也不扣积分；客户仍可自己改下拉。
    先本地关键词规则（瞬时），规则没命中才问一次模型（短输出，几秒内）。"""
    kw = (body.keywords or body.text or "").strip()
    if not kw:
        return {"ok": False, "error": "请先填写产品关键词"}
    style, hits = pick_style_by_text(kw, body.scene)
    source = "关键词规则"
    if len(hits) < 1:
        spec = (
            "你是短视频文案风格分类器。根据用户给的产品信息，从下面的风格里选唯一最合适的一个，"
            "只输出风格名本身，不要解释、不要引号、不要其它任何字：\n"
            + " / ".join(COPY_STYLES.keys())
            + f"\n产品信息：{kw[:600]}"
        )
        try:
            t, engine = _ai_text(spec)
        except Exception:
            t, engine = "", ""
        if t:
            t = t.strip().strip("「」\"'")
            for k in COPY_STYLES:
                if k in t:
                    style, source = k, f"模型判断（{engine}）"
                    break
    if style not in COPY_STYLES:
        style, source = next(iter(COPY_STYLES), ""), "通用默认"
    return {"ok": True, "style": style,
            "style_label": COPY_STYLES.get(style, {}).get("label", ""),
            "reason": ("命中：" + "、".join(hits[:3])) if hits else "按内容语义判断",
            "source": source}


@app.post("/ctl/write-copy")
def write_copy(body: WriteCopyBody):
    """第一步：根据关键词生成可编辑文案（DeepSeek，消耗 token）。
    防重复扣费：相同关键词+参数 15 分钟内直接复用上次结果。"""
    k = IDEM.key("write-copy", {"kw": body.keywords, "scene": body.scene,
                                "lang": body.language, "dur": body.duration,
                                "video_s": body.video_s, "video_name": body.video_name,
                                "style": body.style, "extra": body.extra})
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}
    if busy:
        return {"ok": False, "busy": True, "error": "同样的文案正在生成中，请勿重复点击"}
    IDEM.start(k)
    try:
        result = _write_copy_impl(body)
    finally:
        IDEM.finish(k, result if result.get("ok") and not result.get("fallback") else None)
    return result


def _write_copy_impl(body: WriteCopyBody):
    kw = (body.keywords or "").strip()
    if not kw:
        raise HTTPException(400, "关键词不能为空")
    # 用户没选风格（下拉停在「随机」）→ 按内容判断，判断不出来就随机给一个
    if not (body.style or "").strip():
        body.style = _random_style(kw, body.scene)
    lang = LANGUAGE_NAMES.get(body.language, body.language or "中文")
    parts = [
        "你是资深短视频口播文案写手。请只输出一段【自然口播稿】——就是人站在镜头前直接念出来的连贯文字，不要解释、不要调用任何工具、不要写代码。",
        f"主题关键词：{kw}",
    ]
    if body.scene:
        parts.append(f"使用场景/行业：{body.scene}")
    if body.style:
        # 风格硬指令：命中注册表就把该风格的强制写法规则整段塞给模型（不是一句带过）
        style_rules = COPY_STYLES.get(body.style, {}).get("rules", "")
        if style_rules:
            parts.append(style_rules)
        else:
            # 自定义风格（客户手填的文字）也原样传给模型并要求严格执行
            parts.append(f"【自定义风格 · 必须严格执行】整篇文案按「{body.style}」的风格来写，"
                         f"语气、用词、节奏都要符合这个风格的特征。")
        # 风格纪律：先想内核再动笔，写完自检是否串味
        parts.append(STYLE_DISCIPLINE.format(style=body.style))
    if body.platform:
        parts.append(f"投放平台：{body.platform}")
    # 音画时长对齐（2026-12-08）：优先用上传视频的真实时长，按目标配音语种
    # 反推中文字数上限；不再用客户手选的「目标时长」，避免配音拖到画面外。
    # 全部本地计算，不新增任何模型调用。
    video_s = float(body.video_s or 0)
    if video_s <= 0 and (body.video_name or "").strip():
        try:
            _vn = _FIND_UP(body.video_name.strip())
            if _vn:
                video_s = DAPI.media_duration_s(_vn)
        except Exception:
            video_s = 0.0
    target_s = video_s if video_s > 0 else float(body.duration or 0)
    # 文案是要直接念出来的：按「视频 - 2 秒」控篇幅，别写到刚好卡满
    char_limit = copy_char_limit(speech_target_s(target_s, 2.0) or target_s, body.language)
    _lang_l = (body.language or "zh").lower()
    _is_zh = _lang_l in ("zh", "yue", "cn")
    if char_limit:
        if _is_zh:
            parts.append(
                f"【字数硬约束 · 最重要】视频真实时长 {target_s:.1f} 秒，"
                f"中文稿严格控制在 {char_limit} 字以内（约 {target_s:.0f} 秒能念完），"
                f"宁可短一点也不要超；超了会念不完、声音会拖到画面外。"
                f"不要写标题、不要分点、不要括号说明，就是一段能一口气念完的话。"
            )
        else:
            parts.append(
                f"【篇幅硬约束 · 最重要】视频真实时长 {target_s:.1f} 秒，这段文案会**直接**用作"
                f"{lang}配音，必须控制在 {char_limit} 个字符（含空格）以内，约 {target_s:.0f} 秒"
                f"正好念完。多写一句就念不完、声音会拖到画面外，宁可短一点也不要超。"
                f"直接用 {lang} 写，不要先写中文再翻译，不要写标题、不要分点、不要括号说明。"
            )
    else:
        parts.append(f"目标时长约 {body.duration} 秒（按该语种正常语速控制篇幅）。")
    parts.append(f"【重要】整份文案必须全部用「{lang}」撰写。")
    if not body.voiceover:
        parts.append("【无口播模式】输出一段画面旁白式的介绍文字（读起来像解说词，但同样不许有镜头标记）。")
    if body.extra:
        parts.append(f"补充要求：{body.extra}")
    parts.append(
        "硬性要求：\n"
        "1. 绝不是分镜脚本：不许有【镜头1】这类标记、不许写画面描述括号、不许标注时长，就是一段可以直接念的话。\n"
        f"2. 结构：以「{body.style or '自然口播'}」的风格规则为准；风格规则没有规定的部分，按 钩子抓人 → 中间卖点 → 结尾引导 来组织，风格与通用结构冲突时一律服从风格。\n"
        "3. 句子短、口语顺口、具体有画面感，只输出文案本身，不要标题不要引号。"
    )
    prompt = "\n".join(parts)
    # 【积分埋点】AI 文案生成计费（credits.PRICE.write_copy，免费期 0 分）
    import credits as CRED
    CRED.charge("guest", "write_copy", kw[:60])
    # 文案主链：路由层按「方舟 → DeepSeek → 通用备份」自动切换，欠费/报错都不中断
    _r = LLM.text(prompt)
    if _r.get("ok") and (_r.get("text") or "").strip():
        _txt = _r["text"][:8000]
        _txt, _trimmed = trim_copy_to_limit(_txt, char_limit)
        return {"ok": True, "text": _txt, "keywords": kw, "style": body.style,
                "engine": _r.get("provider"), "fallback_chain": _r.get("tried"),
                "video_s": round(target_s, 2) if video_s > 0 else 0,
                "char_limit": char_limit, "chars": len(_txt), "trimmed": _trimmed,
                "est_s": round(len(_txt) / max(0.1, _SPEECH_RATE_ZH.get(
                    (body.language or "zh").lower(), 3.0)), 1) if char_limit else 0}
    last_err = _r.get("error") or "所有文案链路均不可用"
    # 通道3：本地兜底模板，保证流程不断
    text = _fallback_copy(kw, body, lang)
    text, _trimmed2 = trim_copy_to_limit(text, char_limit)
    return {"ok": True, "text": text, "keywords": kw, "style": body.style,
            "fallback": True, "note": last_err,
            "video_s": round(target_s, 2) if video_s > 0 else 0,
            "char_limit": char_limit, "chars": len(text), "trimmed": _trimmed2,
            "est_s": round(len(text) / max(0.1, _SPEECH_RATE_ZH.get(
                (body.language or "zh").lower(), 3.0)), 1) if char_limit else 0}


def _fallback_copy(kw, body, lang):
    """AI 不可用时的自然口播文案兜底（本地拼装，保证流程不断）。
    按风格给不同模板，保证即使兜底也不千篇一律。"""
    scene = body.scene or "实际使用"
    st = (body.style or "").strip()
    if st == "科普型":
        return "\n".join([
            f"90% 的人买「{kw}」只看外观，其实真正决定好坏的是三个看不见的地方。",
            f"第一看用料：克重和密度够不够，直接决定用多久；第二看工艺：缝线和收边是否平整，这是机器做不出来假的地方；第三看细节：{scene}里最容易出问题的环节，它处理得怎么样，一眼就能看出厂家用没用心。",
            "参数不会说谎，看懂这三点，谁也糊弄不了你。想看实测参数和样品，直接联系我们。",
        ])
    if st == "工厂实拍型":
        return "\n".join([
            f"今天带你们直接进车间，看看「{kw}」这一批货是怎么做出来的。",
            f"原料进来先过第一道检查，不合格的直接退回；上机生产全程有人盯参数，缝制和收边都是标准工序，不省任何一步；出成品之后逐件质检，有瑕疵的当场挑出来，绝不混进打包区；最后打包防护做好，直接从厂里发货到你手上。",
            "这就是源头工厂：自产自销，没有中间商加价，批发价才有真正的优势。厂里直发，随时来看厂验货，拿货直接联系我们。",
        ])
    if st == "对比测评":
        return "\n".join([
            f"同样是「{kw}」，价格为什么能差好几倍？今天教你怎么一眼分辨。",
            "第一比克重：掂在手里分量实不实，虚标克重的上手就露馅；第二比做工：翻开内里看缝线密度和走线是否均匀，便宜货这里一定偷工；第三比体验：放到真实使用场景里试一试，回弹、贴合、耐用度的差距立刻就出来了。",
            "记住这三点，买回去绝对不吃亏。想拿两款对比着试的，直接联系我们寄样品。",
        ])
    if st == "问答型":
        return "\n".join([
            f"关于「{kw}」，被问得最多的就这几个问题，今天一次说清楚。",
            f"第一问：质量稳定吗？——稳定，每一批都按同样标准生产，{scene}的表现一致。第二问：能不能按需定制？——可以，规格和工艺都能按要求来。第三问：怎么拿货？——直接联系我们报数量，厂家直发。",
            "还有其他问题，评论区留言或者直接私信，看到马上回。",
        ])
    if st == "价值干货":
        return "\n".join([
            f"买「{kw}」之前，先记住这四点，能帮你省下不少冤枉钱。",
            "第一点：先问克重和规格，报不出具体数字的慎重；第二点：上手摸，手感均匀不刺手才是真材实料；第三点：看标签和参数是否齐全，敢标才敢信；第四点：先拿小批量样品试单，验证没问题再放量。",
            "这四点存下来，拿货前对着过一遍。我们工厂生产的就是按这个标准来的，欢迎按这套方法来验我们的货，样品直接联系我们拿。",
        ])
    # ---- 新增 8 种风格的兜底（AI 不可用时也不串味）----
    if st == "场景种草型":
        return "\n".join([
            f"窗帘拉开一半，晨光刚好落在床头，这种时候你会希望床边是「{kw}」这样的东西。",
            f"它不抢眼，但一靠上去就舒服：手按下去慢慢回弹，贴着皮肤不闷，颜色和床品是一路的，整个角落看着就安静下来了。{scene}里最容易被忽略的，其实就是这一块。",
            "想把这个画面搬回自己卧室，可以联系我们看看搭配和色卡。",
        ])
    if st == "福利引流型":
        return "\n".join([
            f"「{kw}」现在走活动价，现货整批出清，先报先留。",
            "为什么能做到这个价：工厂自己生产自己发，中间没有一层层加价；这批是整批走量的货，压的不是质量是价格；该有的工艺一道没省，只是把利润让出来了。",
            "数量就这些，卖完就恢复，想要的具体规格和报价，直接联系我们报数量，马上给你留货。",
        ])
    if st == "细节工艺型":
        return "\n".join([
            f"「{kw}」好不好，别看外观，跟着镜头看这几处。",
            "先看面料，手指压下去松手，回弹是均匀的，不是一块硬一块软；再看走线，一圈下来针距一样密，拐角没有跳线和线头；再拉一下五金，来回几次都顺，没有卡顿和异响；最后翻内里，包边是整圈封住的，不是随便锁一道。",
            "这些地方经得起放大看，才敢说东西扎实。想自己上手验的，联系我们拿样品。",
        ])
    if st == "情感治愈型":
        return "\n".join([
            "忙了一天，最想要的不多，就是躺下去那一下，身体能松下来。",
            f"「{kw}」想给你的就是这一下。头放上去被稳稳托住，不用一直换姿势找位置；翻个身没有声音，也不会把身边的人吵醒；贴着皮肤是温的、软的，不闷。{scene}里，它安安静静的，但每天都在照顾你。",
            "如果最近总觉得睡不够，也许不是你的问题，是该换一个更懂你的东西了。",
        ])
    if st == "外贸B端供货型":
        if lang and "中文" in str(lang):
            return "\n".join([
                f"我们是「{kw}」的源头工厂，支持 OEM 与 ODM，面向进口商、品牌方和批发商接单。",
                f"产品覆盖多个规格，可按要求定制面料、尺寸、克重、颜色、包装、logo 和洗标；批量前可先打样，返单交期稳定，出货前验货，认证与检测报告可提供。",
                "把规格书或目标价发给我们，我们回样品和报价；也欢迎视频看厂或到厂验货。",
            ])
        return "\n".join([
            f"We are a source factory for {kw}, supporting OEM and ODM orders for importers, brands and wholesalers.",
            "Product range covers multiple specifications; customization available on fabric, size, weight, color, packaging, logo and wash label. Sampling before bulk order, stable lead time for repeat orders, and inspection before shipment. Certificates and test reports can be provided on request.",
            "Send us your specification sheet or target price, and we will reply with samples and a quotation. Factory visit and video tour can be arranged.",
        ])
    if st == "爆款钩子型":
        return "\n".join([
            f"{kw}，先看这一处。",
            f"回弹实，压下去不塌。走线密，一圈不歪。五金顺，拉几次不卡。{scene}用得住，才是真的省。",
            "要的私信我。",
        ])
    if st == "口碑证言型":
        return "\n".join([
            f"做批发的客户拿「{kw}」回去，最常说的一句是：这个不用我怎么解释，客人自己上手就懂。",
            "有老客户是卖了第一批之后隔了没几天又来补，说终端回头问的人多；也有新客户第一单不敢多拿，试了一批之后把量加上去了；还有客户发来返图，说放在店里那排货里，被问得最多的是这一款。",
            "他们都在回头拿，你也可以先拿样试。规格和拿货方式，直接联系我们。",
        ])
    if st == "新品首发型":
        return "\n".join([
            f"新款「{kw}」到了，这批先给你们看。",
            "这次的变化在花色和质感上：颜色往低饱和走，奶油白、雾蓝这些，放在一起不冲突；面料表面带一点细哑光，不是那种亮得发假的光；规格上做了调整，日常用更顺手。和上一代比，看着更沉，摸着更软。",
            "新款现货已经备好，色卡可以发，先看的先挑，联系我们拿样。",
        ])
    # 未选风格：通用模板
    return "\n".join([
        f"如果你正在找「{kw}」，这条视频你一定要看完。",
        f"先说最重要的：{kw}到底好在哪。第一，效果看得见，用真实画面说话，不用我们自己夸；第二，细节决定体验，从用料到做工都经得起对比；第三，放在{scene}里，一眼就能看出它的价值。",
        "与其听别人说一百句，不如自己看一遍实物。想要了解具体规格、拿货方式和最新报价，直接联系我们，看到消息马上回复你。",
    ])


class AIMontagePlanBody(BaseModel):
    goal: str = ""            # 用户一句需求，如"做成卡点视频配上音乐"
    materials: list = []      # [{name, path}] 已上传素材
    language: str = "zh"


@app.post("/ctl/ai-montage-plan")
def ai_montage_plan(body: AIMontagePlanBody):
    """智能混剪决策（DeepSeek，消耗 token）。防重复扣费：相同素材组合 15 分钟内复用方案。"""
    k = IDEM.key("montage-plan", {"goal": body.goal,
                                  "materials": sorted(str(m.get("path", "")) for m in (body.materials or []))})
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}
    if busy:
        return {"ok": False, "busy": True, "error": "同样的素材分析正在进行中，请勿重复点击"}
    IDEM.start(k)
    try:
        result = _ai_montage_plan_impl(body)
    finally:
        IDEM.finish(k, result if result.get("ok") else None)
    return result


def _ai_montage_plan_impl(body: AIMontagePlanBody):
    """智能混剪决策：让大模型（DeepSeek）分析素材与目标，自动选混剪方式与最优参数。
    只输出结构化方案 JSON，不执行；执行仍走 /ctl/cap/run（真实 ffmpeg），不造假。
    可执行的三种方式：pip(画中画) / stitch(无缝衔接) / bgm_montage(卡点)。
    """
    mats = body.materials or []
    vids = [m for m in mats if str(m.get("name", "")).lower().endswith(
        (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"))]
    auds = [m for m in mats if str(m.get("name", "")).lower().endswith(
        (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"))]
    if len(vids) < 2:
        return {"ok": False, "error": "智能混剪至少需要 2 段视频素材，请先上传"}

    # 给大模型的候选参数契约（与 direct_api 真实函数签名一致）
    vpaths = [m["path"] for m in vids]
    apaths = [m["path"] for m in auds]
    vnames = [m["name"] for m in vids]
    spec = (
        "你是短视频混剪导演。根据素材和用户目标，选择最合适的混剪方式并给出最优参数。\n"
        f"视频素材({len(vids)}段)：{vnames}\n"
        f"音频素材({len(auds)}段)：{[m['name'] for m in auds]}\n"
        f"用户目标：{body.goal or '未指定，按素材数量自动判断'}\n\n"
        "只能从三种方式里选一种（严格按此 JSON 输出，不要解释、不要 markdown 代码块）：\n"
        "1) 画中画 pip —— 适合主画面+叠加小画面(口播+演示/反应)。参数：\n"
        "   {\"mode\":\"pip\",\"reason\":\"中文理由\",\"params\":{\"main_video\":\"<路径>\",\"overlay_video\":\"<路径>\",\"position\":\"topright|topleft|bottomright|bottomleft|center\",\"scale\":0.3,\"margin\":20,\"audio_from\":\"main|overlay\"}}\n"
        "2) 无缝衔接 stitch —— 适合多段顺序拼接成一条完整视频。参数：\n"
        "   {\"mode\":\"stitch\",\"reason\":\"中文理由\",\"params\":{\"video_paths\":[\"<路径>\",...],\"transition\":\"none|fade\",\"transition_duration\":0.5,\"target_resolution\":\"1080x1920|1920x1080|1080x1080|空字符串\"}}\n"
        "3) 卡点混剪 bgm_montage —— 适合多段切片配 BGM 卡点(需有音频)。参数：\n"
        "   {\"mode\":\"bgm_montage\",\"reason\":\"中文理由\",\"params\":{\"video_paths\":[\"<路径>\",...],\"audio_path\":\"<音频路径>\",\"beat_interval\":2.0,\"target_resolution\":\"1080x1920|1920x1080\"}}\n\n"
        "规则：用户提到画中画/叠加/小窗口→pip；提到拼接/合并/连起来/无缝→stitch；"
        "提到卡点/节奏/配乐/BGM/音乐→bgm_montage(必须有音频，否则改用 stitch)。"
        "未明确时：有音频且≥3段视频→bgm_montage；仅多段视频→stitch；仅2段视频→stitch。\n"
        "路径必须从上面给的素材路径里原样选，不要编造。只输出一个 JSON 对象。"
    )

    def _rule_plan():
        """规则兜底：DeepSeek 不可用时，按目标关键词+素材给合理方案。"""
        goal = (body.goal or "")
        if auds and any(k in goal for k in ("卡点", "节奏", "配乐", "音乐", "BGM", "bgm")):
            mode = "bgm_montage"
            params = {"video_paths": vpaths, "audio_path": apaths[0], "beat_interval": 2.0,
                      "target_resolution": "1080x1920"}
            reason = "检测到配乐/卡点需求且已上传音频，采用多段切片+BGM 卡点混剪"
        elif any(k in goal for k in ("画中画", "叠加", "小窗", "反应")):
            mode = "pip"
            params = {"main_video": vpaths[0], "overlay_video": vpaths[1], "position": "topright",
                      "scale": 0.3, "margin": 20, "audio_from": "main"}
            reason = "检测到画中画/叠加需求，采用主画面+叠加小画面"
        else:
            mode = "stitch"
            params = {"video_paths": vpaths, "transition": "fade" if len(vids) <= 4 else "none",
                      "transition_duration": 0.5, "target_resolution": "1080x1920"}
            reason = "多段视频按顺序无缝拼接成一条" + ("（加了淡入淡出转场）" if len(vids) <= 4 else "")

        cap_map = {"pip": "ffmpeg_pip", "stitch": "ffmpeg_stitch", "bgm_montage": "ffmpeg_bgm_montage"}
        return {"ok": True, "mode": mode, "capability": cap_map[mode], "params": params,
                "reason": reason, "source": "rule",
                "note": "DeepSeek 未接通，已按素材与目标用规则选出合理方案"}

    try:
        _tr = LLM.text(spec)
        text = (_tr.get("text") or "").strip() if _tr.get("ok") else ""
        if not text:
            raise RuntimeError(_tr.get("error") or "文案链路无输出")
        if text.startswith("```"):
            text = "\n".join(line for line in text.splitlines() if not line.strip().startswith("```")).strip()
        plan = json.loads(text)
        mode = plan.get("mode")
        cap_map = {"pip": "ffmpeg_pip", "stitch": "ffmpeg_stitch", "bgm_montage": "ffmpeg_bgm_montage"}
        if mode not in cap_map or not isinstance(plan.get("params"), dict):
            return _ai_rule_fallback(_rule_plan, text)
        # 校验路径都来自用户素材，防止模型编造
        valid = set(vpaths + apaths)
        p = plan["params"]
        if "video_paths" in p and isinstance(p["video_paths"], list):
            p["video_paths"] = [x for x in p["video_paths"] if x in valid] or vpaths
        for key in ("main_video", "overlay_video", "audio_path"):
            if key in p and p[key] not in valid:
                p[key] = vpaths[0] if key != "audio_path" or not apaths else apaths[0]
        return {"ok": True, "mode": mode, "capability": cap_map[mode], "params": p,
                "reason": plan.get("reason", "大模型综合判断的最佳方式"), "source": "deepseek"}
    except Exception as e:
        return _ai_rule_fallback(_rule_plan, str(e)[:120])


def _ai_rule_fallback(rule_fn, detail):
    resp = rule_fn()
    resp["note"] = resp.get("note", "") + f"（{detail}）"
    return resp


# ==================== AI 智能混剪 v2（视频+图片混合 · 自动策划 · 文案联动）====================

IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
VID_EXT = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
_MONTAGE_PLANS = {}   # plan_id -> {plan, meta}（内存缓存，供"修改方案/执行"复用）


def _load_script_text(script_id: str = "", script_text: str = ""):
    """第一步文案自动传递：优先直接文本，其次按 id 从已保存文案读取（用户无需复制粘贴）。"""
    t = (script_text or "").strip()
    if t:
        return t
    if script_id:
        try:
            scripts = WB._read_scripts()
            s = next((x for x in scripts if str(x.get("id")) == str(script_id)), None)
            if s:
                return (s.get("text") or "").strip()
        except Exception:
            pass
    return ""


def _probe_materials(materials):
    """自动识别素材：逐个探测真实元数据（时长/分辨率/是否有声），按类型分类。不造假：识别不了的如实标注。"""
    vids, imgs, warns = [], [], []
    for m in materials or []:
        p = Path(str(m.get("path", "")))
        if not p.exists():
            warns.append(f"素材不存在已跳过: {m.get('name', p.name)}")
            continue
        ext = p.suffix.lower()
        meta = DAPI._ffprobe_meta(p)
        if ext in IMG_EXT:
            imgs.append({"name": m.get("name") or p.name, "path": str(p), "type": "image",
                         "width": meta.get("width") or 0, "height": meta.get("height") or 0})
        elif ext in VID_EXT:
            if not meta or meta.get("duration", 0) <= 0:
                warns.append(f"视频无法读取（可能损坏）已跳过: {m.get('name', p.name)}")
                continue
            vids.append({"name": m.get("name") or p.name, "path": str(p), "type": "video",
                         "duration": meta.get("duration"), "width": meta.get("width") or 0,
                         "height": meta.get("height") or 0,
                         "has_audio": bool(meta.get("has_audio"))})
        else:
            warns.append(f"不支持的素材类型已跳过: {m.get('name', p.name)}")
    return vids, imgs, warns


def _strip_json_text(text):
    """去掉模型输出里的 markdown 围栏，截取最外层 JSON。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = "\n".join(ln for ln in t.splitlines() if not ln.strip().startswith("```")).strip()
    i, j = t.find("{"), t.rfind("}")
    if 0 <= i < j:
        t = t[i:j + 1]
    return t


def _sanitize_plan_shots(plan, vids, imgs, duration):
    """方案硬校验：路径必须来自真实素材（防编造）、时长不超素材真实长度、镜头数≤素材数。
    路径比对做归一化（模型可能把反斜杠改成正斜杠），命中后一律回写素材原始路径。"""
    import os as _os
    by_path = {_os.path.normcase(str(Path(m["path"]).resolve())): m for m in vids + imgs}

    def _match(p):
        try:
            return by_path.get(_os.path.normcase(str(Path(str(p)).resolve())))
        except Exception:
            return None

    shots = plan.get("shots") if isinstance(plan, dict) else None
    warns = list(plan.get("warnings") or []) if isinstance(plan, dict) else []
    if not isinstance(shots, list) or not shots:
        return None, warns + ["模型未给出可用镜头"]
    seen, clean = set(), []
    for s in shots:
        if not isinstance(s, dict):
            continue
        m = _match(s.get("path", ""))
        if not m or m["path"] in seen:
            continue
        seen.add(m["path"])
        dur = float(s.get("duration") or (2.5 if m["type"] == "image" else 3.0))
        start = float(s.get("start") or 0)
        if m["type"] == "video":
            real = float(m.get("duration") or 0)
            start = max(0.0, min(start, max(0.0, real - 0.5)))
            dur = max(0.6, min(dur, max(0.6, real - start)))
        else:
            start = 0.0
            dur = max(1.2, min(dur, 6.0))
        effect = str(s.get("effect") or "none")
        if m["type"] == "image" and effect not in ("zoom_in", "zoom_out", "none"):
            effect = "zoom_in"
        if m["type"] == "video":
            effect = "none"
        clean.append({"type": m["type"], "path": m["path"], "start": round(start, 2),
                      "duration": round(dur, 2), "effect": effect,
                      "subtitle": str(s.get("subtitle") or "")[:120]})
    if len(clean) > len(vids) + len(imgs):
        clean = clean[:len(vids) + len(imgs)]
        warns.append("镜头数超过素材数，已裁掉多余镜头")
    # 时长收敛到目标时长
    total = sum(s["duration"] for s in clean)
    if duration and total > duration + 0.2:
        k = float(duration) / total
        for s in clean:
            s["duration"] = round(max(0.8, s["duration"] * k), 2)
    return clean, warns


def _montage_rule_plan(vids, imgs, duration, language, voiceover, reason_note=""):
    """规则兜底：AI 不可用时按素材均衡分配镜头（真实可执行，不编造内容）。"""
    n = len(vids) + len(imgs)
    if not n:
        return None
    per = max(0.8, float(duration) / n)
    shots = []
    mats = sorted(vids + imgs, key=lambda m: m["type"])  # 图片先出（动效开场），视频在后
    for i, m in enumerate(mats):
        if m["type"] == "video":
            real = float(m.get("duration") or 0)
            d = max(0.6, min(per, real if real > 0 else per))
            shots.append({"type": "video", "path": m["path"], "start": 0.0,
                          "duration": round(d, 2), "effect": "none", "subtitle": ""})
        else:
            shots.append({"type": "image", "path": m["path"], "start": 0.0,
                          "duration": round(max(1.2, per), 2),
                          "effect": "zoom_in" if i % 2 == 0 else "zoom_out", "subtitle": ""})
    k = float(duration) / max(sum(s["duration"] for s in shots), 0.1)
    if k < 1:
        for s in shots:
            s["duration"] = round(max(0.8, s["duration"] * k), 2)
    warns = []
    if not voiceover:
        warns.append("无口播模式：AI 未接通，未生成英文字幕内容，可在方案里手动补")
    return {"shots": shots, "warnings": warns, "reason": reason_note or "按素材均衡分配镜头（规则兜底）"}


def _ai_text(prompt):
    """统一文案入口：路由层自动切链（方舟 → DeepSeek → 通用备份），返回 (text, engine)。"""
    r = LLM.text(prompt)
    return (r.get("text") or "", r.get("provider") or "")


class MontagePlanBody(BaseModel):
    materials: list = []        # [{name, path}] 视频+图片混合
    mode: str = "auto"          # auto=全自动 | script=按第一步文案混剪
    script_id: str = ""         # 第一步文案 id（服务端自动读取，无需复制粘贴）
    script_text: str = ""       # 或直接传文案/分镜 JSON 文本
    goal: str = ""
    duration: int = 15          # 目标时长（秒）
    language: str = "en"        # 字幕语言（海外默认英文）
    voiceover: bool = False     # True=有口播（需口播音频）
    bgm_path: str = ""


@app.post("/ctl/montage/plan")
def montage_plan(body: MontagePlanBody):
    """AI 智能混剪策划：自动识别素材 → 自动筛选分类策划镜头顺序/动效/时长/英文字幕。
    mode=script 时自动读取第一步文案（script_id 或 script_text），真联动不复制粘贴。"""
    k = IDEM.key("montage-plan-v2", {
        "mats": sorted(str(m.get("path", "")) for m in (body.materials or [])),
        "mode": body.mode, "sid": body.script_id, "dur": body.duration,
        "lang": body.language, "vo": body.voiceover, "goal": body.goal[:80]})
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}
    if busy:
        return {"ok": False, "busy": True, "error": "同样的素材策划正在进行中，请勿重复点击"}
    IDEM.start(k)
    try:
        result = _montage_plan_impl(body)
    finally:
        IDEM.finish(k, result if result.get("ok") else None)
    return result


def _montage_plan_impl(body: MontagePlanBody):
    vids, imgs, warns = _probe_materials(body.materials)
    if not vids and not imgs:
        return {"ok": False, "error": "没有可用素材：请先上传视频或图片（图片会自动加推近/拉远动效）"}
    if len(vids) + len(imgs) < 2:
        warns.append("素材较少（建议 ≥3 段视频或图片），成片节奏可能单一")
    duration = max(5, min(int(body.duration or 15), 120))
    lang_name = {"en": "英语", "zh": "中文"}.get(body.language, body.language)

    script = ""
    if body.mode == "script":
        script = _load_script_text(body.script_id, body.script_text)
        if not script:
            return {"ok": False, "error": "未找到第一步文案：请先在「① 文案创作」生成并确认，或直接粘贴文案内容"}

    # ---- 给模型的素材清单（真实元数据，路径原样带回）----
    mats_desc = []
    for m in vids + imgs:
        if m["type"] == "video":
            mats_desc.append(f'- 视频 | {m["name"]} | path="{m["path"]}" | 时长{m["duration"]}s | '
                             f'{m["width"]}x{m["height"]} | {"有声" if m["has_audio"] else "无声"}')
        else:
            mats_desc.append(f'- 图片 | {m["name"]} | path="{m["path"]}" | {m["width"]}x{m["height"]}')

    spec = (
        "你是专业短视频编导+混剪导演，一次完成两件事，不执行只输出方案 JSON。\n"
        f"目标时长约 {duration} 秒；输出画幅 9:16 竖屏 1080x1920。\n"
        f"文案与字幕语言：{lang_name}（外贸/海外观众）。{'有口播配音：文案即口播词，字幕是口播的英译。' if body.voiceover else '无口播模式：不写口播词，文案就是画面叙事+每镜英文字幕。'}\n"
        + (f"用户目标：{body.goal}\n" if body.goal else "")
        + ("【第一步：自动创作文案】先根据素材清单（文件名/时长/内容特征）自动写一条短视频文案："
           "一句抓眼球的开场钩子 + 主体卖点文案 + 结尾行动引导，{dur} 秒能讲完，简短有力、具体有画面感。\n"
           f"【第二步：按文案策划镜头】镜头顺序必须与文案叙事一致。\n".replace("{dur}", str(duration))
           if not script else
           f"【文案已由用户提供（必须围绕它策划，镜头顺序与文案叙事一致，画面用对应素材呈现）】\n{script[:3000]}\n")
        + "素材清单（真实文件，路径必须原样使用，不许编造路径）：\n" + "\n".join(mats_desc)
        + "\n\n硬性规则：\n"
        "1) 每个素材最多用一个镜头；镜头总数不超过素材总数；素材不够表达文案时，把缺的写进 warnings，宁缺勿滥，不许用不相关素材充数。\n"
        "2) 不要按上传顺序机械拼接：按文案叙事重排（开场抓眼球→主体展示→结尾引导）。\n"
        "3) 视频：start+duration 不得超过该素材真实时长；片段取素材里最有信息量的部分。\n"
        "4) 图片：必须配 effect（zoom_in 推近 / zoom_out 拉远）；视频 effect 固定 none。\n"
        "5) 每镜给一句字幕（{lang}，≤60字符），字幕连起来就是这条片子的文案。\n"
        "6) durations 总和≈目标时长。\n"
        '严格只输出一个 JSON：{"copy":{"hook":"开场钩子","voiceover":"口播词或主体文案，无口播模式给空字符串"},'
        '"reason":"中文一句话策划理由","warnings":["不足之处"],"shots":[{"type":"video|image",'
        '"path":"素材原路径","start":0,"duration":2.5,"effect":"none|zoom_in|zoom_out","subtitle":"字幕"}]}'
    )
    text, engine = _ai_text(spec)
    plan, source = None, "rule"
    if text:
        try:
            plan = json.loads(_strip_json_text(text))
            source = engine
        except Exception:
            plan = None
    if plan and isinstance(plan, dict) and plan.get("shots"):
        shots, warns2 = _sanitize_plan_shots(plan, vids, imgs, duration)
        if shots:
            warns = warns + warns2
        else:
            plan, source = None, "rule"
    if not plan or source == "rule":
        rp = _montage_rule_plan(vids, imgs, duration, body.language, body.voiceover,
                                reason_note="AI 未接通，按素材均衡出方案（规则兜底）")
        if not rp:
            return {"ok": False, "error": "无法生成方案：素材无效"}
        plan, source = rp, "rule"
        warns = warns + list(plan.get("warnings") or [])
    plan_id = uuid.uuid4().hex[:10]
    copy_info = plan.get("copy") if isinstance(plan, dict) else None
    full = {"plan_id": plan_id, "mode": body.mode, "duration": duration,
            "resolution": "1080x1920", "language": body.language,
            "voiceover": bool(body.voiceover), "bgm_path": body.bgm_path or "",
            "shots": plan["shots"], "script_used": bool(script),
            "copy": {"hook": str((copy_info or {}).get("hook") or "")[:200],
                     "voiceover": str((copy_info or {}).get("voiceover") or "")[:600]}}
    _MONTAGE_PLANS[plan_id] = full
    total = round(sum(s["duration"] for s in plan["shots"]), 1)
    return {"ok": True, "plan_id": plan_id, "plan": full, "source": source,
            "reason": plan.get("reason", ""), "warnings": warns,
            "stats": {"materials": len(vids) + len(imgs), "videos": len(vids),
                      "images": len(imgs), "shots": len(plan["shots"]), "total_duration": total}}


class MontageReviseBody(BaseModel):
    plan: dict
    instruction: str = ""
    duration: int = 15


@app.post("/ctl/montage/revise")
def montage_revise(body: MontageReviseBody):
    """文字指令改方案：'把第一个镜头换成2秒'、'字幕改成xxx'、'顺序反过来'……AI 改 JSON，用户确认后再执行。"""
    if not body.instruction.strip():
        return {"ok": False, "error": "请输入修改指令"}
    cur = json.dumps(body.plan.get("shots", []), ensure_ascii=False)
    spec = (
        "你是短视频剪辑师。按用户指令修改镜头方案，只改要求的部分，其余保持原样。\n"
        f"当前方案（shots 数组）：{cur[:4000]}\n"
        f"用户指令：{body.instruction}\n"
        "规则：path 必须保持原值不许编造；视频 start+duration 不超过其真实时长（若你不知道就保持原 start）；"
        "图片 effect 只能 none/zoom_in/zoom_out；durations 总和≈"
        f"{max(5, min(int(body.duration or 15), 120))} 秒。\n"
        '只输出 JSON：{"reason":"改了什么","shots":[...修改后的完整数组...]}'
    )
    text, engine = _ai_text(spec)
    if not text:
        return {"ok": False, "error": "AI 未接通，无法按指令修改，请手动编辑方案参数"}
    try:
        new = json.loads(_strip_json_text(text))
    except Exception as e:
        return {"ok": False, "error": "AI 输出无法解析：" + str(e)[:120]}
    shots, warns = _sanitize_plan_shots(new, *_types_from_plan(body.plan), body.duration)
    if not shots:
        return {"ok": False, "error": "修改后方案无有效镜头"}
    out = {**body.plan, "shots": shots, "plan_id": body.plan.get("plan_id") or uuid.uuid4().hex[:10]}
    _MONTAGE_PLANS[out["plan_id"]] = out
    return {"ok": True, "plan": out, "reason": new.get("reason", ""), "warnings": warns, "source": engine}


def _types_from_plan(plan):
    """从方案自身推素材列表（revise 时不再重新探测，保持一致性）。"""
    vids, imgs = [], []
    for s in plan.get("shots", []):
        p = Path(str(s.get("path", "")))
        if not p.exists():
            continue
        m = {"name": p.name, "path": str(p)}
        if p.suffix.lower() in IMG_EXT:
            m["type"] = "image"
            imgs.append(m)
        else:
            meta = DAPI._ffprobe_meta(p)
            m.update({"type": "video", "duration": meta.get("duration") or 0})
            vids.append(m)
    return vids, imgs


class MontageRunBody(BaseModel):
    plan: dict                     # 完整方案（含 shots；可为前端编辑后的版本）
    bgm_path: str = ""
    voiceover_audio: str = ""
    voiceover_text: str = ""       # 有口播词没音频时：后端自动 TTS 生成配音
    voice_lang: str = "zh"         # 口播语言（决定官方音色，不再翻译——方案文案已是目标语言）
    subtitles: bool = True
    max_duration: int = 0          # 0=不强制


@app.post("/ctl/montage/run")
def montage_run(body: MontageRunBody, request: Request):
    """执行智能混剪（真实 FFmpeg）。素材路径只允许来自 uploads 目录，防止任意文件读。"""
    shots = (body.plan or {}).get("shots") or []
    if not shots:
        return {"ok": False, "error": "方案里没有镜头，请先策划"}
    ups = [d.resolve() for d in _UP_DIRS()]
    for s in shots:
        try:
            rp = Path(str(s.get("path", ""))).resolve()
        except Exception:
            return {"ok": False, "error": "镜头路径非法"}
        # 严谨校验：必须是本人上传目录内的文件（视频根或图片根，防 uploads_evil 之类前缀绕过）
        inside = False
        for _r in ups:
            try:
                rp.relative_to(_r)
                inside = True
                break
            except ValueError:
                continue
        if not inside:
            return {"ok": False, "error": f"素材路径必须来自上传目录: {rp.name}"}
        if not rp.is_file():
            return {"ok": False, "error": f"素材已被删除: {rp.name}"}
    resolution = (body.plan or {}).get("resolution") or "1080x1920"
    bgm = body.bgm_path or (body.plan or {}).get("bgm_path") or ""
    # ---- 口播配音：有口播词但没有现成音频 → 后端自动 TTS（豆包官方语种音色）----
    vo_text = (body.voiceover_text or "").strip()
    vo_audio = body.voiceover_audio or ""
    if vo_text and not _own_file(vo_audio):
        lang = (body.voice_lang or "zh").strip() or "zh"
        if lang != "zh" and not hasattr(CNS, "DOUBAO_LANG_VOICE"):
            return {"ok": False, "error": "多语种音色映射缺失，无法生成口播"}
        if lang != "zh":
            spec = CNS.DOUBAO_LANG_VOICE.get(lang)
            if not spec:
                return {"ok": False, "error": f"语种 {lang} 不在豆包官方音色支持范围"}
            voice, lang_param = spec["voice_type"], spec["language"]
        else:
            voice, lang_param = "zh_female_vv_uranus_bigtts", None
        r = LLM.tts(vo_text[:600], voice_type=voice, lang=lang, speed=1.0, lang_param=lang_param)
        if not r.get("ok"):
            return {"ok": False, "error": "口播配音生成失败：" + str(r.get("error") or "") +
                    "（请到后台配置豆包语音 Key 后重试；或改用上传配音音频）"}
        vo_audio = r["data"]["output"]
    params = {"shots": shots, "target_resolution": resolution,
              "subtitles": bool(body.subtitles),
              "subtitle_lang": (body.plan or {}).get("language") or "en",
              "bgm_path": bgm if _own_file(bgm) else None,
              "voiceover_audio": vo_audio if _own_file(vo_audio) else None,
              "max_duration": int(body.max_duration or 0) or None}
    k = IDEM.key("cap:ffmpeg_smart_montage", params)
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}
    if busy:
        return {"ok": False, "busy": True, "error": "相同的混剪任务正在执行中，请勿重复点击"}
    # 积分：真实执行混剪渲染，按 montage 扣分（查重通过后才扣，失败自动退回）
    okc, cinfo = UAPI.charge(request, "montage")
    if not okc:
        return _charge_deny(cinfo)
    IDEM.start(k)
    try:
        # 【算力路由】本机直剪已下线 → 统一云端执行
        result = DAPI.call("ffmpeg_smart_montage", params)
        return result
    except Exception as e:
        result = {"ok": False, "error": str(e)[:300]}
        return result
    finally:
        _charge_refund(cinfo, result, "智能混剪")
        IDEM.finish(k, result if (result or {}).get("ok") else None)


class StoryboardBody(BaseModel):
    text: str = ""          # 第一步文案
    language: str = "en"
    duration: int = 60
    voiceover: bool = True


@app.post("/ctl/script/storyboard")
def script_storyboard(body: StoryboardBody):
    """把文案自动转成分镜脚本 JSON（钩子+每镜画面/台词/时长/英文字幕），供第二步混剪直接消费。"""
    t = (body.text or "").strip()
    if not t:
        return {"ok": False, "error": "文案为空"}
    lang_name = {"en": "英语", "zh": "中文"}.get(body.language, body.language)
    spec = (
        "你是短视频分镜师。把下面的文案转成结构化分镜脚本，只输出 JSON。\n"
        f"总时长约 {max(10, min(int(body.duration or 60), 300))} 秒；{'有口播' if body.voiceover else '无口播（voice 一律空字符串）'}。\n"
        f"每镜 subtitle 用{lang_name}（海外观众字幕）。\n"
        "文案：\n" + t[:4000] +
        '\n只输出 JSON：{"hook":"开场钩子","mode":"voiceover|silent","shots":[{"idx":1,'
        '"visual":"画面内容","voice":"口播台词","dur":5,"subtitle_en":"English caption"}]}'
    )
    text, engine = _ai_text(spec)
    if not text:
        # 规则兜底：按【镜头】标记切块
        import re as _re
        blocks = _re.split(r"【([^】]+)】", t)
        shots, i = [], 0
        for j in range(1, len(blocks) - 1, 2):
            i += 1
            shots.append({"idx": i, "visual": blocks[j] + "：" + blocks[j + 1].strip()[:60],
                          "voice": blocks[j + 1].strip()[:200] if body.voiceover else "",
                          "dur": 5, "subtitle_en": ""})
        if not shots:
            return {"ok": False, "error": "AI 未接通且文案无镜头标记，无法自动分镜"}
        return {"ok": True, "storyboard": {"hook": "", "mode": "voiceover" if body.voiceover else "silent",
                                           "shots": shots}, "source": "rule",
                "note": "AI 未接通，按文案镜头标记规则分镜，字幕留空可手补"}
    try:
        sb = json.loads(_strip_json_text(text))
    except Exception as e:
        return {"ok": False, "error": "分镜解析失败：" + str(e)[:120]}
    if not isinstance(sb.get("shots"), list) or not sb["shots"]:
        return {"ok": False, "error": "分镜为空"}
    return {"ok": True, "storyboard": sb, "source": engine}


# ==================== 文案 → 自动分镜 → 逐镜合成（智能剪辑 v2） ====================
# 设计要点：
#   1) 分镜只花文案模型的少量 token，不扣积分，用户可以先看方案再决定生成；
#   2) 每个分镜优先匹配用户已上传的素材；匹配不到才调用文生视频/图生视频补镜头；
#   3) 生成与渲染放进任务队列，前端轮询进度，避免 HTTP 长连接被网关掐断；
#   4) 扣分在提交时一次算清（混剪 + 配音 + 逐镜生成），任务失败原路退回。

class StoryboardAutoBody(BaseModel):
    text: str = ""                 # 文案（不传=自动读第一步已确认文案）
    script_id: str = ""
    language: str = "en"           # 字幕语言
    duration: int = 30             # 目标总时长
    voiceover: bool = True         # 是否口播
    materials: list = []           # [{name,path}] 可选，用于逐镜匹配
    goal: str = ""                 # 补充要求
    generate_missing: bool = True  # 没有合适素材时是否生成新画面
    bgm_path: str = ""


class StoryboardAutoRunBody(BaseModel):
    plan: dict
    voice_type: str = ""           # 指定音色；空=按语言自动选
    voice_lang: str = "zh"         # 口播语言
    bgm_path: str = ""


def _sb_norm_shots(shots, mats, duration, generate_missing):
    """把模型给的分镜变成一定能执行的镜头：时长收敛、素材校验、来源标注。

    来源三态：
      match      用用户上传的素材（视频裁片段 / 图片推拉）
      t2v        没有合适素材 → 文生视频补一个镜头
      placeholder 生成不可用 → 本地做一张带信息的动态底片，保证成片不断档
    """
    by_name = {}
    for m in mats:
        by_name[Path(str(m.get("name") or "")).name] = m
        by_name[Path(str(m.get("path") or "")).name] = m
    out = []
    for s in shots or []:
        if not isinstance(s, dict):
            continue
        try:
            d = float(s.get("duration") or 3)
        except Exception:
            d = 3.0
        d = round(max(2.0, min(8.0, d)), 2)
        material = str(s.get("material") or s.get("path") or "").strip()
        m = by_name.get(Path(material).name) if material else None
        rec = {
            "idx": len(out) + 1,
            "visual": str(s.get("visual") or "")[:240],
            "prompt": str(s.get("prompt") or s.get("visual") or "")[:500],
            "voice": str(s.get("voice") or "")[:300],
            "subtitle": str(s.get("subtitle") or "")[:160],
            "duration": d,
            "material": "",
            "path": "",
            "type": "video",
            "effect": "none",
            "start": 0.0,
        }
        if m and m.get("path"):
            p = Path(str(m["path"]))
            if p.is_file():
                rec["path"] = str(p)
                rec["material"] = p.name
                rec["type"] = "image" if p.suffix.lower() in IMG_EXT else "video"
                rec["effect"] = "zoom_in" if rec["type"] == "image" else "none"
                rec["source"] = "match"
        if not rec["path"]:
            rec["source"] = "t2v" if generate_missing else "placeholder"
        out.append(rec)

    # 总时长收敛到目标（差 12% 以内不动，避免把节奏切碎）
    if out:
        total = sum(x["duration"] for x in out)
        target = max(5, min(int(duration or 30), 300))
        if total > 0 and abs(total - target) / target > 0.12:
            k = target / total
            for x in out:
                x["duration"] = round(max(2.0, min(8.0, x["duration"] * k)), 2)
    return out


def _sb_rule_storyboard(text, duration, language, voiceover):
    """模型没接通时的规则分镜：按句子切，保证一定能出片。"""
    sents = [x for x in ME.split_sentences(text) if x.strip()]
    if not sents:
        sents = [text[:80]] if text else []
    if not sents:
        return []
    target = max(5, min(int(duration or 30), 300))
    per = max(2.5, min(6.0, target / max(1, len(sents))))
    shots = []
    for i, s in enumerate(sents[:12]):
        shots.append({"visual": s[:80], "prompt": s[:300], "voice": s if voiceover else "",
                      "subtitle": s[:120] if language == "zh" else "",
                      "duration": round(per, 2)})
    return shots


def _sb_desc(m):
    """给每个素材写一句画面描述，分镜才能按“内容”而不是文件名匹配。带缓存，同一素材不重复调模型。"""
    p = Path(str(m.get("path") or ""))
    if not p.is_file():
        return ""
    try:
        if p.suffix.lower() in IMG_EXT:
            k = _vision_cache_key(p, 1)
            cached = (_vision_cache_load() or {}).get(k)
            if cached:
                return cached
            r = LLM.text(
                "你是短视频素材分析员。用一句中文说清：画面主体是什么、在什么场景、展示了什么卖点或动作。"
                "不要形容词堆砌，不要猜测看不到的东西。", images=[str(p)])
            if r.get("ok"):
                t = (r.get("text") or "").strip()[:160]
                if t:
                    _vision_cache_save(k, t)
                return t
            return ""
        return _deep_vision(str(p), 2) or ""
    except Exception:
        return ""


_SB_HEAVY_WORDS = ("人物", "人脸", "出镜", "口播", "手持", "特写", "模特", "演示", "走动",
                  "person", "face", "model", "hand", "close-up", "closeup", "holding", "walking")


def _sb_tier(shot, idx, total):
    """镜头重要度：首尾（钩子/行动引导）和人物出镜用高清档，其余用省钱档。"""
    t = str(shot.get("tier") or "").lower()
    if t in ("premium", "standard"):
        return t
    dur = float(shot.get("duration") or 3)
    txt = (str(shot.get("visual") or "") + " " + str(shot.get("prompt") or "")).lower()
    if idx == 0 or idx == total - 1:
        return "premium"
    if dur >= 3 and any(k in txt for k in _SB_HEAVY_WORDS):
        return "premium"
    return "standard"


def _sb_apply_tiers(shots):
    """打档位并限流：高清镜头最多占 1/3，避免整条片成本翻倍。"""
    n = len(shots)
    for i, s in enumerate(shots):
        s["tier"] = _sb_tier(s, i, n)
    # 默认只给最关键的 1 个镜头（通常就是开场钩子）上高清档，其余用户可手动点开
    capmax = max(1, int(round(n / 4.0)))
    prem = [s for s in shots if s.get("tier") == "premium"]
    if len(prem) > capmax:
        keep = {id(shots[0])}
        for s in prem:
            if len(keep) >= capmax:
                break
            keep.add(id(s))
        for s in shots:
            if s.get("tier") == "premium" and id(s) not in keep:
                s["tier"] = "standard"
    # 高清通路不可用时整体降档（避免收高清的钱、实际出省钱的片）
    try:
        if not (LLM._has_key("kling_t2v") and LLM.available("kling_t2v")):
            for s in shots:
                s["tier"] = "standard"
            return False
    except Exception:
        for s in shots:
            s["tier"] = "standard"
        return False
    return True


@app.post("/ctl/montage/storyboard")
def montage_storyboard(body: StoryboardAutoBody):
    """文案自动分镜（免费预览）：返回每个分镜的画面描述、口播、字幕、时长、来源。"""
    text = (body.text or "").strip()
    if not text:
        text = _load_script_text(body.script_id, "")
    if not text:
        return {"ok": False, "error": "文案为空：请先在「① 文案创作」生成并确认，或直接把文案粘贴进来"}

    vids, imgs, _warns = _probe_materials(body.materials or [])
    mats = list(vids) + list(imgs)
    mats_desc = []
    # 画面识别并发跑（最多 6 个素材），既让分镜按内容匹配，又不把接口拖到超时
    use = mats[:6]
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            _descs = list(ex.map(_sb_desc, use))
    except Exception:
        _descs = ["" for _ in use]
    for m, desc in zip(use, _descs):
        m["desc"] = desc
        if m.get("type") == "video":
            mats_desc.append(f'- 视频 | 文件名="{m["name"]}" | 时长{m.get("duration")}s | '
                             f'{m.get("width")}x{m.get("height")}' + (f' | 画面：{desc}' if desc else ''))
        else:
            mats_desc.append(f'- 图片 | 文件名="{m["name"]}" | {m.get("width")}x{m.get("height")}'
                             + (f' | 画面：{desc}' if desc else ''))
    target = max(5, min(int(body.duration or 30), 300))
    lang_name = {"en": "英语", "zh": "中文"}.get(body.language, body.language)

    spec = (
        "你是短视频导演 + 分镜师。把下面的文案拆成可直接拍摄/生成的分镜，只输出 JSON。\n"
        f"成片 {target} 秒，9:16 竖屏；{'有口播，voice 写这句要念的话' if body.voiceover else '无口播，voice 一律空字符串'}；"
        f"subtitle 用{lang_name}（≤60 字符，连起来是完整字幕）。\n"
        + (f"用户补充要求：{body.goal}\n" if body.goal else "")
        + "文案：\n" + text[:4000] + "\n"
        + ("可用素材（优先用真实素材，material 填文件名；没有合适的就留空字符串）：\n"
           + ("\n".join(mats_desc) if mats_desc else "（本次没有上传素材，全部留空）") + "\n")
        + "硬性规则：\n"
        "1) 每个分镜 2-8 秒，总时长≈目标时长；按文案句子/语义切，不要一句拆成四个镜头。\n"
        "2) prompt 必须是给「文生视频」用的英文画面提示词：主体 + 动作 + 场景 + 镜头运动 + 光线质感，"
        "写实商业广告风，不要文字、不要字幕、不要 logo、不要水印。\n"
        "3) visual 用中文写这一镜要什么画面，给用户看懂。\n"
        "4) material 只能填上面素材清单里的文件名，或空字符串；同一个素材最多用 2 次。\n"
        "5) 镜头顺序就是叙事顺序：开场钩子 → 卖点/细节 → 使用场景 → 结尾行动引导。\n"
        '只输出 JSON：{"hook":"开场钩子","copy":"整条片子的口播/文案","shots":[{"visual":"中文画面",'
        '"prompt":"English cinematic prompt","voice":"口播这句","subtitle":"caption","duration":4,'
        '"material":""}]}'
    )
    txt, engine = _ai_text(spec)
    plan, source = None, "rule"
    if txt:
        try:
            plan = json.loads(_strip_json_text(txt))
            source = engine
        except Exception:
            plan = None
    if not (plan and isinstance(plan, dict) and plan.get("shots")):
        shots = _sb_rule_storyboard(text, target, body.language, body.voiceover)
        plan = {"hook": "", "copy": text, "shots": shots}
        source = "rule"
    shots = _sb_norm_shots(plan.get("shots"), mats, target, bool(body.generate_missing))
    if not shots:
        return {"ok": False, "error": "分镜为空：请检查文案内容"}
    hd_ready = _sb_apply_tiers(shots)

    copy_text = str(plan.get("copy") or text or "")[:2000]
    if not copy_text:
        copy_text = "".join(s.get("voice") or "" for s in shots)[:2000]
    plan_id = uuid.uuid4().hex[:10]
    _needs_gen = [s for s in shots if s.get("source") in ("t2v", "i2v", "match")
                  and not (s.get("path") and Path(str(s.get("path"))).is_file())]
    gen_n = len(_needs_gen)
    prem_n = sum(1 for s in _needs_gen if s.get("tier") == "premium")
    std_n = max(0, gen_n - prem_n)
    tts_cost = UST.cost_of("doubao_tts") if body.voiceover else 0
    gen_cost = prem_n * UST.cost_of("shot_premium") + std_n * UST.cost_of("ark_seedance_t2v")
    est = {
        "montage": UST.cost_of("montage"),
        "tts": tts_cost,
        "generate": gen_cost,
        "generate_count": gen_n,
        "premium_count": prem_n,
        "standard_count": std_n,
        "match_count": sum(1 for s in shots if s.get("source") == "match"),
        "total": UST.cost_of("montage") + tts_cost + gen_cost,
        "unit_premium": UST.cost_of("shot_premium"),
        "unit_standard": UST.cost_of("ark_seedance_t2v"),
        "hd_ready": bool(hd_ready),
    }
    full = {"plan_id": plan_id, "duration": target, "language": body.language,
            "voiceover": bool(body.voiceover), "copy": copy_text,
            "hook": str(plan.get("hook") or "")[:120], "shots": shots,
            "generate_missing": bool(body.generate_missing),
            "resolution": "1080x1920", "bgm_path": body.bgm_path}
    _MONTAGE_PLANS[plan_id] = full
    return {"ok": True, "plan_id": plan_id, "plan": full, "source": source,
            "estimate": est,
            "stats": {"shots": len(shots), "total_duration": round(sum(s["duration"] for s in shots), 2),
                      "materials": len(mats), "generated": gen_n}}


def _sb_placeholder(text, out_path, duration, idx, size=(1080, 1920)):
    """生成不可用时的兜底底片：深色科技底 + 镜号 + 画面文字，保证成片不断档。"""
    W, H = size
    dur = max(2.0, min(6.0, float(duration or 3)))
    font = DAPI._find_font()
    draws = []
    if font:
        fe = font.replace("\\", "/").replace(":", "\\:")
        num = f"{idx:02d}"
        draws.append(f"drawtext=fontfile='{fe}':text='{num}':fontsize=200:fontcolor=white@0.10"
                     f":x=64:y=96")
        body_txt = DAPI._dt_escape((text or " ") * 1)[:120]
        draws.append(f"drawtext=fontfile='{fe}':text='{body_txt}':fontsize=54:fontcolor=white"
                     f":box=1:boxcolor=0x0b1220@0.55:boxborderw=26"
                     f":x=(w-text_w)/2:y=(h-text_h)/2:line_spacing=16")
    vf = "drawbox=x=0:y=0:w=iw:h=ih:color=0x1b2b4d@0.18:t=fill"
    if draws:
        vf += "," + ",".join(draws)
    cmd = [ME.ffmpeg_bin(), "-y", "-f", "lavfi",
           "-i", f"color=c=0x0d1626:s={W}x{H}:d={dur}:r=30",
           "-vf", vf, "-t", f"{dur}", "-c:v", "libx264", "-preset", "fast",
           "-crf", "22", "-pix_fmt", "yuv420p", "-an", str(out_path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if Path(out_path).exists() and Path(out_path).stat().st_size > 0:
            return str(out_path)
        print("[sb] placeholder fail:", (r.stderr or "")[-300:])
    except Exception as e:
        print("[sb] placeholder error:", e)
    return ""


def _sb_tts(text, lang, voice_type=""):
    """口播合成：指定音色优先，否则按语言取官方音色；失败返回空串（不阻断画面）。"""
    lang = (lang or "zh").strip() or "zh"
    voice, lang_param = voice_type.strip(), None
    if not voice:
        if lang != "zh" and hasattr(CNS, "DOUBAO_LANG_VOICE"):
            spec = CNS.DOUBAO_LANG_VOICE.get(lang)
            if spec:
                voice, lang_param = spec["voice_type"], spec["language"]
        if not voice:
            voice = "zh_female_vv_uranus_bigtts"
    r = LLM.tts(text[:1200], voice_type=voice, lang=lang, speed=1.0, lang_param=lang_param)
    if not r.get("ok"):
        return "", str(r.get("error") or "")[:200]
    return (r.get("data") or {}).get("output") or "", ""


def _sb_run_impl(plan, voice_type, voice_lang, bgm_path, progress, log):
    shots = plan.get("shots") or []
    if not shots:
        return {"ok": False, "error": "方案里没有分镜"}
    stamp = time.strftime("%Y%m%d_%H%M%S")
    work = DAPI._outdir() / f"_sb_{plan.get('plan_id') or stamp}"
    work.mkdir(parents=True, exist_ok=True)
    total_n = len(shots)
    final_shots, warnings = [], []
    gen_failed = 0
    gen_failed_premium = 0
    gen_failed_std = 0
    premium_downgraded = 0

    for i, s in enumerate(shots):
        progress("逐镜合成", 5 + int(55 * i / max(1, total_n)),
                 f"第 {i+1}/{total_n} 镜 · {s.get('source') or ''}")
        dur = max(2.0, min(8.0, float(s.get("duration") or 3)))
        path, source = str(s.get("path") or ""), str(s.get("source") or "")
        # ---- 1) 已匹配素材：校验真实存在 ----
        if path and Path(path).is_file():
            p = Path(path)
            final_shots.append({"type": "image" if p.suffix.lower() in IMG_EXT else "video",
                                "path": str(p), "start": 0.0, "duration": dur,
                                "effect": "zoom_in" if p.suffix.lower() in IMG_EXT else "none",
                                "subtitle": str(s.get("subtitle") or ""), "idx": i + 1,
                                "source": "match", "visual": s.get("visual") or ""})
            continue
        # ---- 2) 没有素材：文生视频补镜头（方舟 Seedance，优先于可灵，避免 401 拖死整条链）----
        gen_path = ""
        tier = str(s.get("tier") or "standard")
        if s.get("source") in ("t2v", "i2v", "match") and plan.get("generate_missing", True):
            out = work / f"shot_{i+1:02d}.mp4"
            r = LLM.video_shot(s.get("prompt") or s.get("visual") or "", tier=tier,
                               duration=5, ratio="9:16", output_path=str(out))
            if r.get("ok") and r.get("artifacts"):
                gen_path = r["artifacts"][0]
                # 收了高清的钱却降级出片 → 记账，事后退差价
                if tier == "premium" and r.get("provider") != "kling_t2v":
                    premium_downgraded += 1
                    log(f"镜头{i+1} 高清通路不可用，已自动降级出片")
                else:
                    log(f"镜头{i+1} 已生成")
            else:
                gen_failed += 1
                if tier == "premium":
                    gen_failed_premium += 1
                else:
                    gen_failed_std += 1
                warnings.append(f"镜头{i+1} 生成失败：{str(r.get('error'))[:100]}")
                log(f"镜头{i+1} 生成失败，转兜底底片")
        # ---- 3) 兜底底片：保证不断档 ----
        if not gen_path:
            out = work / f"shot_{i+1:02d}_card.mp4"
            gen_path = _sb_placeholder(s.get("subtitle") or s.get("visual") or "",
                                       out, min(dur, 6), i + 1)
            source = "placeholder"
            if not gen_path:
                return {"ok": False, "error": f"镜头{i+1} 无法生成，且兜底底片渲染失败"}
        final_shots.append({"type": "video", "path": gen_path, "start": 0.0,
                            "duration": dur, "effect": "none",
                            "subtitle": str(s.get("subtitle") or ""), "idx": i + 1,
                            "source": source or "placeholder",
                            "visual": s.get("visual") or ""})

    total_sec = round(sum(x["duration"] for x in final_shots), 2)
    # ---- 口播：整条文案一次合成，长度由混剪函数自动对齐成片总时长 ----
    vo_path = ""
    tts_failed = False
    if plan.get("voiceover"):
        progress("生成口播", 62, "整条文案配音")
        vo_text = str(plan.get("copy") or "").strip() or "".join(
            str(x.get("voice") or "") for x in shots)
        if vo_text:
            vo_path, err = _sb_tts(vo_text, voice_lang or plan.get("language") or "zh", voice_type)
            if err:
                tts_failed = True
                warnings.append("口播生成失败：" + err)
                log("口播生成失败：" + err)
        else:
            tts_failed = True
    # ---- 成片渲染 ----
    progress("合成成片", 70, f"{len(final_shots)} 个镜头")
    bgm = bgm_path if (bgm_path and _own_file(bgm_path)) else ""
    params = {"shots": [{k: v for k, v in x.items() if k in
                         ("type", "path", "start", "duration", "effect", "subtitle")}
                        for x in final_shots],
              "target_resolution": "1080x1920", "fps": 30,
              "subtitles": any(x.get("subtitle") for x in final_shots),
              "subtitle_lang": plan.get("language") or "en",
              "bgm_path": bgm or None,
              "voiceover_audio": vo_path or None,
              "max_duration": int(round(total_sec))}
    r = DAPI.call("ffmpeg_smart_montage", params)
    if not r.get("ok"):
        return {"ok": False, "error": "成片渲染失败：" + str(r.get("error"))[:300],
                "warnings": warnings}
    try:
        shutil.rmtree(work, ignore_errors=True)
    except Exception:
        pass
    out = (r.get("artifacts") or [""])[0]
    return {"ok": True, "output": out, "artifacts": r.get("artifacts") or [],
            "plan": {**plan, "shots": final_shots}, "warnings": warnings,
            "gen_failed": gen_failed, "gen_failed_premium": gen_failed_premium,
            "gen_failed_std": gen_failed_std, "premium_downgraded": premium_downgraded,
            "tts_failed": tts_failed,
            "summary": {"shots": len(final_shots), "duration": total_sec,
                        "match": sum(1 for x in final_shots if x["source"] == "match"),
                        "generated": sum(1 for x in final_shots if x["source"] == "t2v"),
                        "placeholder": sum(1 for x in final_shots if x["source"] == "placeholder")}}


@app.post("/ctl/montage/storyboard-run")
def montage_storyboard_run(body: StoryboardAutoRunBody, request: Request):
    """按已确认的分镜方案逐镜合成 + 渲染成片（异步队列，前端轮询）。"""
    plan = body.plan or {}
    shots = plan.get("shots") or []
    if not shots:
        return {"ok": False, "error": "方案里没有分镜，请先自动分镜"}
    # 防重复扣分：同一方案（同 plan_id/同镜头/同时长）15 分钟内只提交一次
    _ik = IDEM.key("sb-run", {"pid": plan.get("plan_id"), "n": len(shots),
                              "d": round(sum(float(s.get("duration") or 0) for s in shots), 1),
                              "vo": bool(plan.get("voiceover"))})
    _cached, _busy = IDEM.check(_ik)
    if _cached is not None:
        return {**_cached, "dedup": True}
    if _busy:
        return {"ok": False, "busy": True, "error": "同样的分镜正在合成中，请勿重复提交"}
    # 提交前再确认高清通路可用：不满足就整体降档，绝不收高清钱出省钱片
    try:
        hd_ready = bool(LLM._has_key("kling_t2v") and LLM.available("kling_t2v"))
    except Exception:
        hd_ready = False
    if not hd_ready:
        for s in shots:
            if s.get("tier") == "premium":
                s["tier"] = "standard"
    gen_shots = [s for s in shots if s.get("source") == "t2v"
                 and not (s.get("path") and Path(str(s.get("path"))).is_file())]
    gen_n = len(gen_shots)
    prem_n = sum(1 for s in gen_shots if s.get("tier") == "premium")
    std_n = max(0, gen_n - prem_n)
    items = [("montage", 1)]
    if plan.get("voiceover"):
        items.append(("doubao_tts", 1))
    if prem_n:
        items.append(("shot_premium", prem_n))
    if std_n:
        items.append(("ark_seedance_t2v", std_n))
    charged = []
    IDEM.start(_ik)
    for name, qty in items:
        okc, cinfo = UAPI.charge(request, name, qty)
        if not okc:
            for c in charged:
                UST.add_credits(c["phone"], c["cost"], "自动分镜·扣分回滚")
            IDEM.finish(_ik, None)
            return _charge_deny(cinfo)
        if int(cinfo.get("cost") or 0) > 0 and cinfo.get("phone"):
            charged.append({"phone": cinfo["phone"], "cost": int(cinfo["cost"]), "name": name})
    try:
        def _refund(phone, amount, reason):
            try:
                if amount > 0 and phone:
                    UST.add_credits(phone, amount, reason)
            except Exception:
                pass

        def job(progress, log):
            r = _sb_run_impl(plan, body.voice_type, body.voice_lang, body.bgm_path, progress, log)
            phone = next((c["phone"] for c in charged if c.get("phone")), "")
            if not r.get("ok"):
                for c in charged:
                    _refund(c["phone"], c["cost"], "自动分镜成片失败退回")
                return r
            # 公平退分：配音失败退配音费，某镜生成失败（走了兜底底片）退那一镜的生成费
            if r.get("tts_failed"):
                for c in charged:
                    if c.get("name") == "doubao_tts":
                        _refund(phone, c["cost"], "口播生成失败退回")
            unit = {c["name"]: c["cost"] for c in charged}
            if r.get("gen_failed_premium"):
                _refund(phone, int(r["gen_failed_premium"]) * unit.get("shot_premium", 0),
                        f"{r['gen_failed_premium']} 个镜头生成失败退回")
            if r.get("gen_failed_std"):
                _refund(phone, int(r["gen_failed_std"]) * unit.get("ark_seedance_t2v", 0),
                        f"{r['gen_failed_std']} 个镜头生成失败退回")
            if r.get("premium_downgraded"):
                _diff = max(0, unit.get("shot_premium", 0) - unit.get("ark_seedance_t2v", 0))
                _refund(phone, int(r["premium_downgraded"]) * _diff,
                        f"{r['premium_downgraded']} 个镜头未用上高清档，差价退回")
            return r

        jid = ME.QUEUE.submit("storyboard", {"plan_id": plan.get("plan_id")}, job)
    except Exception as e:
        for c in charged:
            UST.add_credits(c["phone"], c["cost"], "自动分镜·提交失败退回")
        IDEM.finish(_ik, None)
        return {"ok": False, "error": f"任务提交失败：{e}"}
    out = {"ok": True, "job_id": jid, "queued": True, "charged": sum(c["cost"] for c in charged)}
    IDEM.finish(_ik, out)
    return out


@app.get("/ctl/montage/storyboard-job/{jid}")
def montage_storyboard_job(jid: str):
    j = ME.QUEUE.get(jid)
    if not j:
        return {"ok": False, "error": "任务不存在（服务可能重启过）"}
    if not _can_see(j):
        return {"ok": False, "error": "无权查看该任务"}
    return {"ok": True, **{k: v for k, v in j.items() if k not in ("payload", "phone")}}


# ==================== 一键流水线：视频识别→自然口播文案→翻译→配音→口型同步→字幕 ====================

def _ffprobe_dur(p):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(p)],
                           capture_output=True, text=True, timeout=30)
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def _video_frames(video_path, n=3):
    """用 ffmpeg 均匀抽 n 帧缩略图（视觉识别视频内容用），返回路径列表。"""
    d = _ffprobe_dur(video_path)
    if d <= 0:
        return []
    frames = []
    tmp = _UP() / "_frame_cache"
    tmp.mkdir(exist_ok=True)
    for i in range(n):
        ts = max(0.3, d * (i + 0.5) / n)
        out = tmp / f"_fr_{int(time.time()*1000)}_{i}.jpg"
        r = subprocess.run(["ffmpeg", "-y", "-ss", f"{ts:.2f}", "-i", str(video_path),
                            "-frames:v", "1", "-vf", "scale=768:-2", str(out)],
                           capture_output=True, timeout=60)
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
            frames.append(str(out))
    return frames


class PipelineBody(BaseModel):
    video_name: str                       # uploads 里的原视频文件名
    # 字段名不能叫 copy（会遮蔽 BaseModel.copy，pydantic 每次都刷 UserWarning），
    # 对前端仍用别名 copy，接口不变。
    copy_text: str = Field("", alias="copy")   # 用户文案（留空=AI 自动写）
    copy_language: str = ""               # 传入文案本身的语言（已是目标语则跳过翻译）
    keywords: str = ""                    # 产品关键词（自动文案/识别降级用）
    style: str = "科普型"            # 文案风格：科普型/工厂实拍型/对比测评/问答型/价值干货（COPY_STYLES 注册表）
    language: str = "zh"                  # 配音语言（21 语种）
    voice_mode: str = "ai"                # ai=模型配音员 / clone=我的克隆声音
    voice_type: str = "zh_female_vv_uranus_bigtts"   # 配音员音色或克隆音色 ID
    audio_name: str = ""                  # 已生成的配音文件名：文案/语种一致时直接复用，避免重复配音
    audio_text: str = ""                  # 该配音实际朗读的文本（用于校验是否可复用）
    audio_language: str = ""              # 该配音的语种
    audio_voice_type: str = ""            # 该配音的音色（克隆音色 ID / 配音员音色），用户明确选中即优先复用
    audio_voice_mode: str = ""            # 该配音的模式 ai/clone
    # 客户自带原声：audio_name 就是客户上传的 mp3/m4a/wav，直接当配音轨用。
    # 置 True 时：跳过文案生成、跳过翻译、绝不做 TTS（一次成片 0 模型调用 0 费用），
    # 文件缺失直接报错，绝不悄悄退回系统配音员。
    audio_direct: bool = False
    subtitle: bool = True                 # 是否烧录字幕（用户自选）
    subtitle_size: int = 46
    mix_original: float = 0.0             # 原声保留音量：0=关闭原声（默认，只听配音）/ 0.25=原声当背景
    lip_sync: bool = False                # ④ 一键生成固定不对口型（口型同步只在⑤分步生成用，省钱）
    origin: str = ""                      # 公网基址（如 https://ai.98jf.cn），口型同步要拉取文件


_PIPE_ST = {"running": False, "steps": [], "error": "", "output": "",
            "copy": "", "audio": "", "task_id": "", "started": 0, "finished": 0,
            "cost_info": {}}
_PIPE_LOCK = threading.Lock()
_PIPE_LANG_NAME = {"zh": "中文", "yue": "粤语", "en": "英语", "ja": "日语", "ko": "韩语",
                   "de": "德语", "fr": "法语", "es": "西班牙语", "pt": "葡萄牙语",
                   "it": "意大利语", "ru": "俄语", "ar": "阿拉伯语", "hi": "印地语",
                   "id": "印尼语", "vi": "越南语", "th": "泰语", "tr": "土耳其语",
                   "ms": "马来语", "fil": "菲律宾语", "pl": "波兰语", "hu": "匈牙利语"}


# 判断视频/文案适合哪种风格的关键词权重（视觉模型不可用时也能给建议）
STYLE_HINTS = {
    "工厂实拍型": ["工厂", "车间", "流水线", "生产线", "机器", "工人", "仓库", "打包",
                 "发货", "厂房", "车间里", "生产线", "factory", "workshop"],
    "细节工艺型": ["细节", "特写", "走线", "缝线", "针脚", "拉链", "面料", "五金", "做工",
                 "纹理", "手工", "缝制", "包边", "内里", "close-up", "stitch", "zipper", "fabric"],
    "对比测评": ["对比", "横评", "测评", "差别", "区别", "哪个好", "拆开", "PK", "实测", "vs"],
    "问答型": ["为什么", "能不能", "怎么选", "如何", "问答", "解答", "常问"],
    "价值干货": ["干货", "避坑", "教程", "指南", "知识", "技巧", "注意", "记住", "几点"],
    "场景种草型": ["卧室", "客厅", "床头", "沙发", "居家", "家里", "搭配", "装修", "氛围",
                "民宿", "样板间", "灯光", "床品", "home", "bedroom", "living room"],
    "情感治愈型": ["治愈", "放松", "疲惫", "睡", "晚安", "温暖", "陪伴", "幸福", "安静",
                "一个人", "情绪", "舒服", "安心", "relax", "cozy"],
    "福利引流型": ["清仓", "活动价", "特价", "优惠", "福利", "包邮", "现货", "便宜",
                "降价", "秒杀", "走量", "出清", "促销", "sale", "clearance", "discount"],
    "外贸B端供货型": ["OEM", "ODM", "外贸", "出口", "订单", "采购", "起订量", "集装箱",
                  "展会", "验厂", "供应链", "进口商", "批发商", "wholesale", "container",
                  "importer", "MOQ", "B2B"],
    "新品首发型": ["新品", "新款", "上新", "首发", "新色", "新花型", "新到", "刚下机",
                "今年新款", "new arrival", "new style"],
    "口碑证言型": ["客户", "反馈", "回头客", "复购", "评价", "好评", "感谢", "返图",
                "晒单", "老客", "补单", "testimonial", "review"],
}


def pick_style_by_text(*texts) -> tuple:
    """按关键词权重从文本里猜最合适的文案风格，返回 (key, 命中词)。
    只做兜底：视觉模型可用时以模型判断为准。"""
    blob = " ".join([str(t or "") for t in texts]).lower()
    if not blob.strip():
        return "", []
    best, best_hits = "", []
    for key, words in STYLE_HINTS.items():
        hits = [w for w in words if w.lower() in blob]
        if len(hits) > len(best_hits):
            best, best_hits = key, hits
    return best, best_hits


def _random_style(*texts) -> str:
    """用户没选风格时的兜底：能按内容判断就按内容，判断不出来再随机挑一个。
    随机池避开「外贸B端供货型」——那是给海外采购看的商务口吻，随机到这里容易跑偏。"""
    s, hits = pick_style_by_text(*texts)
    if s and hits:
        return s
    pool = [k for k in COPY_STYLES if k != "外贸B端供货型"] or list(COPY_STYLES)
    return random.choice(pool) if pool else ""


_VAN_CACHE = {}          # 视频风格分析结果缓存（同视频同关键词只花一次钱）


@app.post("/ctl/video/analyze")
def video_analyze(body: dict, request: Request = None):
    """AI 识别视频内容：抽 3 帧 → 豆包 SeedFlash 视觉理解。
    一次返回：内容描述 + 推荐文案风格（客户不用自己判断选哪个风格）。
    视觉模型不可用时，仍用文件名/关键词做本地风格建议，不阻断流程。"""
    name = str(body.get("video_name") or "").strip()
    vp = _FIND_UP(name)
    if not vp:
        raise HTTPException(404, "原视频不存在，请先上传")
    kw = str(body.get("keywords") or "").strip()
    # 结果缓存（2026-12-08 修 BUG）：同一视频 + 同一关键词只分析一次。
    # 以前前端每次进视频页/刷新都会重新调这个接口 → 每次都扣分 + 烧视觉模型额度。
    # 命中缓存直接返回，一分不扣；用户主动点「AI 重新判断」才带 refresh=true 重跑。
    _ck = ""
    try:
        _st = vp.stat()
        import hashlib as _hl
        _ck = _hl.md5(f"{vp.name}|{_st.st_size}|{int(_st.st_mtime)}|{kw}".encode()).hexdigest()
    except Exception:
        _ck = ""
    _refresh = bool(body.get("refresh"))
    if _ck and not _refresh and _ck in _VAN_CACHE:
        return {**_VAN_CACHE[_ck], "cached": True}
    style_keys = list(COPY_STYLES.keys())
    # 积分：视觉识别真实调用大模型，按 video_analyze 扣分，失败退回
    okc, cinfo = UAPI.charge(request, "video_analyze") if request else (True, {"free": True})
    if not okc:
        return _charge_deny(cinfo)
    # 只抽 2 帧：判断风格足够，抽帧更快（用户要求几秒出结果）
    frames = _video_frames(vp, 2)
    local_style, local_hits = pick_style_by_text(name, kw)
    if not frames:
        _charge_refund(cinfo, None, "视频识别·抽帧失败")
        return {"ok": False, "error": "抽帧失败，无法识别视频内容",
                "style": local_style, "style_reason": ("按文件名/关键词判断" if local_style else ""),
                "style_label": COPY_STYLES.get(local_style, {}).get("label", "")}
    spec = (
        "你是短视频内容分析师，同时负责给这条视频选一个最合适的文案风格。\n"
        "这是同一条短视频的 3 帧截图，先看清画面里是什么产品、什么场景、在做什么。"
        + (f"用户补充提示：{kw}。" if kw else "")
        + "\n然后从下面这份风格清单里，选唯一一个最适合这条视频内容与画面调性的风格：\n"
        + " / ".join(style_keys)
        + "\n判断依据：画面是车间生产就选工厂实拍型；是产品特写和做工细节就选细节工艺型；"
          "是家居场景和搭配就选场景种草型；是安静温柔的生活氛围就选情感治愈型；"
          "是促销清仓叫卖就选福利引流型；是新品上新就选新品首发型；"
          "是对比两个产品就选对比测评；是口播答疑就选问答型；"
          "是客户反馈截图和评价就选口碑证言型；是工厂接单外贸就选外贸B端供货型；"
          "画面快、卖点密集就选爆款钩子型；讲原理讲知识就选科普型；讲挑选方法就选价值干货。\n"
        "严格按下面三行输出，不要加任何多余内容、不要用 markdown：\n"
        "STYLE: 风格名（必须从上面清单里原样复制一个）\n"
        "REASON: 一句话说明为什么选它\n"
        "DESC: 2-3 句话说明① 产品/主体是什么 ② 画面展示了什么卖点或场景"
    )
    # 低温度 + 限制输出长度 + 30 秒超时：风格判断只要三行，别让模型长篇发挥
    _vr = LLM.text(spec, images=frames, temperature=0.2, max_tokens=600, timeout=30)
    for f in frames:
        try:
            Path(f).unlink()
        except Exception:
            pass
    if not _vr.get("ok"):
        _charge_refund(cinfo, None, "视频识别·模型未接通")
        return {"ok": False, "error": _vr.get("error") or "视觉模型未接通",
                "hint": "视频识别服务未开通，可直接手填关键词生成文案",
                "style": local_style, "style_reason": ("按文件名/关键词判断" if local_style else ""),
                "style_label": COPY_STYLES.get(local_style, {}).get("label", "")}
    raw = (_vr.get("text") or "").strip()
    style, reason, desc = "", "", raw
    for line in raw.splitlines():
        s = line.strip().lstrip("-").strip()
        low = s.lower()
        if low.startswith("style"):
            style = re.split(r"[:：]", s, maxsplit=1)[-1].strip().strip("「」\"'")
        elif low.startswith("reason"):
            reason = re.split(r"[:：]", s, maxsplit=1)[-1].strip().strip("「」\"'")
        elif low.startswith("desc"):
            desc = re.split(r"[:：]", s, maxsplit=1)[-1].strip()
    # 模型可能带英文括号说明或额外字符，做一次模糊匹配回注册表
    if style not in COPY_STYLES:
        for k in style_keys:
            if k and (k in raw or k.lower() in raw.lower()):
                style = k
                break
    if style not in COPY_STYLES:
        style, hits = pick_style_by_text(raw, name, kw)
        if style and not reason:
            reason = "按视频内容关键词判断（" + "、".join(hits[:3]) + "）"
    if style not in COPY_STYLES:
        # 模型给了不存在的风格、关键词也判断不出来 → 给一个通用默认，前端仍可手动改
        style = next(iter(COPY_STYLES), "")
        reason = reason or "画面信息不足，先按通用讲解风格，可手动改"
    if not desc or desc == raw:
        desc = re.sub(r"(?im)^\s*(STYLE|REASON)\s*[:：].*$", "", raw).strip()
    _res = {"ok": True, "description": desc or raw,
            "style": style, "style_label": COPY_STYLES.get(style, {}).get("label", ""),
            "style_reason": reason, "engine": _vr.get("provider") or ""}
    # 落缓存：下次同一视频同一关键词直接返回，不再扣分/调模型
    if _ck:
        if len(_VAN_CACHE) > 300:
            try:
                _VAN_CACHE.pop(next(iter(_VAN_CACHE)))
            except Exception:
                pass
        _VAN_CACHE[_ck] = _res
    return _res


# ==================== BGM 音乐：自带曲库 / AI 生成 / 外部 API 直链 ====================

class MusicGenBody(BaseModel):
    mood: str = "温暖治愈"
    extra: str = ""
    duration: int = 30
    provider: str = ""


@app.get("/ctl/music/providers")
def music_providers():
    """音乐通道配置状态（不回显任何 Key）+ 系统自带曲库清单 + 可选情绪。"""
    return {"ok": True, "providers": MUSIC.providers(),
            "moods": MUSIC.MOOD_KEYS, "builtin": BGM.list_tracks()}


@app.get("/ctl/music/preview/{tid}")
def music_preview(tid: str):
    """试听系统自带 BGM（首次访问时渲染，之后直接读缓存）。"""
    if tid not in BGM.TRACK_MAP:
        raise HTTPException(404, "曲目不存在")
    p = BGM.ensure_track(tid)
    return FileResponse(p, media_type="audio/mpeg" if p.suffix == ".mp3" else "audio/wav")


@app.post("/ctl/music/use-builtin")
def music_use_builtin(body: dict):
    """选用系统自带 BGM：复制一份到这个用户自己的目录。
    混剪只允许用自己目录里的文件，所以必须复制，不能直接引用曲库。"""
    tid = str(body.get("id") or "").strip()
    if tid not in BGM.TRACK_MAP:
        return {"ok": False, "error": "曲目不存在"}
    t = BGM.TRACK_MAP[tid]
    dest = _UP() / f"bgm_{tid}{BGM.ensure_track(tid).suffix}"
    try:
        if not dest.exists() or dest.stat().st_size < 10_000:
            import shutil as _sh
            _sh.copyfile(BGM.ensure_track(tid), dest)
    except Exception as e:
        return {"ok": False, "error": f"复制失败：{e}"}
    return {"ok": True, "path": str(dest), "name": dest.name,
            "title": t["name"], "mood": t["mood"], "size": dest.stat().st_size}


@app.post("/ctl/music/generate")
def music_generate(body: MusicGenBody):
    """AI 生成 BGM（MiniMax 官方或任意兼容 API），落盘到用户自己的目录。"""
    r = MUSIC.generate(mood=body.mood, extra=body.extra, duration=body.duration, dest_dir=_UP())
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error"), "no_provider": bool(r.get("no_provider"))}
    return {"ok": True, "path": r["path"], "name": r["name"], "size": r.get("size", 0),
            "provider": r.get("provider", ""), "mood": body.mood}


@app.post("/ctl/music/from-url")
def music_from_url(body: dict):
    """对接外部音乐 API：把对方返回的音频直链下下来直接用（万能兜底通道）。"""
    url = str(body.get("url") or "").strip()
    r = MUSIC.download_audio(url, _UP(), "bgm")
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error")}
    return {"ok": True, "path": r["path"], "name": r["name"], "size": r.get("size", 0)}


@app.post("/ctl/script/translate")
def script_translate(body: dict):
    """文案自动翻译：保留原意、按目标语言母语习惯自然表达，只返回译文。

    音画时长对齐（2026-12-08）：body 传 video_s（视频真实时长）时——
      1) 翻译 prompt 里给出「该语种在 X 秒内最多多少字符」的硬约束，让模型一次就翻到合适长度；
      2) 译完本地估算朗读秒数，若仍明显超时，再让模型出一版「精简翻译」；
      3) 万一还超长，最后按句本地裁剪兜底。
    目标：任何语种译文朗读时长 ≈ 视频时长，不拖到画面外。"""
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "文案为空"}
    lang = str(body.get("language") or "zh")
    lang_name = _PIPE_LANG_NAME.get(lang, lang)
    try:
        video_s = float(body.get("video_s") or 0)
    except Exception:
        video_s = 0.0
    budget = speech_char_budget(video_s, lang, safety=0.92) if video_s > 0 else 0
    # 「精简」一步到位：目标不是「刚好等于视频」，而是比视频短 2.5 秒，给首尾静音留余地。
    _force0 = bool(body.get("force_short"))
    _margin = SLIM_MARGIN_S if _force0 else 1.5
    target_s = speech_target_s(video_s, _margin)
    budget = speech_char_budget(target_s, lang, safety=0.98 if _force0 else 0.92) if target_s > 0 else 0
    # ---- 防重复扣费（2026-12-08）----
    # 同一段源文 + 同一目标语种 + 同一视频时长 = 同一个译文，翻一次就够了。
    # 用户来回切语种看效果、关掉页面重进、流水线又翻一遍，全部命中这个缓存，
    # 不再重复调模型——每次调用都是真金白银，这是最容易被忽视的浪费。
    _force = bool(body.get("force_short"))
    _cache_path = Path(__file__).resolve().parent / ".translate_cache.json"
    _ck = hashlib.md5(("|".join([text, lang, str(int(round(video_s))),
                                 "1" if _force else "0", "v3limit"])).encode("utf-8")).hexdigest()
    try:
        _tcache = json.loads(_cache_path.read_text(encoding="utf-8")) if _cache_path.exists() else {}
    except Exception:
        _tcache = {}
    _hit = _tcache.get(_ck)
    if isinstance(_hit, dict) and str(_hit.get("text") or "").strip():
        return {"ok": True, "text": _hit["text"], "language": lang, "source": "cache",
                "video_s": round(video_s, 2) if video_s > 0 else 0,
                "target_s": round(target_s, 1) if target_s > 0 else 0,
                "est_s": _hit.get("est_s"), "trimmed": bool(_hit.get("trimmed")),
                "char_limit": _hit.get("char_limit") or budget, "chars": len(_hit["text"]),
                "cached": True}
    budget_hint = ""
    if budget:
        budget_hint = (
            f"⑤ 硬性时长约束（最重要）：这段口播要用{lang_name}正常语速在约 {target_s:.0f} 秒内读完"
            f"（视频总长 {video_s:.0f} 秒，必须留出 {video_s - target_s:.0f} 秒余量，不能卡满），"
            f"译文最多约 {budget} 个字符（含空格）。超了必须精简——意思和关键卖点不能丢，只删修饰、"
            f"合并重复、压缩表达，宁短勿长，绝不能为了完整而拖长。\n"
        )
    spec = (
        "你是专业视频文案翻译。把下面的口播文案翻译成"
        f"{lang_name}，要求：① 完整保留原意和语气 ② 用{lang_name}母语者的自然表达，不逐字直译 "
        "③ 口语化，念出来顺口 ④ 只输出译文本身，不要任何解释、不要引号。\n"
        + budget_hint + "文案：\n" + text[:4000]
    )
    text2, engine = _ai_text(spec)
    if not text2:
        return {"ok": False, "error": "翻译模型未接通（DeepSeek/豆包都未配置或网络失败）"}
    t = text2.strip().strip('"').strip("「」")
    trimmed = False
    # force_short：用户主动点「精简到视频时长」→ 不管估算是否超标，都强制走精简翻译
    _force = bool(body.get("force_short"))
    # 译文仍超出视频时长 → 二次「精简翻译」，用更短表达塞进同样时长
    if budget and (_force or est_speech_seconds(t, lang) > target_s * 1.02):
        short_spec = (
            f"你是短视频口播精简翻译。把下面的文案用{lang_name}重新翻译成「精简版」，要求："
            f"① 必须在约 {target_s:.0f} 秒内用正常语速读完（视频 {video_s:.0f} 秒，要留余量），"
            f"最多约 {budget} 个字符（含空格） "
            "② 意思保持不变、关键卖点一个不少，只删修饰词、合并重复、把长句改短句 "
            "③ 念着顺口、像真人说话 ④ 只输出译文，不要解释、不要引号。\n文案：\n" + text[:4000]
        )
        t3, eng2 = _ai_text(short_spec)
        if t3 and t3.strip():
            cand = t3.strip().strip('"').strip("「」")
            if len(cand) < len(t):
                t = cand
                engine = eng2 or engine
                trimmed = True
    # 最后本地按句裁剪兜底：一律按「视频 - 余量」的目标时长切，模型再啰嗦也压得住
    t, cut2, est = trim_translation_to_duration(t, lang, target_s, safety=0.98)
    trimmed = trimmed or cut2
    # 写回译文缓存（只留最近 800 条，避免文件无限增长）
    try:
        _tcache[_ck] = {"text": t, "est_s": est, "trimmed": bool(trimmed),
                        "char_limit": budget, "ts": int(time.time())}
        if len(_tcache) > 800:
            _tcache = dict(sorted(_tcache.items(), key=lambda kv: kv[1].get("ts", 0))[-800:])
        _cache_path.write_text(json.dumps(_tcache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return {"ok": True, "text": t, "language": lang, "source": engine,
            "video_s": round(video_s, 2) if video_s > 0 else 0,
            "target_s": round(target_s, 1) if target_s > 0 else 0,
            "est_s": est, "trimmed": bool(trimmed),
            "char_limit": budget, "chars": len(t)}


# ==================== 文字转语音（多国语音）====================

class TtsMultiBody(BaseModel):
    text: str = ""                        # 要转语音的文字（任意语言）
    language: str = "zh"                  # 目标语音语种（默认中文，直接合成不翻译）
    voice_type: str = "zh_female_vv_uranus_bigtts"   # 音色（复用「配音与声音」里选的配音员）
    text_language: str = ""               # 传入文字本身的语言（已是目标语则跳过翻译）
    video_s: float = 0.0                  # 视频真实时长：翻译时按此控译文长度，音画时长一致


@app.post("/ctl/tts-multi")
def tts_multi(body: TtsMultiBody, request: Request):
    """文字转语音（多国语音）：默认中文 = 文字直接合成；
    选其他语种 = 先自动翻译成该国语言（母语者口吻）再合成，一步到位。"""
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "请填写要转语音的文字")
    lang = (body.language or "zh").strip()
    if lang != "zh" and lang not in CNS.DOUBAO_LANG_VOICE:
        raise HTTPException(400, f"该语种不在豆包官方音色支持范围，请从列表中选择: {lang}")
    voice = (body.voice_type or "zh_female_vv_uranus_bigtts").strip() or "zh_female_vv_uranus_bigtts"
    # 与中文配音一样做幂等：刷新/双击/网络重试都复用同一条结果。
    k = IDEM.key("tts-multi", {"text": text, "language": lang,
                               "voice_type": voice, "video_s": round(float(body.video_s or 0), 2),
                               "text_language": (body.text_language or "").strip()})
    cached, busy = IDEM.check(k)
    if cached is not None:
        return {**cached, "dedup": True}
    if busy or not IDEM.start(k):
        return {"ok": False, "busy": True,
                "error": "同样的配音正在生成中，请勿重复点击"}
    cinfo = {"cost": 0, "phone": ""}
    result = None
    try:
        # 积分：真实调用豆包合成，按 doubao_tts 扣分（管理员/免费额度走 charge 内部规则）
        okc, cinfo = UAPI.charge(request, "doubao_tts")
        if not okc:
            return _charge_deny(cinfo)
        lang_param = None
        note = ""
        # 用户选了哪个音色就用哪个：克隆音必须原样保留，只有没选克隆音时才退回官方语种音色。
        # 以前这里无条件 voice = spec_v["voice_type"]，导致「选了自己的复刻音、出来却是官方配音员」。
        voice_is_clone = CNS.is_clone_voice(voice)
        voice_name = "我的克隆声音" if voice_is_clone else ""
        if voice_is_clone:
            # 剥掉内部标记 @clone@，豆包只认真实音色 ID
            voice = CNS.clone_real_id(voice)
        if lang != "zh":
            spec_v = CNS.DOUBAO_LANG_VOICE[lang]
            _lp = spec_v.get("language") or lang
            if voice_is_clone:
                # 克隆音念外语：保留克隆音，只把目标语种传进去
                lang_param = _lp
            else:
                voice = spec_v["voice_type"]
                lang_param = _lp
                voice_name = spec_v["name"]
            src_lang = (body.text_language or "").strip()
            if src_lang and src_lang == lang:
                note = f"文案已是{LANGUAGE_NAMES.get(lang, lang)}，直接合成，配音员：{voice_name}"
            else:
                tr = script_translate({"text": text, "language": lang, "video_s": body.video_s})
                if not tr.get("ok"):
                    _charge_refund(cinfo, None, "tts-multi 翻译失败")
                    raise HTTPException(502, tr.get("error") or "自动翻译失败")
                text = tr["text"]
                note = f"已自动翻译成{LANGUAGE_NAMES.get(lang, lang)}，配音员：{voice_name}"
                if tr.get("trimmed"):
                    note += f"（已精简到约 {tr.get('est_s', 0)} 秒）"
        else:
            voice_name = voice_name or "系统配音员"
        # 音画时长对齐：合成前再按视频时长裁剪一次（含中文/已是目标语的情况），确保配音≈视频长度
        if float(body.video_s or 0) > 0:
            text, _tcut, _test = trim_translation_to_duration(
                text, lang, speech_target_s(float(body.video_s or 0), 2.0), safety=0.98)
            if _tcut:
                note = (note + f" · 已按视频时长精简到约 {_test:.0f} 秒").strip(" ·")
        r = LLM.tts(text, voice_type=voice, lang=lang, speed=1.0, lang_param=lang_param)
        if not r.get("ok"):
            _charge_refund(cinfo, None, "tts-multi 合成失败")
            raise HTTPException(502, r.get("error") or "语音合成失败")
        # 替换式配音：文字转语音这条入口也只保留最新一条，杜绝多份堆积
        try:
            import workbench_api as _WB
            _WB._prune_old_audios(Path(r["data"]["output"]).name)
        except Exception:
            pass
        result = {"ok": True, "output": r["data"]["output"], "size": r["data"].get("size"),
                  "text_used": text, "language": lang, "note": note,
                  "voice_name": voice_name, "voice_is_clone": bool(voice_is_clone),
                  "voice_type_used": voice}
        return result
    except HTTPException:
        raise
    except Exception:
        _charge_refund(cinfo, None, "tts-multi 异常")
        raise
    finally:
        IDEM.finish(k, result)


def _pipeline_steps(body: PipelineBody):
    """一键流水线主线程：文案→翻译→配音→口型同步→字幕→成片。每步真实调用，失败即停并记录原因。"""
    st = _PIPE_ST
    st["started"] = time.time()
    st["finished"] = 0
    steps = st["steps"]

    def step(key, name):
        steps.append({"key": key, "name": name, "status": "doing", "note": ""})
        return steps[-1]

    def done_step(s, note=""):
        s["status"] = "done"
        s["note"] = note

    def fail(key, err):
        if steps and steps[-1]["status"] == "doing":
            steps[-1]["status"] = "failed"
            steps[-1]["note"] = str(err)[:300]
        st["running"] = False
        st["finished"] = time.time()
        st["error"] = f"{key}: {err}"[:400]
        # 一键成片失败 → 本次扣的积分原路退回（不含已实际消耗的第三方 API 成本由站长承担）
        try:
            ci = dict(st.get("cost_info") or {})
            if ci.get("phone") and int(ci.get("cost") or 0) > 0 and not ci.get("refunded"):
                import user_store as _US
                _US.add_credits(ci["phone"], int(ci["cost"]), "退回：一键成片失败")
                ci["refunded"] = True
                st["cost_info"] = ci
                st["note"] = "任务失败，本次积分已退回"
        except Exception:
            pass

    try:
        vp = _FIND_UP(body.video_name)
        if not vp:
            fail("upload", f"原视频不存在: {body.video_name}")
            return
        # 先取视频真实时长，供 S1 控字数 / S2 控译文长度 / S3 音频对齐统一使用（本地 ffprobe，不调模型）
        try:
            _vdur0 = DAPI.media_duration_s(vp)
            if _vdur0 and _vdur0 > 0:
                st["video_s"] = round(_vdur0, 2)
        except Exception:
            pass
        origin = (body.origin or "").strip().rstrip("/")
        # ---- S1 文案（自然口播稿，不是分镜）----
        s = step("copy", "生成自然口播文案")
        copy_text = (body.copy_text or "").strip()
        if body.audio_direct:
            # 客户自带原声：音频已经定死了念什么，再花钱让模型写文案毫无意义。
            done_step(s, "客户自带原声：不改写、不调模型" if not copy_text
                      else "客户自带原声（这段文字仅用于烧字幕）")
        elif copy_text:
            done_step(s, "使用用户提供的文案")
        else:
            desc = ""
            fr = _video_frames(vp, 3)
            if fr:
                ra = LLM.text(
                    "你是视频内容分析师。这是同一条短视频的 3 帧截图。判断视频里是什么产品/场景/人物在做什么，"
                    "输出 2-3 句中文描述：① 产品/主体是什么 ② 画面展示了什么卖点或场景。"
                    + (f"用户提示：{body.keywords}。" if body.keywords else ""), images=fr)
                for f in fr:
                    try:
                        Path(f).unlink()
                    except Exception:
                        pass
                if ra.get("ok"):
                    desc = (ra.get("text") or "").strip()
            if not desc and body.keywords:
                desc = f"产品关键词：{body.keywords}"
            if not desc:
                fail("copy", "无法生成文案：请填写文案或关键词（视频识别服务未开通）")
                return
            vdur = 0.0
            try:
                vdur = DAPI.media_duration_s(vp)
            except Exception:
                pass
            sec = int(round(vdur)) or 30
            sec = max(5, min(sec, 300))
            st["video_s"] = round(vdur, 2)
            # 音画时长对齐：按目标配音语种反推中文字数（含翻译膨胀系数），不按中文 4 字/秒
            n_zh = copy_char_limit(sec, body.language) or int(sec * 3.0)
            # 用户没选风格 → 按视频识别内容和关键词判断，判断不出来就随机给一个
            if not (body.style or "").strip():
                body.style = _random_style(desc, body.keywords)
            # 风格硬指令：与文案创作页共用 COPY_STYLES 注册表，保证同一风格同一写法
            style_rules = COPY_STYLES.get(body.style, {}).get("rules", "")
            if not style_rules and body.style:
                style_rules = (f"【自定义风格 · 必须严格执行】整篇文案按「{body.style}」的风格来写，"
                               "语气、用词、节奏都要符合这个风格的特征。")
            if style_rules and body.style:
                style_rules += "\n" + STYLE_DISCIPLINE.format(style=body.style)
            spec = (
                "你是短视频口播文案写手。根据下面的产品/视频信息，写一段【自然口播稿】——就是人站在镜头前直接念出来的连贯文字。\n"
                "硬性要求：\n"
                "1. 绝不是分镜脚本：不许有镜头标记、【】标记、画面描述括号，就是一段可以直接念的话。\n"
                f"2. {style_rules if style_rules else '风格：自然口播，口语顺口。'}\n"
                "3. 结构：以所选风格的规则为准；风格没有规定时按 钩子抓人 → 中间卖点 → 结尾引导 组织，两者冲突时服从风格。\n"
                f"4. 长度：中文严格控制在 {n_zh} 字以内（对应约 {sec} 秒口播，"
                f"最终要翻译成{_PIPE_LANG_NAME.get(body.language, body.language)}朗读，"
                f"宁短勿长，超了声音会拖到画面外），句子短、口语顺口。\n"
                "5. 只输出文案本身，不要标题、不要解释、不要引号。\n"
                f"产品/视频信息：\n{desc[:1200]}"
            )
            t1, engine = _ai_text(spec)
            if not t1:
                fail("copy", "文案模型未接通：" + (st.get("last_ai_err") or "DeepSeek/豆包均未配置"))
                return
            copy_text, _was_trimmed = trim_copy_to_limit(
                t1.strip().strip('"').strip("「」"), n_zh)
            done_step(s, f"AI 自动生成（{engine}），按视频 {sec} 秒控 {n_zh} 字，视频识别：{desc[:60]}")
        st["copy"] = copy_text
        # ---- S2 翻译（目标语言≠中文时）----
        target = body.language
        src_lang = (getattr(body, "copy_language", "") or "zh").strip() or "zh"
        if body.audio_direct:
            # 客户原声已是成品音频：翻译只会白花钱，而且译出来也用不上。
            steps.append({"key": "translate", "name": "跳过翻译（用客户原声）",
                          "status": "done", "note": "配音直接用客户上传的音频，不需要译文"})
            speak_text = copy_text
        elif target != "zh" and src_lang == target and copy_text.strip():
            # 用户引用的是本页已翻好的译文 → 直接念，不再花一次翻译
            steps.append({"key": "translate", "name": f"文案已是{_PIPE_LANG_NAME.get(target, target)}",
                          "status": "done", "note": "跳过翻译（结果框已切换为该语种）"})
            speak_text = copy_text
        elif target != "zh":
            s = step("translate", f"自动翻译成{_PIPE_LANG_NAME.get(target, target)}")
            # 音画时长对齐：按目标语种朗读速率给译文设字数预算，翻译时就要求压进视频时长内
            _vs = float(st.get("video_s") or 0)
            _vt = speech_target_s(_vs, 2.0)          # 配音目标：比视频短 2 秒，绝不拖到画面外
            _vb = speech_char_budget(_vt, target, safety=0.95) if _vt > 0 else 0
            _bhint = ""
            if _vb:
                _bhint = (f"⑤ 硬性时长约束（最重要）：这段口播要在约 {_vt:.0f} 秒内读完（视频 {_vs:.0f} 秒，留 2 秒余量），"
                          f"译文最多约 {_vb} 个字符（含空格）。超了必须精简——意思和关键卖点不能丢，"
                          f"只删修饰、压缩表达、宁短勿长。\n")
            spec = ("你是专业视频文案翻译。把口播文案翻译成" + _PIPE_LANG_NAME.get(target, target) +
                    "，要求：① 完整保留原意和语气 ② 母语者自然表达，不逐字直译 ③ 口语顺口 "
                    "④ 若文案已是目标语言则原样返回 ⑤ 只输出译文。\n"
                    + _bhint + "文案：\n" + copy_text[:4000])
            t2, engine = _ai_text(spec)
            if not t2:
                fail("translate", "翻译模型未接通")
                return
            speak_text = t2.strip().strip('"').strip("「」")
            # 译文仍明显超视频时长 → 先让模型出「精简版」，再本地按句裁剪兜底
            if _vb and est_speech_seconds(speak_text, target) > _vt * 1.02:
                _short = ("你是短视频口播精简翻译。把下面文案用" + _PIPE_LANG_NAME.get(target, target)
                          + f"重新翻成「精简版」：① 必须在约 {_vt:.0f} 秒内正常语速读完，最多约 {_vb} 个字符 "
                          "② 意思保持不变、关键卖点一个不少，只删修饰、合并重复、长句改短句 "
                          "③ 念着顺口、像真人说话 ④ 只输出译文。\n文案：\n"
                          + copy_text[:4000])
                _t3, _e3 = _ai_text(_short)
                if _t3 and _t3.strip():
                    _cand = _t3.strip().strip('"').strip("「」")
                    if len(_cand) < len(speak_text):
                        speak_text = _cand
            speak_text, _tcut, _test = trim_translation_to_duration(speak_text, target, _vt, safety=0.98)
            done_step(s, f"译文（{engine}）：{speak_text[:60]}"
                      + (f" · 已精简到约 {_test:.0f} 秒" if _tcut else ""))
        else:
            speak_text = copy_text
        st["speak_text"] = speak_text
        # ---- S3 配音（优先复用本页刚生成且文本/语种完全一致的配音）----
        s = step("tts", "准备配音轨")
        audio_path = None
        reused = False
        if body.audio_direct:
            # 客户自带原声：只解析文件，一个合成请求都不发。
            # 文件不合法就直接失败——绝不悄悄退回系统配音员或另生成一段。
            _ap = DAPI._resolve_upload(body.audio_name) if body.audio_name else None
            if not _ap or not _ap.exists():
                fail("tts", f"客户原声文件不存在：{body.audio_name or '(未选择)'}，请重新上传原声")
                return
            if _ap.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
                fail("tts", f"客户原声不是音频：{_ap.name}（支持 mp3 / wav / m4a / aac / flac / ogg）")
                return
            audio_path = _ap
            reused = True
            st["audio_direct"] = True
        elif body.audio_name:
            _ap = DAPI._resolve_upload(body.audio_name)
            _norm = lambda x: re.sub(r"\s+", "", str(x or "")).strip()
            _lang_ok = (body.audio_language or target) == target
            # 用户明确选中的配音（尤其克隆音）：文本可能因二次翻译略有出入，
            # 只要语种对、文件有效就复用，避免又合成一条新的堆在作品库。
            _explicit = bool(getattr(body, "audio_voice_type", "") or getattr(body, "audio_voice_mode", ""))
            _text_ok = _norm(body.audio_text) == _norm(speak_text)
            if (_ap and _ap.exists() and not DAPI.is_scrap_file(_ap.name)
                    and _lang_ok and (_text_ok or _explicit)):
                audio_path = _ap
                reused = True
        if not reused:
            # 合成前统一按视频真实时长裁剪文本：覆盖「文案已是目标语 / 用户手写译文」超长的情况
            speak_text, _sc, _se = trim_translation_to_duration(
                speak_text, target, speech_target_s(float(st.get("video_s") or 0), 2.0), safety=0.98)
            st["speak_text"] = speak_text
            voice = (body.voice_type or "zh_female_vv_uranus_bigtts").strip() or "zh_female_vv_uranus_bigtts"
            lang_param = None
            if target != "zh":
                spec_v = CNS.DOUBAO_LANG_VOICE.get(target)
                # 外语配音音色规则（与 /ctl/wb/voice/tts 对齐）：
                # - 克隆音色(custom_/S_/_icl) 和 2.0 大模型音色(*_bigtts)：保持用户所选，
                #   只把语种通过 lang_param 传给 v3（explicit_language），v3 支持多语种，且不会碰 BV 1.0。
                # - 仅当用户选的是内置 1.0 BV 小模型音色时，才按语种换成对应官方音色。
                # 旧代码无条件换成 BV 音色 → 账号没开通 1.0 → 403 → 整个 TTS 进冷却 → 外语没备用链路全挂。
                _is_bv_preset = any(voice == v["voice_type"] for v in CNS.DOUBAO_VOICES)
                if spec_v:
                    lang_param = spec_v["language"]
                    if _is_bv_preset:
                        voice = spec_v["voice_type"]
            r = LLM.tts(speak_text, voice_type=voice, lang=target, speed=1.0, lang_param=lang_param)
            if not r.get("ok"):
                fail("tts", r.get("error") or "豆包语音合成失败（检查 DOUBAO_APP_ID/DOUBAO_ACCESS_TOKEN）")
                return
            audio_path = Path(r["data"]["output"])
        st["audio"] = audio_path.name
        if not reused:
            # 替换式配音：仅当流水线【新合成】配音时才清理旧配音——本账号输出目录里
            # 其他配音音频全删，保证「一键成片」「文字转语音」「用我的声音配音」三个入口
            # 共用时账号里永远只留一条。若本次是复用用户已选配音，绝不清理（否则会删掉
            # 用户刚生成、正准备用的那条）。声音样本和视频成片(.mp4)不受影响。
            try:
                import workbench_api as _WB
                _WB._prune_old_audios(audio_path.name)
            except Exception:
                pass
        # 日志里写清这次到底用了谁的音色：克隆音还是系统配音员。
        # 用户最怕"听起来不像我"，光看文件名看不出，这里直接标出来，一眼可核对。
        _vt_show = str(body.voice_type or getattr(body, "audio_voice_type", "") or "")
        _vt_note = ""
        if _vt_show:
            try:
                _vt_note = " · " + ("克隆音 " if CNS.is_clone_voice(_vt_show) else "配音员 ") + CNS.clone_real_id(_vt_show)
            except Exception:
                _vt_note = " · " + _vt_show
        if body.audio_direct:
            done_step(s, f"客户原声：{audio_path.name}"
                         f"（{audio_path.stat().st_size//1024}KB）· 未调用任何语音合成，0 费用")
        else:
            done_step(s, ("复用已生成配音：" if reused else "配音完成：")
                      + f"{audio_path.name}（{audio_path.stat().st_size//1024}KB）" + _vt_note)
        # 音画时长对齐（全站强制规则）：按上传视频【真实时长】贴合，
        # 不再硬压 2 倍速；偏短补静音、偏长轻推后淡出，声音干净不变调。
        try:
            _vd = DAPI.media_duration_s(vp)
            if _vd > 1.0:
                st["video_s"] = round(_vd, 2)
                _fr = DAPI.fit_audio_duration(audio_path, _vd)
                if _fr.get("ok") and _fr["data"].get("path"):
                    audio_path = Path(_fr["data"]["path"])
                    st["audio"] = audio_path.name
                    _m = _fr["data"].get("mode")
                    _note = {"as_is": "时长已吻合", "speed_up": "已轻微调速对齐",
                             "trim_fade": "已裁掉超出部分并淡出", "pad_silence": "末尾已补静音对齐"}.get(_m, "")
                    if _note:
                        s["note"] = (s.get("note") or "") + f" · {_note}（视频 {_vd:.1f} 秒）"
        except Exception:
            pass
        # ---- S4 两种模式：勾选对口型 → 口型同步大模型；不勾 → 直接配音合成（零 API 费）----
        final = None
        if not body.lip_sync:
            _mx = 0.0
            try:
                _mx = max(0.0, min(1.0, float(body.mix_original or 0)))
            except Exception:
                _mx = 0.0
            s = step("dub", "视频配音合成（模式二 · 不对口型 · 零 API 费用）"
                           + (f"·原声混入 {int(_mx*100)}%" if _mx > 0 else "·原声已关闭"))
            # 本地 ffmpeg 直合成（画面 copy 不重编码，秒级），超时由能力内部控制
            rd = DAPI.call("ffmpeg_replace_audio",
                           {"video_path": str(vp), "audio_path": str(audio_path),
                            "mix_original": _mx})
            if not rd.get("ok"):
                fail("dub", rd.get("error") or "配音合成失败")
                return
            final = Path(rd["data"]["output"])
            done_step(s, f"配音成片已生成：{final.name}"
                         + (f"（画面未动，原声按 {int(_mx*100)}% 混入）" if _mx > 0
                            else "（画面未动，原声已彻底关闭，只留配音）"))
        else:
            if not origin:
                fail("lipsync", "缺少公网地址 origin：口型同步服务要求公网可访问的视频/音频 URL")
                return
            s = step("lipsync", "提交口型同步（保留五官/背景，只动嘴型）")
            vurl = f"{origin}/files/{vp.name}"
            aurl = f"{origin}/files/{audio_path.name}"
            rl = CNS.tencent_lipsync(ref_video_url=vurl, driver="OriginalVoice",
                                     audio_url=aurl, mouth_mode="Soft", keep_original_silent=True)
            if not rl.get("ok"):
                fail("lipsync", rl.get("error") or "口型同步提交失败")
                return
            task_id = rl["data"]["task_id"]
            st["task_id"] = task_id
            # 【积分埋点】口型同步提交计费（credits.PRICE.lipsync_submit，免费期 0 分）
            import credits as CRED
            CRED.charge("guest", "lipsync_submit", task_id)
            done_step(s, f"已提交 TaskId={task_id}，云端生成中（一般 3-15 分钟）")
            # ---- S5 轮询下载（仅口型同步模式）----
            s = step("poll", "等待口型同步完成并下载")
            for i in range(240):  # 最长约 40 分钟
                time.sleep(10)
                rp = CNS.tencent_lipsync_progress(task_id)
                if not rp.get("ok"):
                    if i < 5:      # 前几次查询失败宽容（云端偶发抖动）
                        continue
                    fail("poll", rp.get("error") or "进度查询失败")
                    return
                d = rp["data"]
                if d.get("done") and d.get("output"):
                    final = Path(d["output"])
                    break
            if final is None or not final.exists():
                fail("poll", "等待超时（40 分钟）未完成，请稍后在「我的作品」查看或重新生成")
                return
            done_step(s, f"口型成片已下载：{final.name}")
        # ---- S6 字幕（可选）----
        out_final = final
        if body.subtitle and body.audio_direct and not (speak_text or "").strip():
            steps.append({"key": "subtitle", "name": "跳过字幕（客户原声没有对应文字）",
                          "status": "done",
                          "note": "要字幕时，把原声实际念的文字填进「文案结果」再成片即可"})
        elif body.subtitle:
            s = step("subtitle", "烧录字幕（与配音语言一致）")
            # audio_path=配音文件：字幕时间轴按语音实际时长对齐（说到哪句显示哪句，语音结束字幕收尾）
            rs = DAPI.call("ffmpeg_burn_subtitles",
                                      {"video_path": str(final), "subtitle_text": speak_text,
                                       "audio_path": str(audio_path),
                                       "language": (src_lang if body.audio_direct else target),
                                       "font_size": int(body.subtitle_size), "position": "bottom"})
            if rs.get("ok"):
                out_final = Path(rs["data"]["output"])
                done_step(s, f"字幕 {rs['data']['segments']} 条已烧录")
            else:
                s["status"] = "done"
                s["note"] = "字幕烧录失败（成片不受影响）：" + str(rs.get("error"))[:150]
        # 字幕版成功后就删掉无字幕中间版，避免「我的作品」里同一任务出现两条视频。
        # 只在确认最终文件存在且与中间版不同后删除，异常不影响已生成的成片。
        if out_final != final and out_final.exists() and final.exists():
            try:
                final.unlink()
            except OSError:
                pass
        # ---- S7 完成 ----
        st["output"] = out_final.name
        st["running"] = False
        st["finished"] = time.time()
        # 剪辑中间碎片自动清理：合成已成功，切片/拼接/拟合音频不再需要。
        # 只删明确中间文件，保护 120 秒防并发；不碰成片、配音、克隆样本、上传原片。
        try:
            # 本轮的拟合音频此刻已不再需要（字幕时间轴也已用完），立即删。
            if audio_path and DAPI.is_scrap_file(audio_path.name):
                audio_path.unlink(missing_ok=True)
            _sc, _sf, _sn = DAPI.purge_scraps(out_final.parent, protect=120)
            if _sc:
                st["scraps_removed"] = _sc
            # 删除「已有字幕成片却还留着无字幕中间版」的重复视频（两份一模一样）
            # protect=0：本轮成片刚写完就要立即判，120 秒保护期会让中间版躲过一次清理，
            # 结果「我的作品」里还是两条视频（用户反复反馈的问题根因）。
            _oc, _on = DAPI.purge_orphan_dubbed(out_final.parent, protect=0)
            if _oc:
                st["orphan_dubbed_removed"] = _oc
        except Exception:
            pass
        steps.append({"key": "done", "name": "✅ 完成", "status": "done",
                      "note": f"成片：{out_final.name}，已可在「我的作品」预览/下载"})
    except Exception as e:
        fail("exception", str(e))


@app.post("/ctl/pipeline/run")
def pipeline_run(body: PipelineBody, request: Request):
    """一键成片：上传的视频 + 文案(可自动) → 翻译 → 配音 → 口型同步 → 字幕 → 成片。

    注意顺序（2026-12-07 修）：先做三项硬校验（视频名、视频真实存在、没有并行任务），
    全部通过才扣积分 —— 校验不过绝不扣分，避免用户白扣。
    """
    if not body.video_name.strip():
        raise HTTPException(400, "请先上传原视频")
    if not _FIND_UP(body.video_name):
        raise HTTPException(400, f"原视频不存在或已过期：{body.video_name}，请重新上传")
    if _PIPE_ST.get("running"):
        raise HTTPException(429, "已有一条一键生成任务进行中，请等待完成（进度见下方）")
    # 每日花费护栏：一键成片是最贵的一条链（翻译+配音+合成），次数到上限先停，
    # 且要在扣积分之前判断，不让用户白扣。
    try:
        import cost_guard as _CG
        _okp, _up, _lp = _CG.check("pipeline_runs", 1)
        if not _okp:
            raise HTTPException(429, _CG.deny_message("pipeline_runs", _up, _lp))
        _CG.add("pipeline_runs", 1)
    except HTTPException:
        raise
    except Exception:
        pass
    okc, cinfo = UAPI.charge(request, "pipeline")
    if not okc:
        return {"ok": False, "need_credits": True,
                "need_unlock": bool(cinfo.get("need_unlock")),
                "min": cinfo.get("min"),
                "error": cinfo.get("error") or "积分不足，请先充值",
                "need": cinfo.get("need"), "credits": cinfo.get("credits")}
    with _PIPE_LOCK:
        if _PIPE_ST["running"]:
            # 极端并发：刚扣完分被另一条抢先 → 立即退分，不让用户吃亏
            try:
                if int(cinfo.get("cost") or 0) > 0 and cinfo.get("phone"):
                    import user_store as _US
                    _US.add_credits(cinfo["phone"], int(cinfo["cost"]), "退回：已有任务进行中")
            except Exception:
                pass
            raise HTTPException(429, "已有一条一键生成任务进行中，请等待完成（进度见下方）")
        _PIPE_ST.update({"running": True, "steps": [], "error": "", "output": "",
                         "copy": "", "audio": "", "task_id": "", "phone": _me_phone(),
                         "started": time.time(), "finished": 0,
                         "cost_info": {"phone": cinfo.get("phone") or "",
                                       "cost": int(cinfo.get("cost") or 0),
                                       "refunded": False}})
    _ctx_thread(_pipeline_steps, (body,), "pipeline")
    return {"ok": True, "note": "流水线已启动，用 /ctl/pipeline/status 查进度"}


@app.get("/ctl/pipeline/status")
def pipeline_status():
    """一键流水线实时进度：每步状态 + 日志 + 失败原因 + 成片文件名。
    （内部计费信息不返回给前端，避免把手机号带出去）"""
    st = {k: v for k, v in dict(_PIPE_ST).items() if k not in ("cost_info", "phone")}
    # 别人的任务只回报「有没有在跑」，不暴露步骤、文案、成片文件名
    if not _can_see(_PIPE_ST):
        return {"ok": True, "running": bool(_PIPE_ST.get("running")), "other": True}
    return {"ok": True, **st}


@app.get("/ctl/credits/me")
def credits_me():
    """当前用户积分与消耗明细（游客期 uid=guest）。
    TODO(用户体系上线后): uid 从登录 Cookie 解出，替换默认值。"""
    import credits as CRED
    return CRED.me("guest")


# ==================== 本地算力网络（本机直剪）已下线（2026-12-07）====================
# 原 agent.py 心跳/派单/回传与本机直剪功能整体移除，渲染统一由云端执行。


@app.get("/ctl/cap/outputs")
def cap_outputs():
    """列出能力产出目录里的文件（供下载/预览）。"""
    out = []
    d = DAPI._outdir()
    if d.exists():
        for f in sorted(d.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if f.is_file() and not f.name.startswith("_"):
                out.append({"name": f.name, "size": f.stat().st_size,
                            "mtime": f.stat().st_mtime})
    return out[:50]


@app.get("/capfile/{name}")
def cap_file(name: str):
    """下载/预览能力产出文件。"""
    from fastapi.responses import FileResponse as FR
    f = DAPI._outdir() / Path(name).name
    if not f.exists():
        raise HTTPException(404, "文件不存在")
    media = "video/mp4" if f.suffix.lower() == ".mp4" else \
            "audio/mpeg" if f.suffix.lower() == ".mp3" else \
            "audio/wav" if f.suffix.lower() == ".wav" else None
    return FR(str(f), media_type=media)


# ==================== 工具直调路由（v3 新增）====================

@app.get("/ctl/featured")
def featured():
    """核心能力快捷入口清单。"""
    return [{"tool": t, "name": n, "cap": c, "desc": d} for t, n, c, d in FEATURED]


@app.get("/ctl/tools")
def tools_list():
    """官方全部工具清单。优先实时从 registry 取，失败则回退静态 manifest。"""
    live = _runner("list", timeout=90)
    if live.get("ok") and live.get("tools"):
        return {"ok": True, "source": "live", "count": live["count"], "tools": live["tools"]}
    # 回退静态清单
    mf = Path(__file__).resolve().parent / "tools_manifest.json"
    if mf.exists():
        data = json.loads(mf.read_text(encoding="utf-8"))
        return {"ok": True, "source": "static", "count": len(data),
                "tools": [{"name": t["name"], "capability": t.get("capability", ""),
                           "provider": t.get("provider", ""), "tier": t.get("tier", ""),
                           "desc": t.get("desc", ""), "status": "unknown"} for t in data]}
    return {"ok": False, "error": live.get("error", "工具清单不可用"), "tools": []}


@app.get("/ctl/tool/schema/{name}")
def tool_schema(name: str):
    result = _runner("schema", name, timeout=60)
    if result.get("ok"):
        return result
    # live 读取失败（模块缺依赖）→ 从静态 manifest 兜底 schema
    mf = Path(__file__).resolve().parent / "tools_manifest.json"
    if mf.exists():
        data = json.loads(mf.read_text(encoding="utf-8"))
        t = next((x for x in data if x["name"] == name), None)
        if t:
            schema = {"type": "object", "required": t.get("required", []),
                      "properties": t.get("schema", {})}
            return {"ok": True, "name": name, "source": "static",
                    "capability": t.get("capability", ""), "provider": t.get("provider", ""),
                    "status": "unknown", "schema": schema,
                    "install": "（该工具模块在服务器上不可用，参数来自静态契约；执行需先补齐依赖/API Key）",
                    "required": t.get("required", [])}
    return result


@app.post("/ctl/tool/dryrun")
def tool_dryrun(body: ToolRunBody):
    inp = json.dumps(body.inputs, ensure_ascii=False)
    return _runner("dryrun", body.tool, inp, timeout=60)


@app.post("/ctl/tool/run")
def tool_run(body: ToolRunBody):
    if not body.tool.strip():
        raise HTTPException(400, "工具名不能为空")
    job_id = uuid.uuid4().hex[:10]
    j = {"id": job_id, "tool": body.tool, "inputs": body.inputs,
         "started": time.time(), "proc": None, "finished": None,
         "exit_code": None, "result": None, "phone": _me_phone()}
    with _tool_jobs_lock:
        _tool_jobs[job_id] = j
    _ctx_thread(_run_tool_job, (job_id, body.tool, body.inputs), "tool-job")
    return {"ok": True, "job_id": job_id}


@app.get("/ctl/tool-jobs")
def tool_jobs():
    out = []
    for j in _tool_jobs.values():
        if not _can_see(j):
            continue
        running = j.get("finished") is None and j.get("proc") is not None
        out.append({"id": j["id"], "tool": j["tool"], "started": j["started"],
                    "running": running, "finished": j.get("finished"),
                    "exit_code": j.get("exit_code"), "result": j.get("result")})
    out.sort(key=lambda x: -x["started"])
    return out


@app.get("/ctl/tool-jobs/{job_id}/log")
def tool_job_log(job_id: str, offset: int = 0):
    j = _tool_jobs.get(job_id)
    if not j:
        raise HTTPException(404, "任务不存在")
    if not _can_see(j):
        raise HTTPException(403, "无权查看该任务")
    log_path = TOOL_LOG_DIR / f"tool_{job_id}.log"
    data = log_path.read_text(encoding="utf-8", errors="ignore") if log_path.exists() else ""
    text = data[offset:] if offset < len(data) else ""
    return JSONResponse({"text": text, "offset": len(data),
                         "running": j.get("finished") is None,
                         "result": j.get("result")})


@app.post("/ctl/tool/stop/{job_id}")
def tool_stop(job_id: str):
    j = _tool_jobs.get(job_id)
    if not j or j.get("proc") is None:
        raise HTTPException(404, "任务不存在或已结束")
    if not _can_see(j):
        raise HTTPException(403, "无权停止该任务")
    subprocess.run(["bash", "-lc", f"pkill -P {j['proc'].pid}; kill {j['proc'].pid}"],
                   capture_output=True)
    return {"ok": True}


ALLOWED_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
               ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg",
               ".jpg", ".jpeg", ".png", ".webp", ".bmp"}


_BAD_NAME = re.compile(r"[^A-Za-z0-9._-]+")

AUDIO_EXT_SET = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}


def _ascii_name(name: str) -> str:
    """把上传文件名统一成纯字母数字（防豆包/口型同步等第三方接口报错）。

    中文名、空格、括号、emoji 全部会被第三方 API 拒绝（它们拿文件名拼 URL/路径），
    所以在落盘前就换成 ASCII；扩展名和非中文部分保留，纯中文名用类型兜底成
    video / audio / image + 时间戳，既安全又能一眼看出是什么类型。
    """
    raw = Path(str(name or "")).name
    stem, ext = os.path.splitext(raw)
    ext = ext.lower()
    s = _BAD_NAME.sub("_", stem)
    s = re.sub(r"_{2,}", "_", s).strip("._-")
    kind = ("audio" if ext in AUDIO_EXT_SET
            else "image" if ext in IMG_EXT else "video")
    if not s or len(s) < 3 or s.isdigit():      # 纯中文名被吃掉 / 只剩 "1" 这类
        s = f"{kind}_{s}" if s else kind
    if len(s) > 40:
        s = s[:40].strip("._-") or kind
    return f"{s}{ext}"


# ==================== 每人磁盘配额（防爆盘）====================
_QUOTA_CACHE = {}          # {手机号: (时间戳, 已用字节)}


def _dir_bytes(d: Path) -> int:
    total = 0
    try:
        for f in d.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                continue
    except Exception:
        pass
    return total


def _quota_bytes() -> int:
    """单账号虚拟空间配额（MB）。WB_USER_QUOTA_MB=0 表示不限制。默认 3072MB = 3G。"""
    try:
        mb = int(os.environ.get("WB_USER_QUOTA_MB", "3072") or 3072)
    except Exception:
        mb = 3072
    return max(0, mb) * 1024 * 1024


def _used_bytes(ttl: int = 30) -> int:
    """当前账号 4 个目录已占空间（30 秒缓存，避免每次上传都全盘扫）。"""
    try:
        import user_ctx as U
        key = U.user_key()
        now = time.time()
        hit = _QUOTA_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        used = sum(_dir_bytes(d) for d in U.all_dirs())
        _QUOTA_CACHE[key] = (now, used)
        return used
    except Exception:
        return 0


def _quota_guard(extra: int = 0):
    """空间不够就抛 413，并告诉用户已用多少、上限多少。"""
    q = _quota_bytes()
    if q <= 0:
        return
    used = _used_bytes()
    if used + max(0, int(extra)) > q:
        raise HTTPException(413,
            f"本账号空间已用 {used // 1048576}MB，上限 {q // 1048576}MB。"
            f"请先到「我的作品 / 素材库」删除不用的素材，或联系站长扩容。")


@app.post("/ctl/upload")
async def upload(request: Request):
    raw_name = Path(request.query_params.get("name", "")).name
    if not raw_name:
        raise HTTPException(400, "文件名为空")
    if Path(raw_name).suffix.lower() not in ALLOWED_EXT:
        raise HTTPException(400, f"不支持的格式 {Path(raw_name).suffix.lower()}")
    name = _ascii_name(raw_name)                # 中文名 → 字母名（豆包不认中文）
    try:
        _quota_guard(int(request.headers.get("content-length") or 0))
    except HTTPException:
        raise
    except Exception:
        pass
    folder = _UP(name)
    dest = folder / f"{time.strftime('%Y%m%d_%H%M%S')}_{name}"
    if dest.exists():                            # 同一秒重名：加随机后缀，绝不覆盖
        dest = folder / f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}_{name}"
    size = 0
    try:
        with open(dest, "wb") as out:
            async for chunk in request.stream():
                out.write(chunk)
                size += len(chunk)
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(500, f"写入失败: {e}")
    if size == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "上传内容为空")
    _QUOTA_CACHE.clear()      # 空间变了，下次重新算
    # 音画时长对齐（2026-12-08）：视频/音频上传即用本地 ffprobe 读真实时长，
    # 零 API 费用；前端据此控制文案字数与配音时长，避免声音拖到画面外。
    dur_s = 0.0
    if dest.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
                               ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"):
        try:
            dur_s = round(DAPI.media_duration_s(dest), 2)
        except Exception:
            dur_s = 0.0
    return {"ok": True, "path": str(dest), "name": name, "orig_name": raw_name,
            "renamed": bool(name != raw_name), "size": size, "duration_s": dur_s}


@app.get("/ctl/uploads")
def uploads():
    """已上传素材列表：视频/音频在 mp4 根，图片在 image 根，合并返回。"""
    out = []
    seen = set()
    for folder in _UP_DIRS():
        try:
            files = list(folder.iterdir())
        except Exception:
            continue
        for f in files:
            if not f.is_file() or f.suffix.lower() not in ALLOWED_EXT:
                continue
            if f.name in seen:
                continue
            seen.add(f.name)
            try:
                st = f.stat()
            except OSError:
                continue
            out.append({"path": str(f), "name": f.name, "size": st.st_size,
                        "mtime": st.st_mtime,
                        "kind": "image" if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp") else "video"})
    out.sort(key=lambda x: -x["mtime"])
    return out


# ==================== Backlot 反向代理 ====================

def _proxy(url_path: str, method: str = "GET", *, stream: bool = True, params=None, extra_headers=None):
    upstream = BACKLOT + url_path
    headers = dict(BACKLOT_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    try:
        r = requests.request(method, upstream, headers=headers,
                             params=params, stream=stream, timeout=(5, 300), allow_redirects=False)
    except requests.RequestException as e:
        raise HTTPException(502, f"Backlot 不可达: {e}")
    hdrs = {}
    for k, v in r.headers.items():
        if k.lower() in ("content-encoding", "transfer-encoding", "connection"):
            continue
        hdrs[k] = v
    return r.status_code, hdrs, r


def _stream_response(r, status, hdrs, media_type, chunk_size=64 * 1024):
    def gen():
        try:
            for chunk in r.iter_content(chunk_size=chunk_size):
                if chunk:
                    yield chunk
        finally:
            r.close()
    return StreamingResponse(gen(), status_code=status, media_type=media_type, headers=hdrs)


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy_api(path: str, request: Request):
    qp = dict(request.query_params)
    full = "/api/" + path
    status, hdrs, r = _proxy(full, params=qp)
    if path.endswith("/events"):
        return _stream_response(r, status, hdrs, "text/event-stream", 1024)
    return _stream_response(r, status, hdrs, r.headers.get("content-type", "application/json"))


@app.api_route("/thumb/{path:path}", methods=["GET"])
async def proxy_thumb(path: str, request: Request):
    status, hdrs, r = _proxy("/thumb/" + path, params=dict(request.query_params))
    return _stream_response(r, status, hdrs, r.headers.get("content-type", "image/jpeg"))


@app.api_route("/media/{path:path}", methods=["GET", "HEAD"])
async def proxy_media(path: str, request: Request):
    rng = request.headers.get("range")
    extra = {"Range": rng} if rng else None
    status, hdrs, r = _proxy("/media/" + path, params=dict(request.query_params), extra_headers=extra)
    if rng:
        cr = r.headers.get("Content-Range")
        if cr:
            hdrs["Content-Range"] = cr
        hdrs["Accept-Ranges"] = "bytes"
    return _stream_response(r, status, hdrs,
                            r.headers.get("content-type", "application/octet-stream"), 256 * 1024)


@app.api_route("/p/{path:path}", methods=["GET"])
async def proxy_board(path: str, request: Request):
    status, hdrs, r = _proxy("/p/" + path, params=dict(request.query_params))
    return Response(content=r.content, status_code=status,
                    media_type=r.headers.get("content-type", "text/html"), headers=hdrs)


@app.api_route("/ui/{path:path}", methods=["GET"])
async def proxy_ui(path: str, request: Request):
    status, hdrs, r = _proxy("/ui/" + path, params=dict(request.query_params))
    return Response(content=r.content, status_code=status,
                    media_type=r.headers.get("content-type"), headers=hdrs)


# ==================== 全自动深度混剪（素材分析 → 编排 → 渲染 → 校验）====================
# 引擎在 montage_engine.py：拆镜头/质量打分/节拍/响度/多轨时间线/转场/ASS 字幕/Logo/多版本。
# 这里只做「前端友好」的包装：素材解析、LLM 接口、逐句 TTS 对齐、任务进度。

import re as _re2
import shutil as _shutil2

try:
    import montage_engine as ME
except Exception as _me_err:      # 缺文件时给明确提示，不影响其他功能
    ME = None
    print("[deep-mix] montage_engine 导入失败:", _me_err)

re, shutil = _re2, _shutil2

def _deep_dir(sub=""):
    """深度混剪的输出目录：**当前用户自己的 outputs**。

    以前写全局 capability_outputs，所有账号的成片混在一个目录里（串台，
    而且用户在自己的「我的作品」里看不到）。现在按人分开。
    """
    try:
        import user_ctx as U
        d = U.out_dir("video")
    except Exception:
        d = PROJECT_DIR / "capability_outputs"
    if sub:
        d = d / sub
    d.mkdir(parents=True, exist_ok=True)
    return d


def _deep_resolve(name: str):
    """文件名 → uploads 里的真实路径（兼容 %Y%m%d_%H%M%S_ 前缀）。"""
    base = Path(str(name or "")).name
    if not base:
        return None
    found = _FIND_UP(base)      # 只查当前用户自己的上传目录，不会跨账号
    return found


_VISION_MEM = {}          # 内存缓存：key -> 描述文本
_VISION_CACHE_FILE = None  # 落盘缓存路径（懒加载）

def _vision_cache_key(path, n):
    """素材路径 + 修改时间 + 抽帧数 作为缓存键：素材一变自动失效，绝不串台。"""
    try:
        p = Path(path)
        mt = int(p.stat().st_mtime_ns) if p.exists() else 0
        return f"{str(p.resolve())}|{mt}|{n}"
    except Exception:
        return f"{path}|{n}"

def _vision_cache_load():
    global _VISION_CACHE_FILE, _VISION_MEM
    if _VISION_CACHE_FILE is None:
        _VISION_CACHE_FILE = PROJECT_DIR / "vision_cache.json"
        if _VISION_MEM is None:
            _VISION_MEM = {}
        try:
            if _VISION_CACHE_FILE.exists():
                import json as _j
                _VISION_MEM.update(_j.loads(_VISION_CACHE_FILE.read_text(encoding="utf-8")) or {})
        except Exception:
            pass
    return _VISION_MEM

def _vision_cache_save(key, text):
    try:
        c = _vision_cache_load()
        c[key] = text
        import json as _j
        _VISION_CACHE_FILE.write_text(_j.dumps(c, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

def _deep_vision(path, n=3):
    """画面识别：抽 n 帧 → 豆包视觉模型写一句话。带缓存：同一素材只调一次大模型。
    素材体检与一键混剪共用缓存，避免重复提交视觉模型浪费算力。"""
    key = _vision_cache_key(path, n)
    cached = _vision_cache_load().get(key)
    if cached:
        return cached
    try:
        frames = _video_frames(path, n)
        if not frames:
            return ""
        spec = ("你是短视频素材分析员。看这些帧，用一句中文说清：主体是什么、展示了什么卖点或动作、"
                "画面适合放在视频的哪个位置（开头钩子/中间演示/结尾）。不要形容词堆砌。")
        r = LLM.text(spec, images=frames)
        for f in frames:
            try:
                Path(f).unlink()
            except Exception:
                pass
        if r.get("ok"):
            text = (r.get("text") or "").strip()[:200]
            if text:
                _vision_cache_save(key, text)   # 只缓存成功结果，失败下次可重试
            return text
    except Exception:
        pass
    return ""


def _deep_llm(prompt):
    """统一大模型入口（DeepSeek/豆包），失败返回空串由引擎走规则兜底。"""
    try:
        t, _ = _ai_text(prompt)
        return t or ""
    except Exception:
        return ""


def _deep_voice_spec(lang, voice_type):
    """语种 → (音色, language 参数)。中文用用户选的音色；外语必须用官方对应语种音色。"""
    lang = (lang or "zh").strip()
    if lang == "zh":
        return (voice_type or "zh_female_vv_uranus_bigtts"), None
    spec = getattr(CNS, "DOUBAO_LANG_VOICE", {}).get(lang)
    if not spec:
        return None, None
    return spec["voice_type"], spec["language"]


def _deep_tts_clips(plan, voice_type, lang, workdir, log=None):
    """逐句配音 + 与镜头严格对齐：每句补静音到该镜头时长后拼接。
    这样字幕按镜头时间轴走，配音也正好落在同一区间，不会出现"声画错位"。"""
    clips = plan.get("clips") or []
    vt, lp = _deep_voice_spec(lang, voice_type)
    if not vt:
        return None, "该语种没有可用音色"
    segs = {}
    for i, c in enumerate(clips):
        txt = (c.get("voice") or "").strip()
        if not txt:
            continue
        r = LLM.tts(txt[:300], voice_type=vt, lang=lang, speed=1.0, lang_param=lp)
        if r.get("ok"):
            segs[i] = r["data"]["output"]
        elif log:
            log(f"第 {i+1} 句配音失败：{str(r.get('error'))[:80]}")
    if not segs:
        return None, "所有句子配音都失败（检查豆包语音 Key）"
    parts = []
    for i, c in enumerate(clips):
        d = max(0.5, float(c.get("dur") or 1.0))
        out = workdir / f"vo_{i:03d}.m4a"
        if i in segs:
            a = [ME.ffmpeg_bin(), "-y", "-hide_banner", "-nostats", "-i", str(segs[i]),
                 "-af", f"apad=pad_dur={d:.2f},aresample=48000", "-t", f"{d:.2f}",
                 "-ac", "2", "-c:a", "aac", str(out)]
        else:
            a = [ME.ffmpeg_bin(), "-y", "-hide_banner", "-nostats", "-f", "lavfi",
                 "-t", f"{d:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                 "-c:a", "aac", str(out)]
        rc, so, se = ME._run(a, timeout=180)
        if rc != 0:
            if log:
                log(f"第 {i+1} 段音频对齐失败：{se[-100:]}")
            continue
        parts.append(out)
    if not parts:
        return None, "音频对齐失败"
    if len(parts) == 1:
        shutil.copyfile(parts[0], workdir / "voice_all.m4a")
        return str(workdir / "voice_all.m4a"), ""
    lst = workdir / "vo_list.txt"
    lst.write_text("\n".join(f"file '{p.name}'" for p in parts), encoding="utf-8")
    out = workdir / "voice_all.m4a"
    rc, so, se = ME._run([ME.ffmpeg_bin(), "-y", "-hide_banner", "-nostats", "-f", "concat",
                          "-safe", "0", "-i", lst.name, "-c:a", "aac", "-ar", "48000",
                          "-ac", "2", str(out)], timeout=600, cwd=str(workdir))
    if rc != 0 or not out.exists():
        return None, "配音拼接失败：" + se[-150:]
    return str(out), ""


class DeepAutoBody(BaseModel):
    names: list = []              # uploads 里的素材文件名（视频/图片混合）
    brief: str = ""               # 文案/口播词（留空=AI 按素材自动写）
    duration: int = 15            # 目标时长（秒）
    lang: str = "zh"              # 配音与字幕语言
    size: str = "1080x1920"       # 输出画幅
    voice_type: str = "zh_female_vv_uranus_bigtts"
    voiceover: bool = True        # 是否生成口播配音
    bgm_name: str = ""            # BGM 文件名（upload 里的音频）
    logo_name: str = ""           # Logo 图片文件名
    subtitle: bool = True
    subtitle_size: int = 46
    variants: int = 1             # 生成几个版本（1-4）
    quality: str = "balanced"     # fast / balanced / high
    use_vision: bool = True       # 是否用视觉模型识别画面
    use_llm: bool = True          # 是否用大模型编排（False=纯规则）


def _deep_auto_impl(body: DeepAutoBody, progress, log):
    """全自动链路：分析 → 文案 → 编排 → 配音对齐 → 渲染 → 校验。"""
    paths = [p for p in (_deep_resolve(n) for n in body.names) if p]
    if not paths:
        return {"ok": False, "error": "没有可用素材（请先上传视频或图片）"}
    size = [int(x) for x in str(body.size or "1080x1920").lower().split("x")][:2] or [1080, 1920]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    workdir = _deep_dir("_deep_work") / f"job_{stamp}"
    workdir.mkdir(parents=True, exist_ok=True)

    # ---- 1. 素材分析（拆镜头 + 质量打分 + 画面识别 + 音频节拍）----
    progress("分析素材", 4, f"{len(paths)} 个素材")
    vis = (lambda p, n: _deep_vision(p, n)) if body.use_vision else None
    analysis = ME.analyze_all(
        [str(p) for p in paths], deep=True, llm_vision=vis,
        progress=lambda i, n, nm: progress("分析素材", 4 + int(26 * i / max(1, n)), nm))
    sm = analysis.get("summary") or {}
    log(f"素材 {sm.get('count',0)} 个 · 有效镜头 {sm.get('shots',0)} 个 · 平均质量 {sm.get('avg_quality',0)} 分")
    if not sm.get("shots"):
        return {"ok": False, "error": "素材里没检测到可用镜头（可能全是黑帧/损坏）"}

    # ---- 2. 文案（没给就让模型按素材写；给了就做风控）----
    brief = (body.brief or "").strip()
    if not brief:
        progress("生成文案", 32, "按素材内容写口播")
        desc = "；".join([a.get("desc") or "" for a in analysis["assets"] if a.get("desc")])[:600]
        brief = _deep_llm(
            f"你是短视频编导。素材画面：{desc or '（无画面描述）'}。请写一段 {body.duration} 秒的"
            f"短视频口播文案（{'中文' if body.lang=='zh' else body.lang}），要求：开头 3 秒抓人，"
            f"中间讲清卖点，结尾一句行动号召；每句 8-22 字，共 6-10 句；只输出文案本身。")
        brief = re.sub(r"^```.*|```$", "", brief, flags=re.S).strip()
    risk = ME.risk_check(brief)
    if risk["hits"]:
        log("内容风控提示：" + "、".join(f"{h['type']}:{h['word']}" for h in risk["hits"][:4]))

    # ---- 3. 编排（LLM 分镜 + 台词配镜头 + 时长分配 + 卡点）----
    progress("智能编排", 36, "生成时间线")
    plan = ME.plan_with_llm(analysis, brief, body.duration, size, body.lang,
                            llm=_deep_llm if body.use_llm else None)
    if not plan.get("clips"):
        return {"ok": False, "error": plan.get("error") or "编排失败，没有生成镜头"}
    # 卡点：素材里有音乐/节拍就对齐（0.35 秒容差内才调，不破坏节奏）
    beats = next((a["audio"].get("beats") for a in analysis["assets"]
                  if (a.get("audio") or {}).get("beats")), [])
    if beats:
        ME.snap_to_beats(plan["clips"], beats)
        plan["duration"] = round(sum(c["dur"] for c in plan["clips"]), 2)
        log(f"卡点对齐：{len(beats)} 个节拍点")
    plans = ME.variants(plan, max(1, min(4, int(body.variants or 1))))
    log(f"编排完成（{plan.get('source')}）：{len(plan['clips'])} 个镜头 · "
        f"{plan.get('duration')} 秒 · {len(plans)} 个版本")

    bgm = _deep_resolve(body.bgm_name) if body.bgm_name else None
    logo = _deep_resolve(body.logo_name) if body.logo_name else None
    results, artifacts = [], []
    for vi, pl in enumerate(plans):
        base_pct = 40 + int(55 * vi / max(1, len(plans)))
        span = int(55 / max(1, len(plans)))
        voice_path = None
        if body.voiceover:
            progress("配音对齐", base_pct, f"版本{vi+1} 逐句合成")
            voice_path, verr = _deep_tts_clips(pl, body.voice_type, body.lang, workdir, log)
            if verr:
                log("配音跳过：" + verr)
        out = _deep_dir() / f"deep_mix_{stamp}_v{vi+1}.mp4"
        progress("渲染成片", base_pct + 4, f"版本{vi+1} 渲染中")
        r = ME.render_timeline(
            pl, out, voice_path=voice_path,
            bgm_path=str(bgm) if bgm else None,
            logo_path=str(logo) if logo else None,
            subtitle=body.subtitle, subtitle_size=body.subtitle_size,
            lang=body.lang, quality=body.quality,
            progress=lambda ph, pc, nt="": progress("渲染成片", base_pct + 4 + int((span - 6) * pc / 100), f"版本{vi+1} · {ph}"),
            workdir=workdir)
        if r.get("ok"):
            artifacts.append(r["output"])
            results.append({"version": vi + 1, "title": pl.get("title"),
                            "output": r["output"], "duration": r["duration"],
                            "verify": r.get("verify", {}), "warnings": r.get("warnings", [])})
        else:
            results.append({"version": vi + 1, "error": r.get("error")})
            log(f"版本{vi+1} 渲染失败：{str(r.get('error'))[:120]}")
    try:
        shutil.rmtree(workdir, ignore_errors=True)
    except Exception:
        pass
    if not artifacts:
        return {"ok": False, "error": "全部版本渲染失败：" + str(results[:1]), "results": results}
    return {"ok": True, "output": artifacts[0], "artifacts": artifacts, "results": results,
            "plan": plan, "plans": plans, "analysis": analysis, "brief": brief,
            "risk": risk, "source": plan.get("source"),
            "summary": {"clips": len(plan["clips"]), "duration": plan.get("duration"),
                        "versions": len(artifacts), "avg_quality": sm.get("avg_quality"),
                        "bpm": sm.get("bpm", 0)}}


@app.get("/ctl/tts/diag")
def tts_diag():
    """配音自检：逐个试豆包资源名，明确指出 403 resource not granted 到底缺什么。"""
    try:
        return CNS.doubao_tts_diag()
    except Exception as e:
        return {"ok": False, "error": f"自检失败: {e}"}


@app.get("/ctl/voices/all")
def voices_all(refresh: int = 0, no_clone: int = 0):
    """全部可用配音员：内置 2.0 音色 + 账号实时拉到的音色 + 多语种音色 + 已克隆声音。
    refresh=1 强制重新拉取（页面上的「刷新音色」按钮）。
    no_clone=1 只返回大模型音色、完全不读取克隆声音（智能混剪页用，界面也无克隆入口）。"""
    try:
        d = CNS.doubao_voices(refresh=bool(refresh))
    except Exception as e:
        return {"ok": False, "error": f"读取音色失败: {e}"}
    data = dict(d.get("data") or {})
    clone = []
    if no_clone:
        data["clones"] = []
        data["clone_count"] = 0
        data["count"] = len(data.get("voices") or []) + len(data.get("lang_voices") or [])
        return {"ok": True, **data}
    try:
        import workbench_api as WB
        for it in (WB.voice_cloned() or []):
            vt = it.get("voice_type") or it.get("id") or ""
            if vt:
                clone.append({"voice_type": vt, "name": it.get("name") or vt,
                              "gender": "", "style": "我的克隆声音", "lang": "clone",
                              "clone": True, "language": it.get("language") or ""})
    except Exception:
        pass
    # 账号级音色列表里通常也带着这些克隆音色 —— 以本地记录为准，避免同一个声音出现两条
    clone_ids = {c["voice_type"] for c in clone}
    if clone_ids:
        for _k in ("voices", "lang_voices"):
            if isinstance(data.get(_k), list):
                data[_k] = [v for v in data[_k] if v.get("voice_type") not in clone_ids]
    data["clones"] = clone
    # 用户要求（2026-12-08）：把自己的复刻音也放进「模型配音员」下拉里，命名「站长声音」，
    # 这样不用切到「克隆我的声音」tab 也能直接选到自己的声音。
    # 标记 clone=True，前端/后端仍按克隆音走（绝不换成系统配音员）。
    try:
        if isinstance(data.get("voices"), list):
            for _i, _c in enumerate(clone):
                if any(v.get("voice_type") == _c["voice_type"] for v in data["voices"]):
                    continue
                data["voices"].insert(0 if _i == 0 else len(data["voices"]), {
                    "voice_type": _c["voice_type"],
                    "name": "站长声音" if _i == 0 else (_c.get("name") or _c["voice_type"]),
                    "gender": "男",
                    "style": "我的克隆声音",
                    "lang": _c.get("language") or "zh",
                    "clone": True})
    except Exception:
        pass
    # count 统计口径：voices 里已经包含注入的克隆音，不再额外加 len(clone)
    data["count"] = len(data.get("voices") or []) + len(data.get("lang_voices") or [])
    data["clone_count"] = len(clone)
    return {"ok": True, **data}


@app.get("/ctl/deep/env")
def deep_env():
    """引擎自检：ffmpeg 是否可用、关键滤镜支持情况（前端第一步就调它）。"""
    import montage_engine as _me
    info = _me.ffmpeg_ready()
    return {"ok": info.get("ok", False), "engine": "montage_engine",
            "ffmpeg": info, "hint": ("" if info.get("ok") else
            "服务器未装 ffmpeg：宝塔终端执行 yum install -y ffmpeg 或 apt install -y ffmpeg")}


@app.post("/ctl/deep/analyze")
def deep_analyze(body: dict):
    """素材体检：拆镜头、质量打分、画面识别、节拍（同步，几秒到几十秒）。"""
    import montage_engine as _me
    names = body.get("names") or []
    paths = [p for p in (_deep_resolve(n) for n in names) if p]
    if not paths:
        return {"ok": False, "error": "没有找到素材文件"}
    vis = (lambda p, n: _deep_vision(p, n)) if body.get("vision", True) else None
    res = _me.analyze_all([str(p) for p in paths], deep=bool(body.get("deep", True)), llm_vision=vis)
    return {"ok": True, **res}


@app.post("/ctl/deep/plan")
def deep_plan(body: dict):
    """只出方案不渲染（可以反复改思路，不花钱）。"""
    import montage_engine as _me
    analysis = body.get("analysis") or {}
    if not analysis.get("assets"):
        names = body.get("names") or []
        paths = [p for p in (_deep_resolve(n) for n in names) if p]
        if not paths:
            return {"ok": False, "error": "没有素材"}
        analysis = _me.analyze_all([str(p) for p in paths], deep=True)
    size = [int(x) for x in str(body.get("size") or "1080x1920").lower().split("x")][:2] or [1080, 1920]
    plan = _me.plan_with_llm(analysis, body.get("brief") or "", int(body.get("duration") or 15),
                             size, body.get("lang") or "zh",
                             llm=(_deep_llm if body.get("use_llm", True) else None))
    n = max(1, min(4, int(body.get("variants") or 1)))
    return {"ok": bool(plan.get("clips")), "plan": plan,
            "plans": _me.variants(plan, n) if plan.get("clips") else [],
            "risk": _me.risk_check(body.get("brief") or "")}


@app.post("/ctl/deep/render")
def deep_render(body: dict, request: Request = None):
    """按已确认的方案渲染（进队列，返回 job_id 后轮询进度）。"""
    import montage_engine as _me
    plan = body.get("plan") or {}
    if not plan.get("clips"):
        return {"ok": False, "error": "方案里没有镜头"}
    # 积分：真实渲染成片，按 deep_mix 扣分（提交失败自动退回）
    okc, cinfo = UAPI.charge(request, "deep_mix") if request else (True, {"free": True})
    if not okc:
        return _charge_deny(cinfo)
    try:
        size = plan.get("size") or [1080, 1920]
        stamp = time.strftime("%Y%m%d_%H%M%S")
        workdir = _deep_dir("_deep_work") / f"render_{stamp}"
        workdir.mkdir(parents=True, exist_ok=True)
        voice_path = None
        if body.get("voice_type") and body.get("voiceover", True):
            voice_path, verr = _deep_tts_clips(plan, body["voice_type"], plan.get("subtitle_lang") or "zh",
                                               workdir, lambda m: None)
        bgm = _deep_resolve(body.get("bgm_name")) if body.get("bgm_name") else None
        logo = _deep_resolve(body.get("logo_name")) if body.get("logo_name") else None
        out = _deep_dir() / f"deep_mix_{stamp}.mp4"

        def job(progress, log):
            r = _me.render_timeline(plan, out, voice_path=voice_path,
                                    bgm_path=str(bgm) if bgm else None,
                                    logo_path=str(logo) if logo else None,
                                    subtitle=bool(body.get("subtitle", True)),
                                    subtitle_size=int(body.get("subtitle_size") or 46),
                                    lang=plan.get("subtitle_lang") or "zh",
                                    quality=body.get("quality") or "balanced",
                                    progress=progress, workdir=workdir)
            shutil.rmtree(workdir, ignore_errors=True)
            return r

        jid = _me.QUEUE.submit("render", {"plan": plan, "size": size}, job)
    except Exception:
        _charge_refund(cinfo, None, "智能成片·渲染提交失败")
        raise
    return {"ok": True, "job_id": jid}


@app.post("/ctl/deep/auto")
def deep_auto(body: DeepAutoBody, request: Request = None):
    """一键全自动：分析→文案→编排→配音→渲染→校验，全部在队列里跑，进度可查。"""
    import montage_engine as _me
    if not body.names:
        return {"ok": False, "error": "请先上传素材"}
    if WORKBENCH_LOCK.exists():
        return {"ok": False, "locked": True, "error": "系统已锁定"}
    # 积分：一键全自动真实消耗算力，按 deep_mix 扣分（提交失败自动退回）
    okc, cinfo = UAPI.charge(request, "deep_mix") if request else (True, {"free": True})
    if not okc:
        return _charge_deny(cinfo)
    try:
        def job(progress, log):
            return _deep_auto_impl(body, progress, log)

        jid = _me.QUEUE.submit("auto", body.dict(), job)
    except Exception:
        _charge_refund(cinfo, None, "智能成片·全自动提交失败")
        raise
    return {"ok": True, "job_id": jid, "queued": True}


@app.get("/ctl/deep/job/{jid}")
def deep_job(jid: str):
    import montage_engine as _me
    j = _me.QUEUE.get(jid)
    if not j:
        return {"ok": False, "error": "任务不存在（服务可能重启过）"}
    if not _can_see(j):
        return {"ok": False, "error": "无权查看该任务"}
    out = {k: v for k, v in j.items() if k not in ("payload", "phone")}
    return {"ok": True, **out}


@app.get("/ctl/deep/jobs")
def deep_jobs():
    import montage_engine as _me
    return {"ok": True, "jobs": [{k: v for k, v in j.items() if k not in ("payload", "phone")}
                                 for j in _me.QUEUE.list(200) if _can_see(j)][:10]}


@app.post("/ctl/deep/cancel/{jid}")
def deep_cancel(jid: str):
    import montage_engine as _me
    j = _me.QUEUE.get(jid)
    if j and not _can_see(j):
        return {"ok": False, "error": "无权操作该任务"}
    return {"ok": _me.QUEUE.cancel(jid)}


# 启动后台把系统自带 BGM 渲染好（13 首约 3 秒），用户点开曲库时直接是缓存，不卡
try:
    threading.Thread(target=BGM.warm_up, daemon=True).start()
except Exception:
    pass


# 抠图模型预热（2026-12-08）：rembg 首次加载模型要 2-3 秒。
# 模块加载时就在后台线程里先加载好，客户第一次点抠图直接是热的（1-2 秒出图）。
# 放在模块级而不是 startup 事件，避免不同 FastAPI 版本的 on_event 差异把服务拖挂。
def _warmup_matting():
    try:
        import direct_api as _D
        _D._rembg_session()
        print("[warmup] 抠图引擎就绪：", _D._REMBG_STATE.get("model"))
    except Exception as e:
        print("[warmup] 抠图引擎未就绪（不影响其它功能）：", str(e)[:160])


try:
    threading.Thread(target=_warmup_matting, daemon=True, name="warmup-matting").start()
except Exception:
    pass


# 全站素材 7 天自动清理（2026-12-08 用户要求）：
# 每小时扫一遍所有账号目录，超过 7 天的上传素材和生成作品真删；
# 刚生成 10 分钟内的文件（可能正在被任务使用）不碰。
def _purge_loop():
    time.sleep(30)          # 启动后缓 30 秒再跑首轮，别和启动抢 IO
    while True:
        try:
            n = WB.cleanup_all_users()
            if n:
                print("[purge] 已清理 7 天前素材", len(n), "个")
        except Exception as e:
            print("[purge] 清理失败：", str(e)[:140])
        time.sleep(3600)


try:
    threading.Thread(target=_purge_loop, daemon=True, name="purge-7d").start()
except Exception:
    pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=4890, log_level="warning")
