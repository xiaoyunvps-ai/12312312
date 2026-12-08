#!/bin/bash
# ============================================================
# 真人视频口播工作台 —— 总开关
# 放在 /www/OpenMontage/ 下使用：
#   关闭（别人打开网站只看到提示文字，功能全部不可用）：
#     bash switch.sh off
#     bash switch.sh off 系统维护中，进货请联系微信15319913892
#   开启（恢复正常使用）：
#     bash switch.sh on
#   查看当前状态：
#     bash switch.sh status
# 说明：
#   - 即时生效，无需重启任何服务
#   - 锁定后：网站只显示你设置的提示文字；
#     所有消耗 API 额度的接口在后端被强制拒绝（绕过网页也没用）
#   - 网页上没有任何解锁入口，只有服务器上这个脚本能开
# ============================================================
DIR="$(cd "$(dirname "$0")" && pwd)"
LOCK="$DIR/.workbench_lock"
MSG="$DIR/.workbench_lock_msg"

case "$1" in
  off)
    touch "$LOCK"
    if [ -n "$2" ]; then
      # 文字从第2个参数开始（支持带空格的长句子）
      shift
      printf '%s' "$*" > "$MSG"
      echo "已锁定。访客将只看到：$(cat "$MSG")"
    else
      echo "已锁定。访客将只看到默认提示：系统维护中，请稍后再来"
      echo "想换提示文字：bash switch.sh off 你想显示的文字"
    fi
    ;;
  on)
    rm -f "$LOCK" "$MSG"
    echo "已开启。工作台恢复正常使用。"
    ;;
  status)
    if [ -f "$LOCK" ]; then
      echo "当前状态：已锁定（关闭）"
      [ -f "$MSG" ] && echo "提示文字：$(cat "$MSG")"
    else
      echo "当前状态：开启（正常使用）"
    fi
    ;;
  *)
    echo "用法:"
    echo "  bash switch.sh off          # 关闭（默认提示：系统维护中）"
    echo "  bash switch.sh off 提示文字  # 关闭并自定义访客看到的文字"
    echo "  bash switch.sh on           # 开启"
    echo "  bash switch.sh status       # 查看状态"
    ;;
esac
