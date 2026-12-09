#!/usr/bin/env bash
# 用 Docker 跑比賽伺服器 + Cloudflare quick tunnel（不需要 docker compose）。
#
#   ./deploy/arena.sh up         建映像檔、啟動伺服器和 tunnel，印出公開網址
#   ./deploy/arena.sh url        再印一次公開網址
#   ./deploy/arena.sh status     容器狀態與比賽進度
#   ./deploy/arena.sh logs       伺服器 log（Ctrl+C 離開）
#   ./deploy/arena.sh restart    改了 deploy/.env 之後重啟伺服器（帳號和牌譜都保留；tunnel 網址不變）
#   ./deploy/arena.sh down       全部停掉（tunnel 一起關，外面就連不到了）
#   ./deploy/arena.sh account add|passwd|delete|list ...   管理帳號
#
# 隔離：伺服器用你自己的 uid 執行（非 root）、唯讀根目錄、拿掉所有 capabilities、限制 CPU/記憶體/行程數，
# 只掛 ./data。伺服器的埠不對主機開放，只有同一個私人 docker 網路裡的 cloudflared 連得到。
set -euo pipefail
cd "$(dirname "$0")/.."

NET=arena-net
SRV=arena-server
TUN=arena-tunnel
IMG=pixel-holdem-arena:latest
CF_IMG="${CF_IMG:-cloudflare/cloudflared:latest}"
ENV_FILE=deploy/.env

need_env() {
  if [ ! -f "$ENV_FILE" ]; then
    cp deploy/env.example "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    echo "已建立 $ENV_FILE，請先改好 MATCH_PLAYER_A / MATCH_PLAYER_B 再執行一次"; exit 1
  fi
}

check_disk() {
  local avail
  avail=$(df --output=avail -k . | tail -1)
  if [ "$avail" -lt 2097152 ]; then echo "硬碟剩不到 2 GB，不啟動"; exit 1; fi
}

run_server() {
  docker rm -f "$SRV" >/dev/null 2>&1 || true
  mkdir -p data
  docker run -d --name "$SRV" --network "$NET" \
    --user "$(id -u):$(id -g)" \
    --env-file "$ENV_FILE" \
    -v "$PWD/data:/data" \
    --read-only --tmpfs /tmp:size=16m \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --cpus 2 --memory 1g --pids-limit 256 \
    --log-opt max-size=10m --log-opt max-file=3 \
    --restart unless-stopped \
    "$IMG" >/dev/null
}

wait_server() {
  for _ in $(seq 30); do
    if docker exec "$SRV" python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8100/match/status',timeout=2)" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  echo "伺服器沒有起來，log："; docker logs --tail 30 "$SRV"; exit 1
}

url() {
  for _ in $(seq 30); do
    u=$(docker logs "$TUN" 2>&1 | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1 || true)
    if [ -n "$u" ]; then
      echo ""
      echo "  觀戰    $u/watch"
      echo "  帳號    $u/account"
      echo "  機器人  ${u/https:/wss:}/match/ws"
      echo ""
      return 0
    fi
    sleep 1
  done
  echo "還沒拿到 tunnel 網址，稍後再跑 ./deploy/arena.sh url"
}

case "${1:-}" in
  up)
    need_env; check_disk
    docker build -q -t "$IMG" . >/dev/null
    docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null
    run_server; wait_server
    if ! docker ps --format '{{.Names}}' | grep -qx "$TUN"; then
      docker rm -f "$TUN" >/dev/null 2>&1 || true
      docker run -d --name "$TUN" --network "$NET" \
        --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        --cpus 1 --memory 256m --pids-limit 128 \
        --log-opt max-size=5m --log-opt max-file=2 \
        --restart unless-stopped \
        "$CF_IMG" tunnel --no-autoupdate --url "http://$SRV:8100" >/dev/null
    fi
    url ;;
  restart)
    need_env
    docker build -q -t "$IMG" . >/dev/null
    run_server; wait_server; echo "伺服器已重啟" ;;
  url) url ;;
  status)
    docker ps -a --filter "name=arena-" --format 'table {{.Names}}\t{{.Status}}'
    docker exec "$SRV" python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8100/match/status').read().decode())" 2>/dev/null || true ;;
  logs) docker logs -f --tail 50 "$SRV" ;;
  down)
    docker rm -f "$TUN" "$SRV" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    echo "已停止（data/ 裡的帳號和牌譜都還在）" ;;
  account)
    shift
    if [ -t 0 ]; then tty=-it; else tty=-i; fi
    docker exec $tty "$SRV" python -m server.accounts "$@" ;;
  *)
    sed -n '2,12p' "$0" ;;
esac
