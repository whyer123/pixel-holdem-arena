"""Example bot client for the Pixel Hold'em match server.

    pip install websockets
    python clients/example_bot.py --url wss://xxxx.trycloudflare.com/match/ws --token <TOKEN> --name mybot

Strategies (--strategy):
  random  random legal action (default, only depends on `websockets`)
  call    always check/call

To plug in your own AI, replace `decide()`. It receives the `state` dict from an
action_request (see docs/PROTOCOL.md) and returns {"action": ..., "amount": ...}.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time

from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosed


def decide_random(state: dict, seat: int) -> dict:
    lg = state["legal"]
    options = []
    if lg.get("can_fold"):
        options.append(("fold", 1))
    if lg.get("can_check"):
        options.append(("check", 4))
    if lg.get("to_call", 0) > 0:
        options.append(("call", 4))
    if lg.get("can_raise"):
        options.append(("raise", 2))
    action = random.choices([a for a, _ in options], weights=[w for _, w in options])[0]
    if action == "raise":
        lo, hi = lg["min_raise_to"], lg["max_raise_to"]
        amount = lo if random.random() < 0.6 else random.randint(lo, hi)
        return {"action": "raise", "amount": amount}
    return {"action": action}


def decide_call(state: dict, seat: int) -> dict:
    return {"action": "check"} if state["legal"].get("can_check") else {"action": "call"}


STRATEGIES = {"random": decide_random, "call": decide_call}


def play(url: str, token: str, name: str, decide, verbose: bool) -> dict | None:
    with connect(url, open_timeout=15, ping_interval=20, max_size=2**20) as ws:
        ws.send(json.dumps({"type": "hello", "token": token, "name": name}))
        for raw in ws:
            msg = json.loads(raw)
            t = msg["type"]
            if t == "welcome":
                print(f"已連線：slot {msg['slot']}，設定 {msg['config']}")
            elif t in ("waiting", "info"):
                print(msg["message"])
            elif t == "action_request":
                reply = decide(msg["state"], msg["your_seat"])
                ws.send(json.dumps({"type": "action", "seq": msg["seq"], **reply}))
            elif t == "hand_end":
                if verbose or msg["hand_no"] % 100 == 0:
                    print(f"第 {msg['hand_no']} 手：{msg['net']:+d}，累計 {msg['total_net']:+d} 籌碼")
            elif t == "error":
                print("伺服器：", msg["message"])
            elif t == "timeout":
                print(f"第 {msg['hand_no']} 手超時，自動 {msg['auto_action']}")
            elif t == "match_end":
                print("比賽結束：", json.dumps(msg, ensure_ascii=False))
                return msg
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="例如 wss://xxxx.trycloudflare.com/match/ws")
    ap.add_argument("--token", required=True)
    ap.add_argument("--name", default="bot")
    ap.add_argument("--strategy", choices=STRATEGIES, default="random")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    decide = STRATEGIES[args.strategy]
    while True:  # reconnect on network hiccups; the server pauses the match meanwhile
        try:
            play(args.url, args.token, args.name, decide, args.verbose)
            return
        except (ConnectionClosed, OSError) as e:
            if isinstance(e, ConnectionClosed) and e.rcvd and e.rcvd.code == 4003:
                sys.exit("token 錯誤")
            print(f"連線中斷（{e}），3 秒後重連...")
            time.sleep(3)


if __name__ == "__main__":
    main()
