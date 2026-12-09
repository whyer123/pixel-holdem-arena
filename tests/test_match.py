"""End-to-end tests: a real uvicorn match server and real WebSocket clients."""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

websockets = pytest.importorskip("websockets")
from websockets.sync.client import connect  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "clients"))
import example_bot  # noqa: E402

TOK = {"A": "token-for-player-a-123456", "B": "token-for-player-b-654321"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    procs = []

    def start(**env):
        port = free_port()
        tok = tmp_path / "tokens.json"
        tok.write_text(json.dumps(TOK))
        e = {**os.environ, "MATCH_TOKENS": str(tok), "MATCH_LOG_DIR": str(tmp_path),
             "MATCH_ID": "t", **{k: str(v) for k, v in env.items()}}
        p = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.match:app", "--host", "127.0.0.1",
                              "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=e)
        procs.append(p)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                break
            except OSError:
                time.sleep(0.1)
        return f"ws://127.0.0.1:{port}", tmp_path

    yield start
    for p in procs:
        p.terminate()
        p.wait(timeout=5)


def run_pair(url, strat_a, strat_b):
    out = {}

    def go(slot, strat):
        out[slot] = example_bot.play(url + "/match/ws", TOK[slot], f"bot{slot}", strat, False)

    ts = [threading.Thread(target=go, args=(s, f)) for s, f in (("A", strat_a), ("B", strat_b))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=120)
    return out


def read_log(path):
    recs = [json.loads(l) for l in path.read_text().splitlines()]
    return [r for r in recs if r["type"] == "hand"], [r for r in recs if r["type"] == "summary"]


def jam(state, seat):
    lg = state["legal"]
    if lg.get("can_raise"):
        return {"action": "raise", "amount": lg["max_raise_to"]}
    return example_bot.decide_call(state, seat)


def test_full_match_bankroll_and_logs(server):
    url, d = server(MATCH_HANDS=40, MATCH_BANKROLL_BB=1000)
    out = run_pair(url, example_bot.decide_random, example_bot.decide_call)
    s = out["A"]
    assert s["hands"] == 40 and s["reason"] == "打滿 40 手"
    pl = s["players"]
    assert pl["A"]["bankroll"] + pl["B"]["bankroll"] == 2 * 1000 * 100  # chips are conserved
    assert pl["A"]["net_chips"] == pl["A"]["bankroll"] - 100000

    pub, pub_sum = read_log(d / "match_t_public.jsonl")
    full, full_sum = read_log(d / "match_t_full.jsonl")
    assert len(pub) == len(full) == 40 and len(pub_sum) == len(full_sum) == 1
    assert stat.S_IMODE(os.stat(d / "match_t_full.jsonl").st_mode) == 0o600
    folds = showdowns = 0
    for p, f in zip(pub, full):
        assert f["hole"][0] and f["hole"][1]                       # full log: always everything
        if p["result"]["type"] == "fold":
            folds += 1
            assert p["hole"] == [None, None]                       # public log: unseen cards removed
        else:
            showdowns += 1
            assert p["hole"] == f["hole"]                          # showdown: both shown, loser included
        assert p["seats"] == (["A", "B"] if p["hand_no"] % 2 == 1 else ["B", "A"])  # button alternates
    assert folds and showdowns
    # every hand starts at exactly 100bb, bankrolls move by the hand's result
    prev = {"A": 100000, "B": 100000}
    for p in pub:
        for i, slot in enumerate(p["seats"]):
            assert p["bankroll_after"][slot] == prev[slot] + p["result"]["net"][i]
            prev[slot] = p["bankroll_after"][slot]


def test_stops_when_bankroll_cannot_cover_100bb(server):
    url, d = server(MATCH_HANDS=500, MATCH_BANKROLL_BB=150)
    out = run_pair(url, jam, example_bot.decide_call)
    s = out["B"]
    assert s["hands"] < 500 and "補不滿 100BB" in s["reason"]
    pl = s["players"]
    assert pl["A"]["bankroll"] + pl["B"]["bankroll"] == 2 * 150 * 100
    assert min(pl["A"]["bankroll"], pl["B"]["bankroll"]) < 100 * 100


def test_showdown_reveals_both_to_players(server):
    url, _ = server(MATCH_HANDS=6)
    seen = []

    def watch_end(slot):
        with connect(url + "/match/ws") as ws:
            ws.send(json.dumps({"type": "hello", "token": TOK[slot], "name": slot}))
            for raw in ws:
                m = json.loads(raw)
                if m["type"] == "action_request":
                    ws.send(json.dumps({"type": "action", "seq": m["seq"], **jam(m["state"], m["your_seat"])}))
                elif m["type"] == "hand_end" and slot == "A":
                    seen.append(m["state"])
                elif m["type"] == "match_end":
                    return

    ts = [threading.Thread(target=watch_end, args=(s,)) for s in "AB"]
    [t.start() for t in ts]
    [t.join(timeout=30) for t in ts]
    assert len(seen) == 6
    for st in seen:  # jam vs jam: always all-in and showdown, both hands visible
        assert st["result"]["type"] == "showdown"
        assert all(p["hole"] and len(p["hole"]) == 2 for p in st["players"])


def test_each_action_gets_its_own_clock(server):
    url, _ = server(MATCH_HANDS=3, MATCH_ACTION_TIME=1.5)
    reqs, timeouts = [], []

    def slow():
        with connect(url + "/match/ws") as ws:
            ws.send(json.dumps({"type": "hello", "token": TOK["A"], "name": "slow"}))
            n = 0
            for raw in ws:
                m = json.loads(raw)
                if m["type"] == "action_request":
                    reqs.append(m["time_left"])
                    n += 1
                    time.sleep(2.0 if n == 3 else 0.9)   # the third decision is too slow
                    ws.send(json.dumps({"type": "action", "seq": m["seq"], **example_bot.decide_call(m["state"], m["your_seat"])}))
                elif m["type"] == "timeout":
                    timeouts.append(m)
                elif m["type"] == "match_end":
                    return m

    res = {}
    t = threading.Thread(target=lambda: res.update(a=slow()))
    t.start()
    example_bot.play(url + "/match/ws", TOK["B"], "fast", example_bot.decide_call, False)
    t.join(timeout=60)
    assert len(reqs) >= 4
    assert all(tl == pytest.approx(1.5, abs=0.01) for tl in reqs)   # 0.9s spent earlier never carries over
    assert len(timeouts) == 1 and res["a"]["players"]["A"]["timeouts"] == 1
    assert timeouts[0]["auto_action"] in ("check", "fold")


def test_bad_token_rejected(server):
    url, _ = server(MATCH_HANDS=2)
    with connect(url + "/match/ws") as ws:
        ws.send(json.dumps({"type": "hello", "token": "nope-nope-nope-nope", "name": "x"}))
        with pytest.raises(websockets.exceptions.ConnectionClosed) as e:
            ws.recv(timeout=5)
    assert e.value.rcvd.code == 4003


def test_only_own_cards_visible(server):
    url, _ = server(MATCH_HANDS=4)
    seen = []

    def spy(state, seat):
        seen.append(state["players"][1 - seat]["hole"])
        assert len(state["players"][seat]["hole"]) == 2
        return example_bot.decide_call(state, seat)

    run_pair(url, spy, example_bot.decide_call)
    assert seen and all(h is None for h in seen)


def test_illegal_then_timeout(server):
    url, _ = server(MATCH_HANDS=2, MATCH_ACTION_TIME=1)
    events = []

    def lazy():
        with connect(url + "/match/ws") as ws:
            ws.send(json.dumps({"type": "hello", "token": TOK["A"], "name": "lazy"}))
            first = True
            for raw in ws:
                m = json.loads(raw)
                events.append(m["type"])
                if m["type"] == "action_request" and first:
                    first = False
                    ws.send(json.dumps({"type": "action", "seq": m["seq"], "action": "raise", "amount": 1}))
                if m["type"] == "match_end":
                    return

    t = threading.Thread(target=lazy)
    t.start()
    res = example_bot.play(url + "/match/ws", TOK["B"], "caller", example_bot.decide_call, False)
    t.join(timeout=30)
    assert "error" in events and "timeout" in events
    assert res["players"]["A"]["timeouts"] >= 1 and res["players"]["A"]["illegal"] == 1


def test_disconnect_pauses_and_resumes(server):
    url, d = server(MATCH_HANDS=30, MATCH_ACTION_TIME=2)
    result = {}

    def flaky():
        with connect(url + "/match/ws") as ws:
            ws.send(json.dumps({"type": "hello", "token": TOK["A"], "name": "flaky"}))
            for raw in ws:
                m = json.loads(raw)
                if m["type"] == "action_request":
                    ws.send(json.dumps({"type": "action", "seq": m["seq"], **example_bot.decide_call(m["state"], m["your_seat"])}))
                if m["type"] == "hand_end" and m["hand_no"] == 5:
                    break
        time.sleep(3)  # longer than the hand clock: a disconnect must pause, not time out
        result["A"] = example_bot.play(url + "/match/ws", TOK["A"], "flaky", example_bot.decide_call, False)

    t = threading.Thread(target=flaky)
    t.start()
    result["B"] = example_bot.play(url + "/match/ws", TOK["B"], "steady", example_bot.decide_random, False)
    t.join(timeout=60)
    assert result["A"]["hands"] == 30 and result["B"]["hands"] == 30
    assert result["A"]["players"]["A"]["timeouts"] == 0
    hands, _ = read_log(d / "match_t_public.jsonl")
    assert [h["hand_no"] for h in hands] == list(range(1, 31))


def test_spectator_sees_public_info_only(server):
    url, _ = server(MATCH_HANDS=20)
    frames = []
    stop = threading.Event()

    def spectator():
        with connect(url + "/match/watch") as ws:
            ws.send(json.dumps({"type": "action", "seq": 1, "action": "fold"}))  # must be ignored
            while not stop.is_set():
                try:
                    frames.append(json.loads(ws.recv(timeout=0.5)))
                except TimeoutError:
                    pass

    t = threading.Thread(target=spectator)
    t.start()
    time.sleep(0.3)
    out = run_pair(url, example_bot.decide_random, example_bot.decide_call)
    time.sleep(0.5)
    stop.set()
    t.join(timeout=5)
    assert out["A"]["hands"] == 20
    tables = [f["table"] for f in frames if f.get("table")]
    assert tables and frames[-1]["finished"]
    for tb in tables:
        st = tb["state"]
        if not (st["finished"] and st["result"]["type"] == "showdown"):
            assert all(p["hole"] is None for p in st["players"])
        assert st["legal"] == {}
    assert any(tb["state"]["finished"] and tb["state"]["result"]["type"] == "showdown"
               and all(p["hole"] for p in tb["state"]["players"]) for tb in tables)
