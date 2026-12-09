"""Bot-vs-bot match server (heads-up NLHE) over WebSocket, with read-only spectators.

Two remote bots connect to /match/ws and log in with an account (username + password,
see accounts.py) or an organizer-issued token. The engine in
engine.py is the single source of truth: each bot only ever receives what its own seat
may see. Spectators connect to /match/watch (page at /watch) and get public info only.

Rules (wire format in docs/PROTOCOL.md):
- Bankrolls are issued by the organizer: for account seats they are the account's chip
  balance (granted by an admin on /admin, persisted in the account database); for token
  seats MATCH_BANKROLL_BB. Every hand each player
  sits with exactly 100bb out of their bankroll and settles the result afterwards
  (auto top-up / cash-out). If either bankroll can no longer cover 100bb, the match stops.
- Each decision has its own time limit (MATCH_ACTION_TIME, default 30s). When it runs
  out: check if possible, else fold.
- Button alternates every hand. At showdown both hands are shown, loser included.
- A disconnect pauses the match (and the clock) until the player reconnects.
- Two logs per match: match_<id>_public.jsonl (only what players could see) and
  match_<id>_full.jsonl (everything, for debugging; mode 600).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .accounts import AccountError, AccountStore, LoginLimiter
from .engine import Hand, IllegalAction

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
WEB = ROOT / "web"
PROTOCOL_VERSION = 3
HELLO_TIMEOUT = 10.0
MAX_NAME_LEN = 32
MAX_WATCHERS = 50
RECENT_HANDS = 12


@dataclass
class MatchConfig:
    hands: int = 1000                 # 0 = no limit (play until a bankroll runs out)
    action_time: float = 30.0         # seconds per decision
    bb: int = 100
    stack_bb: int = 100
    bankroll_bb: dict = field(default_factory=lambda: {"A": 1000, "B": 1000})
    pace: float = 0.0                 # optional pause after each action, for spectators
    match_id: str = ""

    @classmethod
    def from_env(cls) -> "MatchConfig":
        e = os.environ
        both = int(e.get("MATCH_BANKROLL_BB", 1000))
        return cls(
            hands=int(e.get("MATCH_HANDS", 1000)),
            action_time=float(e.get("MATCH_ACTION_TIME", 30)),
            stack_bb=int(e.get("MATCH_STACK_BB", 100)),
            bankroll_bb={"A": int(e.get("MATCH_BANKROLL_A_BB", both)), "B": int(e.get("MATCH_BANKROLL_B_BB", both))},
            pace=float(e.get("MATCH_PACE", 0)),
            match_id=e.get("MATCH_ID") or time.strftime("%Y%m%d-%H%M%S"),
        )

    @property
    def stack(self) -> int:
        return self.stack_bb * self.bb

    def public(self) -> dict:
        return {"hands": self.hands, "action_time": self.action_time, "bb": self.bb, "start_stack": self.stack,
                "bankroll_start": {k: v * self.bb for k, v in self.bankroll_bb.items()},
                "protocol_version": PROTOCOL_VERSION}


class HandAborted(Exception):
    """The organizer ended the match in the middle of a hand: the hand is void."""


class Player:
    """A match slot ("A" or "B"). The connection may come and go; the slot persists."""

    def __init__(self, slot: str, token: str | None, bankroll: int, username: str | None = None):
        self.slot = slot
        self.token = token
        self.username = username      # account that owns this seat (None = token only)
        self.name = username or slot
        self.ws: WebSocket | None = None
        self.connected = asyncio.Event()
        self.inbox: asyncio.Queue = asyncio.Queue(maxsize=64)
        self.bankroll_start = bankroll
        self.bankroll = bankroll
        self.timeouts = 0
        self.illegal = 0
        self.time_left = 0.0  # current decision
        self.ready = token is not None   # account seats confirm by hand; organizer-issued tokens are pre-approved
        self.client = None               # "bot" | "web" while connected

    @property
    def seated(self) -> bool:
        return self.username is not None or self.token is not None

    @property
    def net(self) -> int:
        return self.bankroll - self.bankroll_start

    async def send(self, msg: dict) -> None:
        ws = self.ws
        if ws is None:
            return
        try:
            await ws.send_json(msg)
        except Exception:
            pass  # the reader loop notices the dead socket


class Watcher:
    """A spectator. Messages go through a bounded queue so a slow viewer never stalls the match."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.task = asyncio.create_task(self._pump())

    def push(self, msg: dict) -> None:
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            pass  # every message carries the full public state, dropping one is harmless

    async def _pump(self):
        try:
            while True:
                await self.ws.send_json(await self.queue.get())
        except Exception:
            pass


