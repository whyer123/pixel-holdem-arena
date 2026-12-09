"""Bot-vs-bot match server (heads-up NLHE) over WebSocket, with read-only spectators.

Two remote bots connect to /match/ws and authenticate with a token. The engine in
engine.py is the single source of truth: each bot only ever receives what its own seat
may see. Spectators connect to /match/watch (page at /watch) and get public info only.

Rules (wire format in docs/PROTOCOL.md):
- Bankrolls are issued by the organizer (MATCH_BANKROLL_BB). Every hand each player
  sits with exactly 100bb out of their bankroll and settles the result afterwards
  (auto top-up / cash-out). If either bankroll can no longer cover 100bb, the match stops.
- Each player has a time budget per hand (MATCH_HAND_TIME, default 30s) shared by all
  of their decisions in that hand. When it runs out: check if possible, else fold.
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
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .engine import Hand, IllegalAction

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
WEB = ROOT / "web"
PROTOCOL_VERSION = 2
HELLO_TIMEOUT = 10.0
MAX_NAME_LEN = 32
MAX_WATCHERS = 50
RECENT_HANDS = 12


@dataclass
class MatchConfig:
    hands: int = 1000                 # 0 = no limit (play until a bankroll runs out)
    hand_time: float = 30.0           # seconds per player per hand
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
            hand_time=float(e.get("MATCH_HAND_TIME", 30)),
            stack_bb=int(e.get("MATCH_STACK_BB", 100)),
            bankroll_bb={"A": int(e.get("MATCH_BANKROLL_A_BB", both)), "B": int(e.get("MATCH_BANKROLL_B_BB", both))},
            pace=float(e.get("MATCH_PACE", 0)),
            match_id=e.get("MATCH_ID") or time.strftime("%Y%m%d-%H%M%S"),
        )

    @property
    def stack(self) -> int:
        return self.stack_bb * self.bb

    def public(self) -> dict:
        return {"hands": self.hands, "hand_time": self.hand_time, "bb": self.bb, "start_stack": self.stack,
                "bankroll_start": {k: v * self.bb for k, v in self.bankroll_bb.items()},
                "protocol_version": PROTOCOL_VERSION}


class Player:
    """A match slot ("A" or "B"). The connection may come and go; the slot persists."""

    def __init__(self, slot: str, token: str, bankroll: int):
        self.slot = slot
        self.token = token
        self.name = slot
        self.ws: WebSocket | None = None
        self.connected = asyncio.Event()
        self.inbox: asyncio.Queue = asyncio.Queue(maxsize=64)
        self.bankroll_start = bankroll
        self.bankroll = bankroll
        self.timeouts = 0
        self.illegal = 0
        self.time_left = 0.0  # this hand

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
    def __init__(self, cfg: MatchConfig, tokens: dict[str, str], log_dir: Path = DATA):
        self.cfg = cfg
        self.players = {s: Player(s, tokens[s], cfg.bankroll_bb[s] * cfg.bb) for s in ("A", "B")}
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
        self.recent: list[dict] = []          # public results of the last hands, for spectators
        self.current: dict | None = None      # latest public table snapshot

    # ---------- connections ----------
    def find_player(self, token: str) -> Player | None:
        for p in self.players.values():
            if hmac.compare_digest(p.token.encode(), token.encode()):
                return p
        return None

    def opponent(self, p: Player) -> Player:
        return self.players["B" if p.slot == "A" else "A"]

    async def attach(self, p: Player, ws: WebSocket, name: str) -> None:
        old = p.ws
        p.ws, p.name = ws, name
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
        if not opp.connected.is_set():
            await p.send({"type": "waiting", "message": "等待對手連線"})
        if not self.started and all(x.connected.is_set() for x in self.players.values()):
            self.started = True
            self.task = asyncio.create_task(self.run())
        elif self.started:
            await opp.send({"type": "info", "message": f"{name} 已重新連線"})

    async def detach(self, p: Player, ws: WebSocket) -> None:
        if p.ws is ws:
            p.ws = None
            p.connected.clear()
            self.broadcast_watch()
            if self.started and not self.finished:
                await self.opponent(p).send({"type": "info", "message": f"{p.name} 斷線，比賽暫停等待重連"})

    # ---------- spectators ----------
    def scoreboard(self) -> dict:
        bb = self.cfg.bb
        return {s: {"name": p.name, "connected": p.connected.is_set(), "bankroll": p.bankroll,
                    "net": p.net, "bb_per_100": round(p.net / bb / self.hand_no * 100, 1) if self.hand_no else 0.0,
                    "timeouts": p.timeouts}
                for s, p in self.players.items()}

    def watch_state(self) -> dict:
        return {"type": "watch", "match_id": self.cfg.match_id, "config": self.cfg.public(),
                "hand_no": self.hand_no, "started": self.started, "finished": self.finished,
                "end_reason": self.end_reason, "scoreboard": self.scoreboard(), "table": self.current,
                "recent": self.recent}

    def broadcast_watch(self) -> None:
        if not self.watchers:
            return
        msg = self.watch_state()
        for w in list(self.watchers):
            w.push(msg)

    def snapshot(self, h: Hand, seats: tuple[Player, Player], acting: bool = False) -> None:
        self.current = {"hand_no": self.hand_no, "seats": [p.slot for p in seats], "state": h.view(-1),
                        "time_left": [round(p.time_left, 1) for p in seats], "clock_running": acting}
        self.broadcast_watch()

    # ---------- the match ----------
    def seating(self, i: int) -> tuple[Player, Player]:
        """Engine seat 0 is always the button; slot A is on the button in hands 1, 3, 5, ..."""
        a, b = self.players["A"], self.players["B"]
        return (a, b) if i % 2 == 0 else (b, a)

    def stop_reason(self) -> str:
        cfg = self.cfg
        broke = [p for p in self.players.values() if p.bankroll < cfg.stack]
        if broke:
            return "、".join(f"{p.name} 的籌碼剩 {p.bankroll / cfg.bb:g}BB，補不滿 {cfg.stack_bb}BB" for p in broke)
        if cfg.hands and self.hand_no >= cfg.hands:
            return f"打滿 {cfg.hands} 手"
        return ""

    async def run(self) -> None:
        cfg = self.cfg
        try:
            i = 0
            while not (reason := self.stop_reason()):
                seats = self.seating(i)
                for p in seats:
                    await p.connected.wait()
                self.hand_no = i + 1
                for p in seats:            # each hand sits exactly 100bb out of the issued bankroll
                    p.time_left = cfg.hand_time
                h = Hand([cfg.stack, cfg.stack], button=0, sb=cfg.bb // 2, bb=cfg.bb,
                         names=(seats[0].name, seats[1].name))
                await self.play_hand(h, seats)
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

    def bankrolls_for(self, p: Player) -> dict:
        return {"you": p.bankroll, "opponent": self.opponent(p).bankroll}

    async def play_hand(self, h: Hand, seats: tuple[Player, Player]) -> None:
        for seat, p in enumerate(seats):
            await p.send({"type": "hand_start", "hand_no": self.hand_no, "your_seat": seat,
                          "opponent": seats[1 - seat].name, "hand_time": self.cfg.hand_time,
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
        for seat, p in enumerate(seats):
            await p.send({"type": "hand_end", "hand_no": self.hand_no, "your_seat": seat, "state": h.view(seat),
                          "net": net[seat], "total_net": p.net, "bankroll": self.bankrolls_for(p)})
        self.recent.append(self.public_record(h, seats))
        self.recent = self.recent[-RECENT_HANDS:]
        self.snapshot(h, seats)
        if self.cfg.pace:
            await asyncio.sleep(self.cfg.pace * 2)

    async def get_action(self, h: Hand, seat: int, seats: tuple[Player, Player]) -> tuple[str, int | None]:
        """Ask the player in `seat` for a decision, charged to its per-hand clock."""
        p = seats[seat]
        while True:  # loops again after a reconnect, with the clock paused meanwhile
            if p.time_left <= 0:
                return await self._auto(h, seat, p, None)
            await p.connected.wait()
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
def load_tokens() -> dict[str, str]:
    path = Path(os.environ.get("MATCH_TOKENS", ROOT / "secrets" / "match_tokens.json"))
    with path.open(encoding="utf-8") as f:
        tokens = json.load(f)
    if not all(isinstance(tokens.get(k), str) and len(tokens[k]) >= 16 for k in ("A", "B")):
        raise SystemExit(f"{path} 需要包含 A、B 兩個至少 16 字元的 token")
    return {"A": tokens["A"], "B": tokens["B"]}


def create_app(match: Match | None = None) -> FastAPI:
    app = FastAPI(title="Pixel Hold'em match server", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=WEB), name="static")
    state: dict = {"match": match}

    def get_match() -> Match:
        if state["match"] is None:
            state["match"] = Match(MatchConfig.from_env(), load_tokens(),
                                   Path(os.environ.get("MATCH_LOG_DIR", DATA)))
        return state["match"]

    @app.get("/")
    @app.get("/watch")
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

    @app.websocket("/match/ws")
    async def ws_endpoint(ws: WebSocket):
        m = get_match()
        await ws.accept()
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=HELLO_TIMEOUT)
        except Exception:
            await ws.close(code=4001, reason="expected hello")
            return
        token = hello.get("token") if isinstance(hello, dict) else None
        p = m.find_player(token) if isinstance(token, str) and hello.get("type") == "hello" else None
        if p is None:
            await asyncio.sleep(1.0)  # slow down token guessing
            await ws.close(code=4003, reason="bad token")
            return
        name = str(hello.get("name") or p.slot)[:MAX_NAME_LEN]
        await m.attach(p, ws, name)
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
