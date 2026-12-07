#!/bin/bash
# Muse Hub — macOS 本地启动脚本
# 用法:
#   ./start.sh          启动服务（默认 127.0.0.1:18620）
#   ./start.sh status   查看运行状态与密钥
#   ./start.sh restart  重启服务
#   ./start.sh stop     停止服务
set -u
cd "$(dirname "$0")"

sed_inplace() {
  if [ "$(uname -s)" = "Darwin" ]; then
    sed -i '' "$@"
  else
    sed -i "$@"
  fi
}

read_env_val() {
  local key="$1"
  grep -E "^${key}=" .env 2>/dev/null | head -1 | cut -d= -f2- | sed -e 's/[[:space:]]*#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e "s/^['\"]//" -e "s/['\"]$//"
}

if [ ! -f .env ]; then
  cp .env.example .env
  sed_inplace 's/^MUSE2API_HOST=.*/MUSE2API_HOST=127.0.0.1/' .env 2>/dev/null || true
  sed_inplace 's/^MUSE2API_PORT=.*/MUSE2API_PORT=18620/' .env 2>/dev/null || true
  sed_inplace 's/^MUSE2API_CDP_PORT=.*/MUSE2API_CDP_PORT=19220/' .env 2>/dev/null || true
fi

HOST=$(read_env_val MUSE2API_HOST)
HOST=${HOST:-127.0.0.1}
PORT=$(read_env_val MUSE2API_PORT)
PORT=${PORT:-18620}

read_key() {
  read_env_val MUSE2API_KEY
}

port_pids() {
  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null
  elif command -v ss >/dev/null 2>&1; then
    ss -tlnp "sport = :$PORT" 2>/dev/null | sed -n 's/.*pid=\([0-9]*\).*/\1/p' | sort -u
  elif command -v fuser >/dev/null 2>&1; then
    fuser "${PORT}/tcp" 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+$'
  fi
}

port_pid() {
  port_pids | head -1
}

stop_server() {
  local pids
  pids=$(port_pids)
  if [ -n "$pids" ]; then
    echo "正在停止旧进程 (PID: $pids)…"
    kill $pids 2>/dev/null
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      [ -z "$(port_pid)" ] && break
      sleep 0.5
    done
    pids=$(port_pids)
    if [ -n "$pids" ]; then
      kill -9 $pids 2>/dev/null
      sleep 1
    fi
    echo "已停止。"
  fi
}

show_info() {
  local key
  key=$(read_key)
  echo ""
  echo "  ┌─────────────────────────────────────────────────┐"
  echo "  │  Muse Hub 已启动                                │"
  echo "  └─────────────────────────────────────────────────┘"
  echo "   管理面板:  http://127.0.0.1:${PORT}/admin"
  echo "   OpenAI Base: http://127.0.0.1:${PORT}/v1"
  echo "   管理密钥:  ${key:-（见 .env）}"
  echo ""
  echo "   停止服务:  ./start.sh stop"
  echo "   重启服务:  ./start.sh restart"
  echo ""
}

case "${1:-start}" in
  stop)
    stop_server
    exit 0
    ;;
  status)
    PID=$(port_pid)
    if [ -n "$PID" ]; then
      echo "运行中 (PID $PID)"
      echo "面板: http://127.0.0.1:${PORT}/admin"
      echo "密钥: $(read_key)"
      curl -s --max-time 3 "http://127.0.0.1:${PORT}/healthz" && echo ""
    else
      echo "未运行"
    fi
    exit 0
    ;;
  restart)
    stop_server
    ;;
  lan)
    sed_inplace 's/^MUSE2API_HOST=.*/MUSE2API_HOST=0.0.0.0/' .env 2>/dev/null || echo "MUSE2API_HOST=0.0.0.0" >> .env
    HOST="0.0.0.0"
    stop_server
    ;;
  local)
    sed_inplace 's/^MUSE2API_HOST=.*/MUSE2API_HOST=127.0.0.1/' .env 2>/dev/null || echo "MUSE2API_HOST=127.0.0.1" >> .env
    HOST="127.0.0.1"
    stop_server
    ;;
  start)
    PID=$(port_pid)
    if [ -n "$PID" ]; then
      if ps -p "$PID" -o command= 2>/dev/null | grep -q "uvicorn app:app"; then
        echo "Muse Hub 已在运行 (PID $PID)"
        show_info
        exit 0
      else
        echo "端口 $PORT 已被其他进程占用 (PID $PID)"
        exit 1
      fi
    fi
    ;;
  *)
    echo "用法: ./start.sh [start|stop|restart|status]"
    exit 1
    ;;
esac

if [ ! -d .venv ]; then
  echo "首次运行：正在创建 Python 虚拟环境…"
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 .venv
    uv pip install --python .venv/bin/python -r requirements.txt
  else
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
  fi
fi

mkdir -p data
# 清理可能从临时终端/代理壳继承的临时证书与代理变量，防止后台守护进程脱离原壳后出现 ProxyError / TLS 失败
unset REQUESTS_CA_BUNDLE CURL_CA_BUNDLE SSL_CERT_FILE
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy

# 使用 start_new_session=True 彻底脱离当前终端/父进程组，防止父壳退出或任务重启时误杀后台服务
.venv/bin/python -c '
import os, subprocess, sys
log_path = os.path.join(os.getcwd(), "server.log")
log_fp = open(log_path, "ab", buffering=0)
subprocess.Popen(
    [
        sys.executable, "-m", "uvicorn", "app:app",
        "--host", sys.argv[1],
        "--port", sys.argv[2],
        "--timeout-keep-alive", "75",
    ],
    stdin=subprocess.DEVNULL,
    stdout=log_fp,
    stderr=subprocess.STDOUT,
    start_new_session=True,
    close_fds=True,
)
' "$HOST" "$PORT"

for _ in $(seq 1 30); do
  if curl --noproxy '*' -s --max-time 1 "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
    show_info
    exit 0
  fi
  sleep 0.5
done

echo "启动超时，请查看 server.log"
tail -n 30 server.log 2>/dev/null || true
exit 1
