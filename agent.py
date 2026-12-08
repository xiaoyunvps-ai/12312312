# -*- coding: utf-8 -*-
"""
agent.py —— 本地算力代理（跑在用户自己的 Windows/Mac/Linux 电脑上）。

【作用】
  云端服务器（ai.98jf.cn）把重活（智能混剪合成 / 字幕烧录）派发到这台电脑，
  用你本机的 FFmpeg 渲染：有 NVIDIA 显卡自动用显卡（NVENC），没有就用 CPU。
  服务器只负责 AI API 调用（文案/翻译/配音/口型同步），不占云端算力。

【用法】（在本地项目目录里运行一次即可，保持窗口开着）
  python agent.py --server http://ai.98jf.cn --password 你的工作台密码
  可选参数：
    --interval 15        心跳/领任务间隔秒数（默认 15）
    --jobs 2             并行渲染线程数（默认 1，显卡强可调大）

【工作流程】
  1. 登录工作台拿 Cookie（密码就是后台登录密码）
  2. 每 15 秒：心跳（上报主机名+显卡型号）→ 领任务
  3. 领到任务：从服务器 /files/ 下载素材到本地缓存 → 本机 FFmpeg 渲染
  4. 成片上传回服务器（capability_outputs，自动出现在「我的作品」）
  5. 回传结果，服务器把成片交付给网页

【安全】
  - 只允许执行白名单能力（ffmpeg_smart_montage / ffmpeg_burn_subtitles）
  - 只连 --server 指定的服务器；密码不落盘，只存在内存
"""
import argparse
import os
import sys
import json
import time
import platform
import threading
import subprocess
import shutil
from pathlib import Path

import requests

CACHE_DIR = Path(__file__).resolve().parent / "agent_cache" / "uploads"
ALLOWED_CAPS = {"ffmpeg_smart_montage", "ffmpeg_burn_subtitles"}

# 复用项目里的 direct_api（含显卡自动检测 _encoder()），必须在项目目录运行
sys.path.insert(0, str(Path(__file__).resolve().parent))
import direct_api as DAPI  # noqa: E402


def find_ffmpeg_tool(name: str, override: str = "") -> str:
    """查找 ffmpeg/ffprobe：PATH → 常见安装位置 → 用户 --ffmpeg 指定目录。
    找不到返回空（素材探测自动禁用，不影响普通渲染任务——渲染时 FFmpeg
    由环境/用户 PATH 提供）。"""
    if override:
        cand = Path(override) / name if not override.lower().endswith(".exe") else Path(override)
        if name == "ffprobe":
            cand = cand.with_name("ffprobe.exe") if cand.name == "ffmpeg.exe" else cand
        if cand.exists():
            return str(cand)
    w = shutil.which(name)
    if w:
        return w
    here = Path(__file__).resolve().parent
    for base in [here / "ffmpeg", here, Path("C:/ffmpeg/bin"),
                 Path("D:/ffmpeg/bin"), Path("D:/Desktop/ffmpeg_bin/ff/ffmpeg-9.1-essentials_build/bin"),
                 Path("C:/Program Files/ffmpeg/bin")]:
        for cand in (base / f"{name}.exe", base / name):
            if cand.exists():
                return str(cand)
    return ""


def detect_gpu() -> str:
    """探测 NVIDIA 显卡型号（用于心跳上报显示），没有就返回空。"""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[0][:100]
    except Exception:
        pass
    return ""


