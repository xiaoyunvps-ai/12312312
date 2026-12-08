#!/bin/bash
# ============================================================
# 抠图引擎一键安装（服务端 rembg · 免费、无次数限制）
# 用法（在服务器上执行）：
#   bash /www/OpenMontage/install_matting.sh
#   bash /www/OpenMontage/install_matting.sh /www/OpenMontage   # 指定目录
# 装完执行：pm2 restart studio
# ============================================================
set -u
OM_DIR="${1:-/www/OpenMontage}"
cd "$OM_DIR" || { echo "目录不存在: $OM_DIR"; exit 1; }

PY="$OM_DIR/.venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3 || true)"
fi
[ -n "$PY" ] || { echo "找不到 python，请确认 .venv 路径"; exit 1; }
echo "使用解释器: $PY"
"$PY" -V

MIRROR="-i https://pypi.tuna.tsinghua.edu.cn/simple"

echo ""
echo "== 0/3 备份当前依赖清单（出问题可回滚）=="
"$PY" -m pip freeze > "$OM_DIR/requirements.before_matting.txt" 2>/dev/null && \
  echo "已备份到 $OM_DIR/requirements.before_matting.txt"

echo ""
echo "== 1/3 安装 rembg + onnxruntime（约 200-300MB，3-8 分钟）=="
PYV="$("$PY" -c 'import sys;print("%d%02d"%sys.version_info[:2])' 2>/dev/null || echo 0)"
if [ "$PYV" -lt 310 ] 2>/dev/null; then
  PKG="rembg==2.0.50"
  echo "Python 版本较低（$PYV），改用兼容版 $PKG"
else
  PKG="rembg"
fi
if ! "$PY" -m pip install --no-cache-dir $MIRROR -U "$PKG" onnxruntime pillow >/tmp/mt_install.log 2>&1; then
  echo "首装失败，回退到 rembg==2.0.50 重试…"
  "$PY" -m pip install --no-cache-dir $MIRROR "rembg==2.0.50" onnxruntime pillow >/tmp/mt_install.log 2>&1
fi
tail -6 /tmp/mt_install.log
"$PY" -c "import rembg, onnxruntime; print('rembg OK / onnxruntime', onnxruntime.__version__)" || {
  echo "❌ 依赖安装失败，请把 /tmp/mt_install.log 的内容发给我"; exit 2; }

echo ""
echo "== 2/3 预下载抠图模型 u2net（176MB，仅第一次需要）=="
export U2NET_HOME="${U2NET_HOME:-$HOME/.u2net}"
mkdir -p "$U2NET_HOME"
"$PY" - <<'PYEOF'
import os, sys
home = os.environ.get("U2NET_HOME", os.path.expanduser("~/.u2net"))
try:
    from rembg import new_session
    s = new_session("u2net")
    print("模型就绪:", os.path.join(home, "u2net.onnx"))
except Exception as e:
    print("模型加载失败:", str(e)[:300])
    print("可手动下载后放到", home)
    print("  下载地址: https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx")
    print("  国内镜像: https://ghfast.top/https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx")
    sys.exit(3)
PYEOF
RC=$?

echo ""
echo "== 3/3 自检 =="
"$PY" - <<'PYEOF'
import io, time
try:
    from PIL import Image
    from rembg import new_session, remove
    s = new_session("u2net")
    img = Image.new("RGB", (512, 512), (200, 180, 160))
    t = time.time()
    out = remove(img, session=s)
    print("抠图自检通过，耗时 %.2fs，输出 %s" % (time.time() - t, out.size))
except Exception as e:
    print("自检失败:", str(e)[:300])
PYEOF

echo ""
if [ "$RC" = "0" ]; then
  echo "✅ 抠图引擎安装完成。请执行：pm2 restart studio"
else
  echo "⚠️ 依赖已装但模型未就绪，按上面提示手动放模型文件后再 pm2 restart studio"
fi