class Match:
    def __init__(self, cfg: MatchConfig, tokens: dict[str, str] | None, log_dir: Path = DATA,
                 usernames: dict[str, str] | None = None, accounts: AccountStore | None = None):
        self.cfg = cfg
        self.accounts = accounts
        self.log_dir = log_dir
        self.waiting_reason = ""
        tokens, usernames = tokens or {}, usernames or {}
        self.players = {s: Player(s, tokens.get(s), cfg.bankroll_bb[s] * cfg.bb, usernames.get(s)) for s in ("A", "B")}
        if accounts is not None:           # open seats (no account, no token) wait for someone to log in
            for p in self.players.values():
                if p.username is None and p.token is None:
                    p.name, p.bankroll, p.bankroll_start = "（空位）", 0, 0
        for p in self.account_seats():     # account seats show their real balance from the start
            try:
                p.bankroll = p.bankroll_start = accounts.balance(p.username)
            except AccountError:
                p.bankroll = p.bankroll_start = 0
        log_dir.mkdir(parents=True, exist_ok=True)
        self.public_log = log_dir / f"match_{cfg.match_id}_public.jsonl"
        self.full_log = log_dir / f"match_{cfg.match_id}_full.jsonl"
        self.full_log.touch(mode=0o600)
        os.chmod(self.full_log, 0o600)
        self.hand_no = 0
        self.started = False
        self.finished = False
        self.end_reason = ""
        self.summary: dict | None = None
        self.task: asyncio.Task | None = None
        self.seq = 0
        self.watchers: set[Watcher] = set()
        self.seat_watchers: dict[str, set[Watcher]] = {"A": set(), "B": set()}   # players watching from their own seat
        self.current_by_slot: dict[str, dict] = {}
        self.recent: list[dict] = []          # public results of the last hands, for spectators
        self.current: dict | None = None      # latest public table snapshot
        self.stop_requested = ""
        self.voided_hand = 0

    # ---------- connections ----------
    def find_player(self, token: str) -> Player | None:
        for p in self.players.values():
            if p.token and hmac.compare_digest(p.token.encode(), token.encode()):
                return p
        return None

    def find_by_username(self, username: str) -> Player | None:
        for p in self.players.values():
            if p.username and p.username.lower() == username.lower():
                return p
        return None

    def claim_seat(self, username: str, display: str) -> Player | None:
        """First come, first seated: an account that is not seated yet takes the first open seat
        (one with neither an assigned account nor a token). Returns its seat, or None if full."""
        p = self.find_by_username(username)
        if p is not None:
            return p
        if self.accounts is None:
            return None
        for slot in ("A", "B"):
            p = self.players[slot]
            if p.username is None and p.token is None:
                p.username, p.name, p.ready = username, display, False
                try:
                    p.bankroll = p.bankroll_start = self.accounts.balance(username)
                except AccountError:
                    p.bankroll = p.bankroll_start = 0
                print(f"[match {self.cfg.match_id}] {username} 入座 {slot}", flush=True)
                self.broadcast_watch()
                return p
        return None

    def opponent(self, p: Player) -> Player:
        return self.players["B" if p.slot == "A" else "A"]

    async def attach(self, p: Player, ws: WebSocket, name: str, client: str = "bot") -> None:
        old = p.ws
        p.ws, p.name, p.client = ws, name, client
        while not p.inbox.empty():
            p.inbox.get_nowait()
        p.connected.set()
        if old is not None and old is not ws:
            try:
                await old.close(code=4000, reason="replaced by a new connection")
            except Exception:
                pass
        await p.send({"type": "welcome", "slot": p.slot, "name": name, "match_id": self.cfg.match_id,
                      "config": self.cfg.public(), "hand_no": self.hand_no, "bankroll": p.bankroll})
        self.broadcast_watch()
        if self.finished:
            await p.send({"type": "match_end", **self.summary_for(p)})
            return
        opp = self.opponent(p)
        if self.started:
            await opp.send({"type": "info", "message": f"{name} 已重新連線"})
        else:
            await p.send({"type": "waiting", "message": self.start_blocker() or "即將開始"})
            await opp.send({"type": "info", "message": f"{name} 的{'機器人' if client == 'bot' else '網頁'}已連上"})
            self.maybe_start()

    def start_blocker(self) -> str:
        """Why the match has not started yet ('' = it can start)."""
        need = []
        for p in self.players.values():
            if not p.seated:
                need.append(f"座位 {p.slot} 還沒有人入座")
            elif not p.connected.is_set():
                need.append(f"等待 {p.name} 連線（機器人或網頁）")
            elif not p.ready:
                need.append(f"等待 {p.name} 按準備")
        return "；".join(need)

    def maybe_start(self) -> None:
        if not self.started and not self.finished and not self.start_blocker():
            self.started = True
            self.task = asyncio.create_task(self.run())
        self.broadcast_watch()

    def set_ready(self, p: Player, ready: bool) -> str:
        if self.started:
            return "比賽已經開始了"
        p.ready = bool(ready)
        print(f"[match {self.cfg.match_id}] {p.name} {'準備好了' if p.ready else '取消準備'}", flush=True)
        self.maybe_start()
        return ""

    def clear_seat(self, slot: str) -> str:
        if self.started and not self.finished:
            return "比賽進行中不能清空座位，先結束比賽"
        p = self.players[slot]
        p.username, p.token, p.ready, p.name, p.bankroll, p.bankroll_start = None, None, False, "（空位）", 0, 0
        ws, p.ws, p.client = p.ws, None, None
        p.connected.clear()
        self.current_by_slot.pop(slot, None)
        if ws is not None:
            asyncio.create_task(_close(ws, 4011, "seat cleared by admin"))
        self.broadcast_watch()
        return ""

    async def detach(self, p: Player, ws: WebSocket) -> None:
        if p.ws is ws:
            p.ws, p.client = None, None
            p.connected.clear()
            self.broadcast_watch()
            if self.started and not self.finished:
                await self.opponent(p).send({"type": "info", "message": f"{p.name} 斷線，比賽暫停等待重連"})

    # ---------- spectators ----------
    def scoreboard(self) -> dict:
        bb = self.cfg.bb
        return {s: {"name": p.name, "connected": p.connected.is_set(), "bankroll": p.bankroll,
                    "net": p.net, "bb_per_100": round(p.net / bb / self.hand_no * 100, 1) if self.hand_no else 0.0,
                    "timeouts": p.timeouts, "seated": p.seated, "ready": p.ready, "client": p.client,
                    "account": p.username}
                for s, p in self.players.items()}

    def watch_state(self) -> dict:
        return {"type": "watch", "match_id": self.cfg.match_id, "config": self.cfg.public(),
                "hand_no": self.hand_no, "started": self.started, "finished": self.finished,
                "end_reason": self.end_reason, "waiting_reason": self.waiting_reason,
                "start_blocker": "" if self.started else self.start_blocker(),
                "scoreboard": self.scoreboard(), "table": self.current,
                "recent": self.recent}

    def broadcast_watch(self) -> None:
        if not self.watchers and not any(self.seat_watchers.values()):
            return
        msg = self.watch_state()
        for w in list(self.watchers):
            w.push(msg)
        for slot, ws in self.seat_watchers.items():
            if ws:
                personal = {**msg, "table": self.current_by_slot.get(slot) or self.current, "you": slot}
                for w in list(ws):
                    w.push(personal)

    def seat_state(self, slot: str) -> dict:
        return {**self.watch_state(), "table": self.current_by_slot.get(slot) or self.current, "you": slot}

    def snapshot(self, h: Hand, seats: tuple[Player, Player], acting: bool = False) -> None:
        base = {"hand_no": self.hand_no, "seats": [p.slot for p in seats],
                "time_left": [round(p.time_left, 1) for p in seats], "clock_running": acting}
        self.current = {**base, "state": h.view(-1)}
        # each seated player also gets a view from their own seat (their hole cards, never the opponent's)
        self.current_by_slot = {p.slot: {**base, "state": h.view(i)} for i, p in enumerate(seats)}
        self.broadcast_watch()

    # ---------- the match ----------
    def seating(self, i: int) -> tuple[Player, Player]:
        """Engine seat 0 is always the button; slot A is on the button in hands 1, 3, 5, ..."""
        a, b = self.players["A"], self.players["B"]
        return (a, b) if i % 2 == 0 else (b, a)

    def stop_reason(self) -> str:
        cfg = self.cfg
        if self.stop_requested:
            return self.stop_requested
        broke = [p for p in self.players.values() if p.bankroll < cfg.stack]
        if broke:
            return "、".join(f"{p.name} 的籌碼剩 {p.bankroll / cfg.bb:g}BB，補不滿 {cfg.stack_bb}BB" for p in broke)
        if cfg.hands and self.hand_no >= cfg.hands:
            return f"打滿 {cfg.hands} 手"
        return ""

    async def run(self) -> None:
        cfg = self.cfg
        try:
            await self.wait_for_funds()
            i = 0
            while not (reason := self.stop_reason()):
                seats = self.seating(i)
                if not all([await self.wait_connected(p) for p in seats]):
                    continue                       # stop requested while waiting: loop ends with that reason
                self.hand_no = i + 1
                h = Hand([cfg.stack, cfg.stack], button=0, sb=cfg.bb // 2, bb=cfg.bb,
                         names=(seats[0].name, seats[1].name))
                try:
                    await self.play_hand(h, seats)
                except HandAborted:
                    # nothing was settled yet: no chips move and the hand is not written to the logs
                    self.voided_hand = self.hand_no
                    self.hand_no -= 1
                    for p in self.players.values():
                        await p.send({"type": "info", "message": f"第 {self.voided_hand} 手作廢（比賽被管理員結束）"})
                    continue
                self.record(h, seats)
                i += 1
                if self.hand_no % 100 == 0:
                    a, b = self.players["A"], self.players["B"]
                    print(f"[match {cfg.match_id}] hand {self.hand_no}  {a.name} {a.net / cfg.bb:+.1f}bb  "
                          f"{b.name} {b.net / cfg.bb:+.1f}bb", flush=True)
            self.end_reason = reason
            self.finished = True
            self.summary = self.make_summary()
            line = json.dumps({"type": "summary", **self.summary}, ensure_ascii=False) + "\n"
            for path in (self.public_log, self.full_log):
                with path.open("a", encoding="utf-8") as f:
                    f.write(line)
            print(f"[match {cfg.match_id}] finished ({reason}): {json.dumps(self.summary, ensure_ascii=False)}", flush=True)
            self.broadcast_watch()
            for p in self.players.values():
                await p.send({"type": "match_end", **self.summary_for(p)})
        except Exception as e:  # pragma: no cover - surfaced in the server log
            print(f"[match {cfg.match_id}] crashed: {e!r}", flush=True)
            raise

    async def wait_connected(self, p: Player) -> bool:
        """Wait for `p` to be connected. False if the organizer ends the match meanwhile."""
        while not p.connected.is_set():
            if self.stop_requested:
                return False
            try:
                await asyncio.wait_for(p.connected.wait(), timeout=0.25)
            except asyncio.TimeoutError:
                pass
        return True

    def account_seats(self) -> list[Player]:
        return [p for p in self.players.values() if p.username and self.accounts is not None]

    async def refresh_balances(self) -> None:
        for p in self.account_seats():
            try:
                bal = await asyncio.to_thread(self.accounts.balance, p.username)
            except AccountError:
                bal = 0
            p.bankroll = p.bankroll_start = bal

    async def wait_for_funds(self) -> None:
        """Before the first hand: account seats sit with their real balances. If someone cannot
        cover 100bb yet, wait for an admin to grant chips instead of ending the match."""
        cfg = self.cfg
        while not self.stop_requested:
            await self.refresh_balances()
            short = [p for p in self.players.values() if p.bankroll < cfg.stack]
            if not short:
                self.waiting_reason = ""
                self.broadcast_watch()
                return
            reason = "、".join(f"{p.name} 只有 {p.bankroll / cfg.bb:g}BB" for p in short) + f"，等待主辦發籌碼（每手要 {cfg.stack_bb}BB）"
            if reason != self.waiting_reason:
                self.waiting_reason = reason
                self.broadcast_watch()
                for p in self.players.values():
                    await p.send({"type": "info", "message": reason})
            if not self.account_seats():
                return                      # token seats only: nothing can change, let stop_reason end it
            await asyncio.sleep(1.0)

    def grant(self, username: str, delta: int) -> None:
        """An admin changed this account's balance; keep a seated player's live bankroll in step."""
        for p in self.account_seats():
            if p.username.lower() == username.lower() and self.started and not self.waiting_reason:
                p.bankroll += delta
                p.bankroll_start += delta      # grants are not winnings
                self.broadcast_watch()

    def bankrolls_for(self, p: Player) -> dict:
        return {"you": p.bankroll, "opponent": self.opponent(p).bankroll}

    async def play_hand(self, h: Hand, seats: tuple[Player, Player]) -> None:
        for seat, p in enumerate(seats):
            await p.send({"type": "hand_start", "hand_no": self.hand_no, "your_seat": seat,
                          "opponent": seats[1 - seat].name, "action_time": self.cfg.action_time,
                          "bankroll": self.bankrolls_for(p), "state": h.view(seat)})
        self.snapshot(h, seats)
        while not h.finished:
            seat = h.to_act
            action, amount = await self.get_action(h, seat, seats)
            h.act(seat, action, amount)
            if not h.finished:
                for s, p in enumerate(seats):
                    await p.send({"type": "state", "hand_no": self.hand_no, "your_seat": s, "state": h.view(s)})
                self.snapshot(h, seats)
                if self.cfg.pace:
                    await asyncio.sleep(self.cfg.pace)
        net = h.result["net"]
        for seat, p in enumerate(seats):  # what is left goes back: bankroll moves by the hand's result
            p.bankroll += net[seat]
            if p.username and self.accounts is not None:
                await asyncio.to_thread(self.accounts.add_chips, p.username, net[seat])
        for seat, p in enumerate(seats):
            await p.send({"type": "hand_end", "hand_no": self.hand_no, "your_seat": seat, "state": h.view(seat),
                          "net": net[seat], "total_net": p.net, "bankroll": self.bankrolls_for(p)})
        self.recent.append(self.public_record(h, seats))
        self.recent = self.recent[-RECENT_HANDS:]
        self.snapshot(h, seats)
        if self.cfg.pace:
            await asyncio.sleep(self.cfg.pace * 2)

    async def get_action(self, h: Hand, seat: int, seats: tuple[Player, Player]) -> tuple[str, int | None]:
        """Ask the player in `seat` for a decision. Each decision gets a fresh clock."""
        p = seats[seat]
        p.time_left = self.cfg.action_time
        while True:  # loops again after a reconnect, with the clock paused meanwhile
            if p.time_left <= 0:
                return await self._auto(h, seat, p, None)
            if not await self.wait_connected(p):
                raise HandAborted
            self.seq += 1
            seq = self.seq
            started = time.monotonic()
            budget = p.time_left
            await p.send({"type": "action_request", "hand_no": self.hand_no, "seq": seq, "your_seat": seat,
                          "time_left": round(budget, 3), "state": h.view(seat)})
            self.snapshot(h, seats, acting=True)
            disconnected = False
            result = None
            while True:
                remaining = budget - (time.monotonic() - started)
                if self.stop_requested:
                    raise HandAborted
                if remaining <= 0:
                    break
                if not p.connected.is_set():
                    disconnected = True
                    break
                try:
                    msg = await asyncio.wait_for(p.inbox.get(), timeout=min(remaining, 0.25))
                except asyncio.TimeoutError:
                    continue
                if msg.get("seq") != seq:
                    continue  # stale answer to an earlier request
                action, amount = msg.get("action"), msg.get("amount")
                try:
                    if amount is not None:
                        amount = int(amount)
                    self._check_legal(h, seat, action, amount)
                except (IllegalAction, ValueError, TypeError) as e:
                    p.illegal += 1
                    left = max(budget - (time.monotonic() - started), 0)
                    await p.send({"type": "error", "seq": seq, "time_left": round(left, 3),
                                  "message": f"非法動作：{e}，請在剩餘時間內重送"})
                    continue
                result = (action, amount)
                break
            p.time_left = max(budget - (time.monotonic() - started), 0.0)
            if result:
                return result
            if not disconnected:
                return await self._auto(h, seat, p, seq)

    async def _auto(self, h: Hand, seat: int, p: Player, seq) -> tuple[str, None]:
        p.timeouts += 1
        p.time_left = 0.0
        auto = "check" if h.legal(seat).get("can_check") else "fold"
        await p.send({"type": "timeout", "hand_no": self.hand_no, "seq": seq, "auto_action": auto})
        return auto, None

    @staticmethod
    def _check_legal(h: Hand, seat: int, action, amount) -> None:
        lg = h.legal(seat)
        if action not in ("fold", "check", "call", "raise"):
            raise IllegalAction(f"未知動作 {action!r}")
        if action == "fold" and not lg.get("can_fold"):
            raise IllegalAction("不需要棄牌，可以過牌")
        if action == "check" and not lg.get("can_check"):
            raise IllegalAction("面對下注不能過牌")
        if action == "call" and lg.get("to_call", 0) <= 0:
            raise IllegalAction("沒有需要跟注的金額")
        if action == "raise":
            if not lg.get("can_raise"):
                raise IllegalAction("現在不能加注")
            if amount is None or not (lg["min_raise_to"] <= amount <= lg["max_raise_to"]):
                raise IllegalAction(f"加注到的金額需介於 {lg['min_raise_to']} 與 {lg['max_raise_to']}")

    # ---------- records ----------
    def public_record(self, h: Hand, seats: tuple[Player, Player]) -> dict:
        """Only what both players saw: hole cards appear only if the hand reached showdown."""
        v = h.view(-1)
        return {"type": "hand", "match_id": self.cfg.match_id, "hand_no": self.hand_no, "ts": time.time(),
                "bb": self.cfg.bb, "button_seat": 0, "seats": [p.slot for p in seats], "names": [p.name for p in seats],
                "hole": [pl["hole"] for pl in v["players"]], "board": v["board"], "log": v["log"],
                "result": v["result"], "bankroll_after": {p.slot: p.bankroll for p in seats}}

    def record(self, h: Hand, seats: tuple[Player, Player]) -> None:
        pub = self.public_record(h, seats)
        hist = h.history()
        full = {**pub, "hole": [pl["hole"] for pl in hist["players"]],
                "time_left": {p.slot: round(p.time_left, 3) for p in seats},
                "timeouts_total": {p.slot: p.timeouts for p in seats},
                "illegal_total": {p.slot: p.illegal for p in seats}}
        with self.public_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(pub, ensure_ascii=False) + "\n")
        with self.full_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(full, ensure_ascii=False) + "\n")

    def make_summary(self) -> dict:
        n = max(self.hand_no, 1)
        bb = self.cfg.bb
        return {"match_id": self.cfg.match_id, "hands": self.hand_no, "reason": self.end_reason, "players": {
            s: {"name": p.name, "bankroll_start": p.bankroll_start, "bankroll": p.bankroll, "net_chips": p.net,
                "net_bb": p.net / bb, "bb_per_100": round(p.net / bb / n * 100, 2),
                "timeouts": p.timeouts, "illegal": p.illegal}
            for s, p in self.players.items()}}

    def summary_for(self, p: Player) -> dict:
        return {**(self.summary or self.make_summary()), "you": p.slot}