class Agent:
    VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
    IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}

    def __init__(self, server: str, password: str, interval: int, workers: int,
                 materials_dir: str = "", ffmpeg_dir: str = ""):
        self.server = server.rstrip("/")
        self.interval = interval
        self.workers = workers
        self.sess = requests.Session()
        self.gpu = detect_gpu()
        self.ffmpeg_path = find_ffmpeg_tool("ffmpeg", ffmpeg_dir)
        self.ffprobe_path = find_ffmpeg_tool("ffprobe", ffmpeg_dir)
        self.ffmpeg_ok = bool(self.ffmpeg_path and self.ffprobe_path)
        self.materials_dir = Path(materials_dir) if materials_dir else None
        if self.materials_dir:
            self.materials_dir.mkdir(parents=True, exist_ok=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # ---------- 本机素材库扫描（只上报清单，不传输文件内容） ----------
    def scan_materials(self, limit=60) -> list:
        """扫描素材目录：视频用 ffprobe 探测时长/分辨率。
        心跳上报清单，网页「本机直剪」勾选这些文件，全程本地渲染不上云。"""
        if not self.materials_dir or not self.ffmpeg_ok:
            return []
        try:
            files = sorted(self.materials_dir.iterdir(),
                           key=lambda p: -p.stat().st_mtime)[:limit]
        except Exception:
            return []
        out = []
        for p in files:
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            m = {"name": p.name, "size": p.stat().st_size}
            if ext in self.VIDEO_EXT:
                m["type"] = "video"
                try:
                    pr = subprocess.run(
                        [self.ffprobe_path, "-v", "error", "-show_entries",
                         "format=duration:stream=width,height",
                         "-of", "json", str(p)], capture_output=True, text=True, timeout=30)
                    j = json.loads(pr.stdout or "{}")
                    m["duration"] = round(float((j.get("format") or {}).get("duration") or 0), 1)
                    for st in j.get("streams") or []:
                        if st.get("width"):
                            m["width"], m["height"] = st["width"], st["height"]
                            break
                except Exception:
                    m["duration"] = 0
            elif ext in self.IMG_EXT:
                m["type"] = "image"
            else:
                continue
            out.append(m)
        return out

    # ---------- 登录 ----------
    def login(self, password: str) -> bool:
        r = self.sess.post(f"{self.server}/ctl/admin/auth-login",
                           json={"password": password}, timeout=30)
        j = r.json()
        ok = bool(j.get("ok") or j.get("auth"))
        print(f"[登录] {'✓ 成功' if ok else '✗ 失败：密码错误或服务器不可达'}")
        return ok

    # ---------- 心跳 + 领任务 ----------
    def heartbeat(self):
        try:
            r = self.sess.post(f"{self.server}/ctl/local-jobs/heartbeat",
                               json={"host": platform.node(), "gpu": self.gpu,
                                     "version": "1.0",
                                     "materials": self.scan_materials()}, timeout=15)
            waiting = r.json().get("jobs_waiting", 0)
            if waiting:
                print(f"[心跳] ✓ 在线，服务器有 {waiting} 个任务待领")
        except Exception as e:
            print(f"[心跳] 失败：{e}")

    def pick(self):
        try:
            r = self.sess.post(f"{self.server}/ctl/local-jobs/pick", timeout=15)
            j = r.json()
            return j.get("job") if j.get("ok") else None
        except Exception:
            return None

    # ---------- 素材定位 ----------
    def localize_params(self, params: dict) -> dict:
        """把任务参数里的素材路径落到本地：
        - local_source（本机直剪）：直接用素材库本地路径，零下载零上传
        - 普通模式：从服务器 /files/ 下载到本地缓存再渲染"""
        out = dict(params)
        if params.get("local_source"):
            md = self.materials_dir
            if not md:
                raise RuntimeError("本机直剪需要 --materials 指定素材目录")
            def local_path(p):
                cand = md / Path(p).name
                if not cand.exists():
                    raise RuntimeError(f"本机素材不存在: {cand.name}（请放到素材目录）")
                return str(cand)
            def server_fetch(p):
                name = Path(p).name
                local = CACHE_DIR / name
                if not local.exists() or local.stat().st_size == 0:
                    with self.sess.get(f"{self.server}/files/{name}", stream=True,
                                       timeout=600) as r:
                        r.raise_for_status()
                        with open(local, "wb") as w:
                            for chunk in r.iter_content(1024 * 256):
                                if chunk:
                                    w.write(chunk)
                return str(local)
            for key in ("bgm_path", "voiceover_audio"):
                # BGM/口播音频由服务端生成（如自动 TTS），本地没有 → 直接从服务器下载
                if out.get(key):
                    p = out[key]
                    try:
                        out[key] = local_path(p) if (md / Path(p).name).exists() else server_fetch(p)
                    except RuntimeError:
                        out[key] = server_fetch(p)
            for s in out.get("shots") or []:
                if isinstance(s, dict) and s.get("path"):
                    s["path"] = local_path(s["path"])
            return out
        def fetch(server_path: str) -> str:
            name = Path(server_path).name
            local = CACHE_DIR / name
            if not local.exists() or local.stat().st_size == 0:
                print(f"  ↓ 下载素材 {name}")
                with self.sess.get(f"{self.server}/files/{name}", stream=True,
                                   timeout=600) as r:
                    r.raise_for_status()
                    with open(local, "wb") as w:
                        for chunk in r.iter_content(1024 * 256):
                            if chunk:
                                w.write(chunk)
            return str(local)
        for key in ("video_path", "bgm_path", "voiceover_audio"):
            p = out.get(key)
            if p and Path(p).name:
                try:
                    out[key] = fetch(p)
                except Exception as e:
                    raise RuntimeError(f"素材下载失败 {key}: {e}")
        for s in out.get("shots") or []:
            if isinstance(s, dict) and s.get("path"):
                try:
                    s["path"] = fetch(s["path"])
                except Exception as e:
                    raise RuntimeError(f"素材下载失败: {e}")
        return out

    # ---------- 执行 + 回传 ----------
    def run_job(self, job: dict):
        jid = job["id"]
        cap = job["capability"]
        print(f"[任务 {jid}] {cap} 开始")
        if cap not in ALLOWED_CAPS:
            self.result(jid, False, error="能力不在白名单：" + cap)
            return
        try:
            params = self.localize_params(job.get("params") or {})
        except Exception as e:
            self.result(jid, False, error=str(e))
            return
        # 把 ffmpeg 所在目录注入 PATH，direct_api 的 subprocess 才能找到（尤其 Windows 未加 PATH 的机器）
        if self.ffmpeg_path:
            os.environ["PATH"] = str(Path(self.ffmpeg_path).parent) + os.pathsep + os.environ.get("PATH", "")
        r = DAPI.call(cap, params)
        if not r.get("ok"):
            print(f"[任务 {jid}] ✗ 失败：{r.get('error', '')[:200]}")
            self.result(jid, False, error=r.get("error", "本地渲染失败"))
            return
        artifacts = []
        for ap in r.get("artifacts") or []:
            ap = Path(ap)
            # 成片永久保存在本机 capability_outputs；云端回传一份临时副本仅供网页预览
            print(f"[任务 {jid}] 💾 本地成片：{ap}")
            try:
                name = self.upload(ap)
                artifacts.append(name)
                print(f"[任务 {jid}] ↑ 临时预览副本已回传 {name}")
            except Exception as e:
                self.result(jid, False, error=f"成片回传失败: {e}")
                return
        self.result(jid, True, data=r.get("data", {}), artifacts=artifacts)
        print(f"[任务 {jid}] ✅ 完成")

    def upload(self, p: Path) -> str:
        with open(p, "rb") as f:
            r = self.sess.post(f"{self.server}/ctl/local-jobs/artifact",
                               files={"file": (p.name, f)}, timeout=900)
        r.raise_for_status()
        return r.json()["name"]

    def result(self, jid: str, ok: bool, data=None, error="", artifacts=None):
        try:
            self.sess.post(f"{self.server}/ctl/local-jobs/result",
                           json={"job_id": jid, "ok": ok, "data": data or {},
                                 "error": error, "artifacts": artifacts or []},
                           timeout=30)
        except Exception as e:
            print(f"[任务 {jid}] 结果回传失败：{e}")

    # ---------- 主循环 ----------
    def loop(self):
        threads = []
        while True:
            self.heartbeat()
            job = self.pick()
            if job:
                t = threading.Thread(target=self.run_job, args=(job,), daemon=True)
                t.start()
                threads = [x for x in threads if x.is_alive()]
                while len(threads) >= self.workers:
                    threads[0].join(timeout=5)
                    threads = [x for x in threads if x.is_alive()]
            time.sleep(self.interval)


def main():
    ap = argparse.ArgumentParser(description="本地算力代理")
    ap.add_argument("--server", required=True, help="工作台地址，如 http://ai.98jf.cn")
    ap.add_argument("--password", default=os.environ.get("WORKBENCH_PASSWORD", ""),
                    help="工作台登录密码（也可用环境变量 WORKBENCH_PASSWORD）")
    ap.add_argument("--interval", type=int, default=15)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--materials", default=str(Path(__file__).resolve().parent / "local_materials"),
                    help="本机素材目录（本机直剪模式，默认 ./local_materials）")
    ap.add_argument("--ffmpeg", default="", help="ffmpeg 所在目录（未加 PATH 时指定，如 D:/Desktop/ffmpeg_bin/ff/ffmpeg-9.1-essentials_build/bin）")
    a = ap.parse_args()
    if not a.password:
        print("请用 --password 或环境变量 WORKBENCH_PASSWORD 提供登录密码")
        sys.exit(1)
    ag = Agent(a.server, a.password, a.interval, a.workers, a.materials, a.ffmpeg)
    if not ag.login(a.password):
        sys.exit(1)
    print(f"[就绪] 本机算力已接入 {a.server} ｜ 显卡：{ag.gpu or '无（用 CPU 渲染）'}")
    if ag.materials_dir:
        n = len(ag.scan_materials())
        print(f"[素材] 本机素材库：{ag.materials_dir}（{n} 个可用）——"
              f"把视频/图片放这个目录，网页就能勾选本机直剪，不上传云端")
    print("保持本窗口开着即可；关闭窗口 = 本地算力下线，云端自动接管渲染。")
    try:
        ag.loop()
    except KeyboardInterrupt:
        print("\n[退出] 本地算力已下线")


if __name__ == "__main__":
    main()
