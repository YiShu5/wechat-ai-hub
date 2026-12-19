#!/bin/zsh
# 微信协作台：本机服务 + 常驻代发，都跑在这个终端窗口里。
# 沿用「终端」已有的辅助功能、屏幕录制权限，不需要另外授权。
# 关闭本窗口或按 Ctrl+C 即同时停止代发和服务。
cd "${0:A:h}/../.." || exit 1
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
mkdir -p tickets

if curl -s -m 2 -o /dev/null http://127.0.0.1:8000/; then
  echo "本机服务已在运行：http://127.0.0.1:8000"
else
  echo "启动本机服务（日志：tickets/server.log）……"
  uv run --locked python -m src.server >> tickets/server.log 2>&1 &
  SERVER_PID=$!
  trap 'kill $SERVER_PID 2>/dev/null' EXIT
  for _ in {1..40}; do
    curl -s -m 1 -o /dev/null http://127.0.0.1:8000/ && break
    sleep 0.5
  done
  echo "本机服务：http://127.0.0.1:8000"
fi

echo "启动常驻代发。有工单时会在你停手 5 秒后切到微信代发，再切回原应用。"
uv run --locked python -m src.rpa --layout tickets/layout.json --any-contact --execute --watch
