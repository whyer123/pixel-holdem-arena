#!/usr/bin/env bash
# Pixel Hold'em Arena：啟動機器人比賽伺服器（HU NLHE）。只綁 127.0.0.1，外部連線請用 tunnel，例如：
#   cloudflared tunnel --url http://localhost:8100
# 設定（環境變數）：
#   MATCH_BANKROLL_BB=1000   每位玩家的總籌碼額度（也可分開設 MATCH_BANKROLL_A_BB / MATCH_BANKROLL_B_BB）
#   MATCH_HANDS=1000         最多打幾手（0 = 打到有人額度補不滿 100BB 為止）
#   MATCH_ACTION_TIME=30     每次行動的思考時間（秒）
#   MATCH_PACE=0             每個動作後暫停幾秒（想讓觀戰看清楚時設 0.5 之類）
#   PORT=8100
#   MATCH_TOKENS=secrets/match_tokens.json（沒有就自動產生）
set -euo pipefail
cd "$(dirname "$0")"

pick_python() {
  for c in "${PYTHON:-}" python3.13 python3.12 python3.11 python3.10 python3; do
    [ -n "$c" ] || continue
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      echo "$c"; return 0
    fi
  done
  return 1
}

if [ ! -x .venv/bin/python ]; then
  PY="$(pick_python)" || { echo "找不到 Python 3.10 以上"; exit 1; }
  "$PY" -m venv .venv
  .venv/bin/pip install --upgrade pip -q
  .venv/bin/pip install -r requirements.txt -q
fi

TOKENS="${MATCH_TOKENS:-secrets/match_tokens.json}"
export MATCH_TOKENS="$TOKENS"
if [ ! -f "$TOKENS" ]; then
  mkdir -p "$(dirname "$TOKENS")"
  ( umask 077; .venv/bin/python -c 'import json,secrets; print(json.dumps({"A": secrets.token_urlsafe(24), "B": secrets.token_urlsafe(24)}, indent=2))' > "$TOKENS" )
  echo "已產生 token：$TOKENS（A 給自己、B 給對手；換新 token 就刪掉這個檔案）"
fi

PORT="${PORT:-8100}"
echo ""
echo "  比賽伺服器 → ws://localhost:${PORT}/match/ws"
echo "  觀戰 → http://localhost:${PORT}/watch    帳號 → http://localhost:${PORT}/account    狀態 → http://localhost:${PORT}/match/status"
echo "  上場帳號：A=${MATCH_PLAYER_A:-（token）}  B=${MATCH_PLAYER_B:-（token）}"
echo "  額度 ${MATCH_BANKROLL_A_BB:-${MATCH_BANKROLL_BB:-1000}}BB / ${MATCH_BANKROLL_B_BB:-${MATCH_BANKROLL_BB:-1000}}BB，手數上限 ${MATCH_HANDS:-1000}，每次行動 ${MATCH_ACTION_TIME:-30} 秒"
echo "  牌譜：data/match_<id>_public.jsonl（給玩家）、data/match_<id>_full.jsonl（完整，除錯用）。按 Ctrl+C 停止"
echo ""
exec .venv/bin/python -m uvicorn server.match:app --host 127.0.0.1 --port "${PORT}" --ws-max-size 65536
