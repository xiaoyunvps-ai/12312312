#!/usr/bin/env python3
"""清理「没写注册登录之前」的旧素材（无主资源）。

背景：
  现在每个用户目录都有 owner.json 归属标记（/data/www/mp4/<手机号>/owner.json）。
  以前没有注册登录功能时上传的素材，全部落在：
    - _shared/ 目录（未登录/管理员公共区）
    - 根目录下的零散文件（老版本直接丢在 /data/www/mp4 根上）
    - 没有 owner.json 的旧目录（打标机制上线前的上传）
  这些就是「无主资源」，本脚本一次性清掉，释放磁盘。

用法（在服务器上执行）：
  cd /www/OpenMontage
  python3 clean_legacy.py          # 第一步：只扫描列出，不删任何东西
  python3 clean_legacy.py --yes    # 第二步：确认列表没问题后，真正删除

受保护（永远不会删）：
  - /data/www/mp4 根上的账号数据：users.json、credits_log.jsonl、recharge_requests.jsonl
  - 任何带 owner.json 的用户目录（现在已注册用户的全部素材）
  - 根上的 .txt / .json / .jsonl 文件（验证文件、配置记录）
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

MEDIA_EXT = {
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".ts",      # 视频
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac",             # 音频
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif",            # 图片
}
PROTECT_FILES = {"users.json", "credits_log.jsonl", "recharge_requests.jsonl"}
KEEP_EXT = {".json", ".jsonl", ".txt"}


def video_root() -> Path:
    env = (os.environ.get("WB_DATA_ROOT") or "").strip()
    return Path(env) if env else Path("/data/www/mp4")


def image_root() -> Path:
    env = (os.environ.get("WB_IMAGE_ROOT") or "").strip()
    return Path(env) if env else Path("/data/www/image")


def dir_size(p: Path) -> int:
    total = 0
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except Exception:
                pass
    except Exception:
        pass
    return total


def owned(base: Path) -> bool:
    """目录是否带有效归属标记（owner.json 且 phone 非空）。"""
    try:
        d = json.loads((base / "owner.json").read_text(encoding="utf-8"))
        return bool(str(d.get("phone") or "").strip())
    except Exception:
        return False


def scan(root: Path) -> tuple[list, list]:
    """返回 (待删目录列表, 待删散文件列表)。"""
    del_dirs: list[Path] = []
    del_files: list[Path] = []
    if not root.exists():
        return del_dirs, del_files
    for entry in sorted(root.iterdir()):
        try:
            if entry.is_dir():
                if entry.name == "_shared":
                    del_dirs.append(entry)          # 未登录公共区 = 旧素材
                elif not owned(entry):
                    del_dirs.append(entry)          # 没有 owner.json = 旧目录
                # 有 owner.json 的用户目录：一律不动
            elif entry.is_file():
                if entry.name in PROTECT_FILES:
                    continue                        # 账号数据，绝不碰
                if entry.suffix.lower() in KEEP_EXT:
                    continue                        # json/txt 记录，保留
                del_files.append(entry)             # 根上的散落素材文件
        except Exception:
            continue
    return del_dirs, del_files


def main():
    yes = "--yes" in sys.argv
    targets = [("视频/音频根", video_root()), ("图片根", image_root())]
    grand_dirs = grand_files = 0
    grand_bytes = 0
    print("=" * 62)
    print("旧素材（无主资源）清理", "【执行删除】" if yes else "【预览模式，不会删除】")
    print("=" * 62)

    for label, root in targets:
        del_dirs, del_files = scan(root)
        print(f"\n【{label}】{root}")
        if not del_dirs and not del_files:
            print("  （干净，没有可清理的无主资源）")
            continue
        for d in del_dirs:
            sz = dir_size(d)
            grand_dirs += 1
            grand_bytes += sz
            print(f"  - 目录  {d.name:<28} {sz / 1048576:10.1f} MB")
        for f in del_files:
            sz = f.stat().st_size
            grand_files += 1
            grand_bytes += sz
            print(f"  - 散文件 {f.name:<27} {sz / 1048576:10.1f} MB")

    print("\n" + "=" * 62)
    print(f"合计：{grand_dirs} 个目录，{grand_files} 个散文件，"
          f"{grand_bytes / 1048576:.1f} MB（{grand_bytes / 1073741824:.2f} GB）")
    if not yes:
        print("\n以上只是预览，还没有删除任何东西。")
        print("确认列表没问题后，执行：  python3 clean_legacy.py --yes")
        return

    if grand_dirs == 0 and grand_files == 0:
        print("没有需要删除的内容。")
        return
    n_ok = 0
    for label, root in targets:
        del_dirs, del_files = scan(root)
        for d in del_dirs:
            try:
                shutil.rmtree(d)
                n_ok += 1
            except Exception as e:
                print(f"  删除失败 {d}: {e}")
        for f in del_files:
            try:
                f.unlink()
                n_ok += 1
            except Exception as e:
                print(f"  删除失败 {f}: {e}")
    print(f"完成：已删除 {n_ok} 项。带 owner.json 的用户目录和账号数据全部未动。")


if __name__ == "__main__":
    main()
