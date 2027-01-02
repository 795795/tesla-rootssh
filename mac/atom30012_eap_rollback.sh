#!/bin/sh
# Atom 300.12 EAP 实验路径：Mac 侧回滚入口（经反向 SSH 隧道 127.0.0.1:2200）。
#
# 默认执行回滚：
#   1) 停 /tmp/eap-keepalive.pid 指向的 keepalive；删除 pid 文件
#   2) 按 /home/thirdparty/eap-patch/original.properties 用 sdv 还原原值
#   3) 移除 /home/tesla/fixip.sh 里的 EAP keepalive 钩子
#   4) 写 disabled 哨兵，清掉 .vapi.* 退避状态
#   5) 卸掉 libQtCarUtils 的 Atom guard bind-mount、恢复 xpin、删独立副本
#   6) 重启 qtcar / qtcar-vehicle；清 /home/tesla/.trs_state.json 的 eap 标记
#
# 用法：
#   ./atom30012_eap_rollback.sh              # 回滚
#   ./atom30012_eap_rollback.sh --status     # 只读查看当前状态
#   ./atom30012_eap_rollback.sh --guard-only-revert  # 撤销 guard-only 测试
#
# 注意：需要 ① 页服务运行、隧道 2200 已连通；不依赖图形界面。
set -u
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
elif [ -x "$HERE/.venv/bin/python" ]; then
  PY="$HERE/.venv/bin/python"          # 源码仓库里由 build.sh 的依赖环境提供
else
  PY="/usr/bin/python3"                # 安装后的 RootSSH.app 使用系统 Python + _vendor
fi
if [ -d "$HERE/_vendor" ]; then
  PYTHONPATH="$HERE/_vendor${PYTHONPATH:+:$PYTHONPATH}"
  export PYTHONPATH
fi

case "${1:-}" in
  ""|--revert|revert)
    exec "$PY" "$HERE/eap_mod.py" --revert
    ;;
  --status|status)
    exec "$PY" "$HERE/eap_mod.py" --status
    ;;
  --guard-only-revert|guard-only-revert)
    exec "$PY" "$HERE/eap_mod.py" --guard-only-revert
    ;;
  -h|--help|help)
    sed -n '1,30p' "$0"
    ;;
  *)
    echo "用法: $0 [--status|--revert]" >&2
    exit 2
    ;;
esac