# ---------------- FastAPI wiring ----------------
async def _close(ws: WebSocket, code: int, reason: str) -> None:
    try:
        await ws.close(code=code, reason=reason)
    except Exception:
        pass


def load_tokens() -> dict[str, str]:
    path = Path(os.environ.get("MATCH_TOKENS", ROOT / "secrets" / "match_tokens.json"))
    with path.open(encoding="utf-8") as f:
        tokens = json.load(f)
    if not all(isinstance(tokens.get(k), str) and len(tokens[k]) >= 16 for k in ("A", "B")):
        raise SystemExit(f"{path} 需要包含 A、B 兩個至少 16 字元的 token")
    return {"A": tokens["A"], "B": tokens["B"]}


def match_from_env(accounts: AccountStore | None = None) -> Match:
    usernames = {s: os.environ[f"MATCH_PLAYER_{s}"].strip() for s in ("A", "B") if os.environ.get(f"MATCH_PLAYER_{s}", "").strip()}
    tok_path = Path(os.environ.get("MATCH_TOKENS", ROOT / "secrets" / "match_tokens.json"))
    tokens = load_tokens() if tok_path.exists() else None
    for s in ("A", "B"):
        if s not in usernames and not (tokens and tokens.get(s)) and accounts is None:
            raise SystemExit(f"座位 {s} 沒有指定玩家：設定 MATCH_PLAYER_{s}=帳號，或提供 token 檔 {tok_path}")
    # Seats with neither an account nor a token stay open: the first accounts to log in take them.
    return Match(MatchConfig.from_env(), tokens, Path(os.environ.get("MATCH_LOG_DIR", DATA)), usernames, accounts)


def client_key(request_or_ws) -> str:
    """Who is this, for rate limiting. Behind a Cloudflare tunnel every client looks like
    127.0.0.1, so prefer the address Cloudflare reports."""
    h = request_or_ws.headers
    return h.get("cf-connecting-ip") or (request_or_ws.client.host if request_or_ws.client else "?")


def create_app(match: Match | None = None, accounts: AccountStore | None = None) -> FastAPI:
    app = FastAPI(title="Pixel Hold'em match server", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=WEB), name="static")
    state: dict = {"match": match, "accounts": accounts}
    login_limit = LoginLimiter(limit=10, window=60)       # per username
    sessions: dict[str, tuple[str, float]] = {}            # browser session token -> (username, expiry)
    SESSION_TTL = 12 * 3600
    ip_limit = LoginLimiter(limit=30, window=60)          # per client, failed logins
    reg_limit = LoginLimiter(limit=20, window=3600)       # per client, registrations

    def get_accounts() -> AccountStore:
        if state["accounts"] is None:
            state["accounts"] = AccountStore()
        return state["accounts"]

    def get_match() -> Match:
        if state["match"] is None:
            state["match"] = match_from_env(get_accounts())
        return state["match"]

    async def check_login(username, password, key: str):
        """Returns (canonical username, None) or (None, error message)."""
        if not isinstance(username, str) or not isinstance(password, str):
            return None, "需要帳號和密碼"
        ukey = username.strip().lower()
        if login_limit.blocked(ukey) or ip_limit.blocked(key):
            return None, "登入失敗太多次，請一分鐘後再試"
        name = await asyncio.to_thread(get_accounts().verify, username, password)
        if name is None:
            login_limit.failed(ukey)
            ip_limit.failed(key)
            return None, "帳號或密碼錯誤"
        return name, None

    @app.get("/account")
    def account_page():
        return FileResponse(WEB / "account.html")

    @app.get("/admin")
    def admin_page():
        return FileResponse(WEB / "admin.html")

    async def read_json(request: Request):
        try:
            body = await request.json()
            return body if isinstance(body, dict) else None
        except Exception:
            return None

    async def auth(request: Request, admin: bool = False):
        """Returns (body, username, None) or (None, None, error response)."""
        body = await read_json(request)
        if body is None:
            return None, None, JSONResponse({"ok": False, "error": "格式錯誤"}, status_code=400)
        name, err = await check_login(body.get("username"), body.get("password"), client_key(request))
        if err:
            return None, None, JSONResponse({"ok": False, "error": err}, status_code=401)
        if admin and not await asyncio.to_thread(get_accounts().is_admin, name):
            return None, None, JSONResponse({"ok": False, "error": "需要管理員權限"}, status_code=403)
        return body, name, None

    LOG_RE = re.compile(r"^match_[A-Za-z0-9._-]+_(public|full)\.jsonl$")

    def log_files(include_full: bool) -> list[dict]:
        d = get_match().log_dir
        out = []
        for f in sorted(d.glob("match_*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True):
            m = LOG_RE.match(f.name)
            if not m or (m.group(1) == "full" and not include_full):
                continue
            out.append({"file": f.name, "kind": m.group(1), "bytes": f.stat().st_size, "mtime": f.stat().st_mtime})
        return out

    @app.post("/api/logs")
    async def logs_list(request: Request):
        """Any account: public hand histories. Admins also see the full ones."""
        body, name, err = await auth(request)
        if err:
            return err
        is_admin = await asyncio.to_thread(get_accounts().is_admin, name)
        return {"ok": True, "admin": is_admin, "files": log_files(include_full=is_admin)}

    @app.post("/api/logs/download")
    async def logs_download(request: Request):
        body, name, err = await auth(request)
        if err:
            return err
        fname = body.get("file")
        m = LOG_RE.match(fname) if isinstance(fname, str) else None
        if not m:
            return JSONResponse({"ok": False, "error": "沒有這個檔案"}, status_code=404)
        if m.group(1) == "full" and not await asyncio.to_thread(get_accounts().is_admin, name):
            return JSONResponse({"ok": False, "error": "完整牌譜只有管理員能下載"}, status_code=403)
        path = get_match().log_dir / fname
        if not path.is_file():
            return JSONResponse({"ok": False, "error": "沒有這個檔案"}, status_code=404)
        return FileResponse(path, media_type="application/x-ndjson", filename=fname)

    def session_user(token) -> str | None:
        entry = sessions.get(token) if isinstance(token, str) else None
        if entry is None or entry[1] < time.time():
            return None
        return entry[0]

    async def seat_auth(request: Request):
        body = await read_json(request)
        name = session_user(body.get("session")) if body else None
        if name is None:
            return None, None, JSONResponse({"ok": False, "error": "登入已過期，請重新登入"}, status_code=401)
        return body, name, None

    @app.post("/api/seat/take")
    async def seat_take(request: Request):
        """Sit down at the table (first come, first seated). Admins cannot take a seat."""
        body, name, err = await seat_auth(request)
        if err:
            return err
        if await asyncio.to_thread(get_accounts().is_admin, name):
            return JSONResponse({"ok": False, "error": "管理員帳號不能入座"}, status_code=403)
        display = await asyncio.to_thread(get_accounts().display_name, name)
        p = get_match().claim_seat(name, display)
        if p is None:
            return JSONResponse({"ok": False, "error": "座位都滿了"}, status_code=409)
        return {"ok": True, "seat": p.slot}

    @app.post("/api/seat/ready")
    async def seat_ready(request: Request):
        body, name, err = await seat_auth(request)
        if err:
            return err
        m = get_match()
        p = m.find_by_username(name)
        if p is None:
            return JSONResponse({"ok": False, "error": "你沒有入座"}, status_code=409)
        msg = m.set_ready(p, bool(body.get("ready", True)))
        if msg:
            return JSONResponse({"ok": False, "error": msg}, status_code=409)
        return {"ok": True, "ready": p.ready, "started": m.started}

    def replace_match(cfg: MatchConfig) -> Match:
        """Start a fresh match on the same table: seated accounts stay seated (not ready), spectators
        keep watching, player connections are closed so bots reconnect to the new match."""
        old = get_match()
        if old.task is not None and not old.task.done():
            old.task.cancel()
        usernames = {s: p.username for s, p in old.players.items() if p.username}
        new = Match(cfg, None, old.log_dir, usernames, get_accounts())
        for s, p in old.players.items():
            if p.username:
                new.players[s].name = p.name
        new.watchers, new.seat_watchers = old.watchers, old.seat_watchers
        old.watchers, old.seat_watchers = set(), {"A": set(), "B": set()}   # the old match must not push stale frames
        state["match"] = new
        for p in old.players.values():
            if p.ws is not None:
                asyncio.create_task(_close(p.ws, 4010, "new match"))
        new.broadcast_watch()
        return new

    @app.post("/api/admin/new_match")
    async def admin_new_match(request: Request):
        body, name, err = await auth(request, admin=True)
        if err:
            return err
        old = get_match()
        if old.started and not old.finished and not body.get("force"):
            return JSONResponse({"ok": False, "error": "比賽還在進行，請先結束比賽"}, status_code=409)
        cfg = MatchConfig.from_env()
        try:
            if body.get("hands") not in (None, ""):
                cfg.hands = max(0, int(body["hands"]))
            if body.get("action_time") not in (None, ""):
                cfg.action_time = min(600.0, max(1.0, float(body["action_time"])))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "手數和秒數要是數字"}, status_code=400)
        cfg.match_id = time.strftime("%Y%m%d-%H%M%S")
        m = replace_match(cfg)
        return {"ok": True, "match_id": m.cfg.match_id}

    @app.post("/api/admin/end_match")
    async def admin_end_match(request: Request):
        body, name, err = await auth(request, admin=True)
        if err:
            return err
        m = get_match()
        if not m.started or m.finished:
            return JSONResponse({"ok": False, "error": "沒有進行中的比賽"}, status_code=409)
        m.stop_requested = f"管理員 {name} 結束比賽"
        m.broadcast_watch()
        return {"ok": True, "note": "比賽立即結束；正在打的那一手作廢，籌碼不移動"}

    @app.post("/api/admin/clear_seat")
    async def admin_clear_seat(request: Request):
        body, name, err = await auth(request, admin=True)
        if err:
            return err
        slot = body.get("slot")
        if slot not in ("A", "B"):
            return JSONResponse({"ok": False, "error": "座位要是 A 或 B"}, status_code=400)
        msg = get_match().clear_seat(slot)
        if msg:
            return JSONResponse({"ok": False, "error": msg}, status_code=409)
        return {"ok": True}

    @app.post("/api/admin/state")
    async def admin_state(request: Request):
        body, name, err = await auth(request, admin=True)
        if err:
            return err
        m = get_match()
        acc = get_accounts()
        if not m.started or m.waiting_reason:
            await m.refresh_balances()
        return {"ok": True, "you": name, "bb": m.cfg.bb,
                "users": await asyncio.to_thread(acc.users), "ledger": await asyncio.to_thread(acc.ledger, 50),
                "match": {"match_id": m.cfg.match_id, "config": m.cfg.public(), "hand_no": m.hand_no,
                          "started": m.started, "finished": m.finished, "end_reason": m.end_reason,
                          "waiting_reason": m.waiting_reason,
                          "seats": {s: p.username for s, p in m.players.items()}, "scoreboard": m.scoreboard()},
                "files": log_files(include_full=True)}

    @app.post("/api/admin/grant")
    async def admin_grant(request: Request):
        body, name, err = await auth(request, admin=True)
        if err:
            return err
        m = get_match()
        try:
            delta = round(float(body.get("bb")) * m.cfg.bb)
            target = str(body.get("target") or "")
            if delta == 0:
                raise ValueError
            bal = await asyncio.to_thread(get_accounts().add_chips, target, delta, name, str(body.get("note") or ""))
        except AccountError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "BB 數量要是不為 0 的數字"}, status_code=400)
        m.grant(target, delta)
        if not m.started:
            await m.refresh_balances()
            m.broadcast_watch()
        return {"ok": True, "target": target, "delta_bb": delta / m.cfg.bb, "balance_bb": bal / m.cfg.bb}

    @app.post("/api/register")
    async def register(request: Request):
        if os.environ.get("MATCH_REGISTRATION", "open") == "closed":
            return JSONResponse({"ok": False, "error": "主辦關閉了註冊"}, status_code=403)
        key = client_key(request)
        if reg_limit.blocked(key):
            return JSONResponse({"ok": False, "error": "註冊太頻繁，請稍後再試"}, status_code=429)
        try:
            body = await request.json()
            name = await asyncio.to_thread(get_accounts().create, body.get("username"), body.get("password"))
        except AccountError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        except Exception:
            return JSONResponse({"ok": False, "error": "格式錯誤"}, status_code=400)
        reg_limit.failed(key)  # counts every registration
        return {"ok": True, "username": name}

    @app.post("/api/profile")
    async def profile(request: Request):
        """Change your display name (shown on the spectator page, the scoreboard and hand histories)."""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "格式錯誤"}, status_code=400)
        name, err = await check_login(body.get("username"), body.get("password"), client_key(request))
        if err:
            return JSONResponse({"ok": False, "error": err}, status_code=401)
        try:
            display = await asyncio.to_thread(get_accounts().set_display, name, body.get("display_name"))
        except AccountError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        m = get_match()
        p = m.find_by_username(name)
        if p is not None and not m.started:
            p.name = display
            m.broadcast_watch()
        return {"ok": True, "username": name, "display_name": display,
                "note": "比賽進行中，下次連線時生效" if p is not None and m.started else ""}

    @app.post("/api/login")
    async def login(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "格式錯誤"}, status_code=400)
        name, err = await check_login(body.get("username"), body.get("password"), client_key(request))
        if err:
            return JSONResponse({"ok": False, "error": err}, status_code=401)
        m = get_match()
        display = await asyncio.to_thread(get_accounts().display_name, name)
        p = m.find_by_username(name)              # logging in does not take a seat; /api/seat/take does
        now = time.time()
        for k in [k for k, (_, exp) in sessions.items() if exp < now]:
            sessions.pop(k, None)
        token = secrets.token_urlsafe(24)
        sessions[token] = (name, now + SESSION_TTL)
        return {"ok": True, "username": name, "display_name": display, "seat": p.slot if p else None,
                "session": token,
                "match_id": m.cfg.match_id, "started": m.started, "finished": m.finished}

    @app.get("/")
    @app.get("/watch")
    @app.get("/table")
    def watch_page():
        return FileResponse(WEB / "watch.html")

    @app.get("/match/status")
    def status():
        m = get_match()
        return {"match_id": m.cfg.match_id, "hand_no": m.hand_no, "hands": m.cfg.hands,
                "started": m.started, "finished": m.finished, "end_reason": m.end_reason,
                "scoreboard": m.scoreboard()}

    @app.websocket("/match/watch")
    async def watch_endpoint(ws: WebSocket):
        m = get_match()
        await ws.accept()
        if len(m.watchers) >= MAX_WATCHERS:
            await ws.close(code=4029, reason="too many spectators")
            return
        w = Watcher(ws)
        m.watchers.add(w)
        w.push(m.watch_state())
        try:
            while True:  # spectators cannot act; anything they send is ignored
                await ws.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            m.watchers.discard(w)
            w.task.cancel()

    @app.websocket("/match/seat")
    async def seat_endpoint(ws: WebSocket):
        """A logged-in player's own view of the table: their hole cards, nothing they can do."""
        m = get_match()
        await ws.accept()
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=HELLO_TIMEOUT)
            entry = sessions.get(hello.get("session")) if isinstance(hello, dict) and isinstance(hello.get("session"), str) else None
        except Exception:
            entry = None
        if entry is None or entry[1] < time.time():
            await ws.close(code=4003, reason="please log in again")
            return
        p = m.find_by_username(entry[0])
        if p is None:
            await ws.close(code=4004, reason="not seated")
            return
        if sum(len(s) for s in m.seat_watchers.values()) >= MAX_WATCHERS:
            await ws.close(code=4029, reason="too many viewers")
            return
        w = Watcher(ws)
        m.seat_watchers[p.slot].add(w)
        w.push(m.seat_state(p.slot))
        try:
            while True:  # read-only: anything sent is ignored
                await ws.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            m.seat_watchers[p.slot].discard(w)
            w.task.cancel()

    @app.websocket("/match/ws")
    async def ws_endpoint(ws: WebSocket):
        m = get_match()
        await ws.accept()
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=HELLO_TIMEOUT)
        except Exception:
            await ws.close(code=4001, reason="expected hello")
            return
        p, name, client = None, None, "bot"
        if isinstance(hello, dict) and hello.get("type") == "hello":
            if "session" in hello:                       # a person playing from the browser
                uname = session_user(hello.get("session"))
                if uname is None:
                    await ws.close(code=4003, reason="please log in again")
                    return
                p = m.find_by_username(uname)
                if p is None:
                    await ws.close(code=4004, reason="not seated")
                    return
                name, client = p.name, "web"
            elif "username" in hello:
                uname, err = await check_login(hello.get("username"), hello.get("password"), client_key(ws))
                if err:
                    await asyncio.sleep(1.0)
                    await ws.close(code=4003, reason="bad credentials")
                    return
                name = await asyncio.to_thread(get_accounts().display_name, uname)
                if await asyncio.to_thread(get_accounts().is_admin, uname):
                    p = m.find_by_username(uname)
                else:
                    p = m.claim_seat(uname, name)
                if p is None:
                    await ws.close(code=4004, reason="not a player in this match")
                    return
            elif isinstance(hello.get("token"), str):
                p = m.find_player(hello["token"])
        if p is None:
            await asyncio.sleep(1.0)  # slow down guessing
            await ws.close(code=4003, reason="bad credentials")
            return
        if name is None:
            name = p.username or str(hello.get("name") or p.slot)[:MAX_NAME_LEN]
        await m.attach(p, ws, name, client)
        try:
            while True:
                msg = await ws.receive_json()
                if isinstance(msg, dict) and msg.get("type") == "action":
                    await p.inbox.put(msg)
                elif isinstance(msg, dict) and msg.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
        except (WebSocketDisconnect, RuntimeError, ValueError):
            pass
        finally:
            await m.detach(p, ws)

    return app


app = create_app()
