"""Accounts: unit tests for the store, end-to-end tests for register / login / bots logging in."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from server.accounts import AccountError, AccountStore

websockets = pytest.importorskip("websockets")
from websockets.sync.client import connect  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "clients"))
import example_bot  # noqa: E402


# ---------------- store ----------------
def test_store(tmp_path):
    st = AccountStore(tmp_path / "a.db")
    assert st.create("Alice", "pw1") == "Alice"
    with pytest.raises(AccountError):
        st.create("alice", "other")                # case-insensitive duplicate
    with pytest.raises(AccountError):
        st.create("", "x")
    with pytest.raises(AccountError):
        st.create("bob", "")
    assert st.verify("alice", "pw1") == "Alice"    # canonical name comes back
    assert st.verify("alice", "wrong") is None
    assert st.verify("nobody", "pw1") is None
    st.set_password("Alice", "pw2")
    assert st.verify("Alice", "pw1") is None and st.verify("Alice", "pw2") == "Alice"
    raw = (tmp_path / "a.db").read_bytes()
    assert b"pw2" not in raw                       # never stored in plain text
    st.delete("alice")
    assert not st.exists("Alice")


# ---------------- end to end ----------------
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    procs = []

    def start(**env):
        port = free_port()
        e = {**os.environ, "MATCH_ACCOUNTS_DB": str(tmp_path / "acc.db"), "MATCH_TOKENS": str(tmp_path / "none.json"),
             "MATCH_LOG_DIR": str(tmp_path), "MATCH_ID": "t", "MATCH_PLAYER_A": "alice", "MATCH_PLAYER_B": "bob",
             **{k: str(v) for k, v in env.items()}}
        p = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.match:app", "--host", "127.0.0.1",
                              "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=e)
        procs.append(p)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                break
            except OSError:
                time.sleep(0.1)
        return f"127.0.0.1:{port}"

    start.db = tmp_path / "acc.db"
    start.logs = tmp_path
    yield start
    for p in procs:
        p.terminate()
        p.wait(timeout=5)


def post(host, path, body):
    req = urllib.request.Request(f"http://{host}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def sit_ready(host, user, pw=None, take=True):
    """Log in, take a seat (unless assigned by the organizer) and press ready."""
    code, r = post(host, "/api/login", {"username": user, "password": pw or user})
    assert code == 200, r
    if take:
        code, t = post(host, "/api/seat/take", {"session": r["session"]})
        assert code == 200, t
    code, x = post(host, "/api/seat/ready", {"session": r["session"], "ready": True})
    assert code == 200, x
    return r["session"]


def fund(server, *users, bb=1000):
    st = AccountStore(server.db)
    for u in users:
        st.add_chips(u, bb * 100, by_user="test")


def test_register_login_and_play(server):
    host = server(MATCH_HANDS=6)
    assert post(host, "/api/register", {"username": "alice", "password": "a"})[0] == 200
    assert post(host, "/api/register", {"username": "bob", "password": "b"})[0] == 200
    code, r = post(host, "/api/register", {"username": "ALICE", "password": "x"})
    assert code == 400 and "已經" in r["error"]
    code, r = post(host, "/api/login", {"username": "alice", "password": "a"})
    assert code == 200 and r["seat"] == "A"
    assert post(host, "/api/login", {"username": "alice", "password": "nope"})[0] == 401
    fund(server, "alice", "bob")
    sit_ready(host, "alice", "a", take=False)
    sit_ready(host, "bob", "b", take=False)

    url = f"ws://{host}/match/ws"
    out = {}

    def go(user, pw, strat):
        out[user] = example_bot.play(url, None, "", strat, False, username=user, password=pw)

    ts = [threading.Thread(target=go, args=a) for a in (("alice", "a", example_bot.decide_random),
                                                       ("bob", "b", example_bot.decide_call))]
    [t.start() for t in ts]
    [t.join(timeout=60) for t in ts]
    res = out["alice"]
    assert res["hands"] == 6
    assert res["players"]["A"]["name"] == "alice" and res["players"]["B"]["name"] == "bob"


def test_bad_password_and_outsider_rejected(server):
    host = server(MATCH_HANDS=2)
    post(host, "/api/register", {"username": "alice", "password": "a"})
    post(host, "/api/register", {"username": "carol", "password": "c"})
    url = f"ws://{host}/match/ws"
    for creds, code in (({"username": "alice", "password": "wrong"}, 4003),
                        ({"username": "carol", "password": "c"}, 4004),        # real account, but not seated
                        ({"token": "whatever-token-123"}, 4003)):            # no token file in account mode
        with connect(url) as ws:
            ws.send(json.dumps({"type": "hello", **creds}))
            with pytest.raises(websockets.exceptions.ConnectionClosed) as e:
                ws.recv(timeout=5)
        assert e.value.rcvd.code == code


def test_login_rate_limit(server):
    host = server(MATCH_HANDS=2)
    post(host, "/api/register", {"username": "alice", "password": "a"})
    codes = [post(host, "/api/login", {"username": "alice", "password": "bad"})[0] for _ in range(10)]
    assert codes == [401] * 10
    code, r = post(host, "/api/login", {"username": "alice", "password": "a"})   # even the right password waits
    assert code == 401 and "太多次" in r["error"]


def test_registration_can_be_closed(server):
    host = server(MATCH_HANDS=2, MATCH_REGISTRATION="closed")
    code, r = post(host, "/api/register", {"username": "x", "password": "y"})
    assert code == 403


def test_display_names(tmp_path):
    st = AccountStore(tmp_path / "a.db")
    st.create("alice", "a")
    st.create("bob", "b")
    assert st.display_name("alice") == "alice"
    assert st.set_display("alice", "  夏夏 ") == "夏夏"
    assert st.display_name("ALICE") == "夏夏"
    with pytest.raises(AccountError):
        st.set_display("bob", "夏夏")            # taken by alice's display name
    with pytest.raises(AccountError):
        st.set_display("bob", "Alice")           # can't impersonate another username
    with pytest.raises(AccountError):
        st.create("夏夏", "x")                    # new usernames can't take a display name either
    st.set_display("alice", "alice")             # back to your own username is fine


def test_profile_api_and_name_in_match(server):
    host = server(MATCH_HANDS=2)
    post(host, "/api/register", {"username": "alice", "password": "a"})
    post(host, "/api/register", {"username": "bob", "password": "b"})
    code, r = post(host, "/api/profile", {"username": "alice", "password": "a", "display_name": "AceBot"})
    assert code == 200 and r["display_name"] == "AceBot"
    assert post(host, "/api/profile", {"username": "bob", "password": "x", "display_name": "z"})[0] == 401
    assert post(host, "/api/profile", {"username": "bob", "password": "b", "display_name": "acebot"})[0] == 400
    fund(server, "alice", "bob")
    sit_ready(host, "alice", "a", take=False)
    sit_ready(host, "bob", "b", take=False)
    url = f"ws://{host}/match/ws"
    out = {}
    ts = [threading.Thread(target=lambda u=u, p=p, s=s: out.update({u: example_bot.play(url, None, "", s, False, username=u, password=p)}))
          for u, p, s in (("alice", "a", example_bot.decide_call), ("bob", "b", example_bot.decide_call))]
    [t.start() for t in ts]
    [t.join(timeout=60) for t in ts]
    assert out["bob"]["players"]["A"]["name"] == "AceBot" and out["bob"]["players"]["B"]["name"] == "bob"


def test_admin_chips_logs_and_permissions(server):
    host = server(MATCH_HANDS=4)
    for u in ("alice", "bob", "root"):
        post(host, "/api/register", {"username": u, "password": u})
    AccountStore(server.db).set_admin("root", True)
    A = {"username": "root", "password": "root"}
    # non-admins are refused
    assert post(host, "/api/admin/state", {"username": "alice", "password": "alice"})[0] == 403
    assert post(host, "/api/admin/grant", {"username": "alice", "password": "alice", "target": "alice", "bb": 999})[0] == 403
    code, st = post(host, "/api/admin/state", A)
    assert code == 200 and {u["username"] for u in st["users"]} == {"alice", "bob", "root"}
    assert all(u["balance"] == 0 for u in st["users"])

    # the match waits for chips instead of ending
    url = f"ws://{host}/match/ws"
    out = {}
    ts = [threading.Thread(target=lambda u=u, s=s: out.update({u: example_bot.play(url, None, "", s, False, username=u, password=u)}))
          for u, s in (("alice", example_bot.decide_random), ("bob", example_bot.decide_call))]
    [t.start() for t in ts]
    time.sleep(0.5)
    sit_ready(host, "alice", take=False)
    sit_ready(host, "bob", take=False)
    time.sleep(2.0)
    code, st = post(host, "/api/admin/state", A)
    assert st["match"]["hand_no"] == 0 and "等待主辦發籌碼" in st["match"]["waiting_reason"]
    assert post(host, "/api/admin/grant", {**A, "target": "alice", "bb": 300, "note": "start"})[1]["balance_bb"] == 300
    assert post(host, "/api/admin/grant", {**A, "target": "bob", "bb": 300})[1]["balance_bb"] == 300
    assert post(host, "/api/admin/grant", {**A, "target": "nobody", "bb": 1})[0] == 400
    [t.join(timeout=60) for t in ts]
    res = out["alice"]
    assert res["hands"] == 4
    a, b = res["players"]["A"], res["players"]["B"]
    assert a["bankroll_start"] == b["bankroll_start"] == 30000
    # balances persisted in the account database follow the match result
    store = AccountStore(server.db)
    assert store.balance("alice") == a["bankroll"] and store.balance("bob") == b["bankroll"]
    assert store.balance("alice") + store.balance("bob") == 60000
    assert len(store.ledger()) == 2                       # only the two grants, not every hand

    # logs: players see public only, admins see both; full download is admin-only
    code, r = post(host, "/api/logs", {"username": "alice", "password": "alice"})
    assert code == 200 and r["files"] and all(f["kind"] == "public" for f in r["files"])
    code, r = post(host, "/api/logs", A)
    kinds = {f["kind"] for f in r["files"]}
    assert kinds == {"public", "full"}
    full = next(f["file"] for f in r["files"] if f["kind"] == "full")
    pub = next(f["file"] for f in r["files"] if f["kind"] == "public")
    assert post(host, "/api/logs/download", {"username": "alice", "password": "alice", "file": full})[0] == 403
    for bad in ("../acc.db", "match_x_full.jsonl/../../acc.db", "acc.db"):
        assert post(host, "/api/logs/download", {**A, "file": bad})[0] == 404
    req = urllib.request.Request(f"http://{host}/api/logs/download", method="POST", headers={"Content-Type": "application/json"},
                                 data=json.dumps({"username": "alice", "password": "alice", "file": pub}).encode())
    lines = [json.loads(l) for l in urllib.request.urlopen(req, timeout=10).read().decode().splitlines()]
    hands = [l for l in lines if l["type"] == "hand"]
    assert len(hands) == 4
    for h in hands:   # folded hands never show hole cards in the public file
        if h["result"]["type"] == "fold":
            assert h["hole"] == [None, None]


def test_first_come_first_seated(server):
    host = server(MATCH_HANDS=2, MATCH_PLAYER_A="", MATCH_PLAYER_B="")
    for u in ("zob", "xiaxia", "carol", "root"):
        post(host, "/api/register", {"username": u, "password": u})
    AccountStore(server.db).set_admin("root", True)
    S = {u: post(host, "/api/login", {"username": u, "password": u})[1]["session"] for u in ("zob", "xiaxia", "carol", "root")}
    assert post(host, "/api/login", {"username": "zob", "password": "zob"})[1]["seat"] is None      # logging in alone doesn't seat
    assert post(host, "/api/seat/take", {"session": S["root"]})[0] == 403                          # admins don't take seats
    assert post(host, "/api/seat/take", {"session": S["zob"]})[1]["seat"] == "A"
    assert post(host, "/api/seat/take", {"session": S["zob"]})[1]["seat"] == "A"                   # same seat again
    assert post(host, "/api/seat/take", {"session": S["xiaxia"]})[1]["seat"] == "B"
    assert post(host, "/api/seat/take", {"session": S["carol"]})[0] == 409                         # full
    assert post(host, "/api/seat/ready", {"session": S["carol"]})[0] == 409
    assert post(host, "/api/seat/take", {"session": "bogus"})[0] == 401
    fund(server, "zob", "xiaxia")
    for u in ("zob", "xiaxia"):
        assert post(host, "/api/seat/ready", {"session": S[u], "ready": True})[1]["ready"] is True
    url = f"ws://{host}/match/ws"
    with connect(url) as ws:                       # a third account's bot is turned away
        ws.send(json.dumps({"type": "hello", "username": "carol", "password": "carol"}))
        with pytest.raises(websockets.exceptions.ConnectionClosed) as e:
            ws.recv(timeout=5)
    assert e.value.rcvd.code == 4004
    out = {}
    ts = [threading.Thread(target=lambda u=u: out.update({u: example_bot.play(url, None, "", example_bot.decide_call, False, username=u, password=u)}))
          for u in ("zob", "xiaxia")]
    [t.start() for t in ts]
    [t.join(timeout=60) for t in ts]
    assert out["zob"]["players"]["A"]["name"] == "zob" and out["zob"]["players"]["B"]["name"] == "xiaxia"


def test_bot_connection_also_takes_a_seat(server):
    host = server(MATCH_HANDS=2, MATCH_PLAYER_A="", MATCH_PLAYER_B="")
    for u in ("zob", "xiaxia"):
        post(host, "/api/register", {"username": u, "password": u})
    fund(server, "zob", "xiaxia")
    url = f"ws://{host}/match/ws"
    out = {}
    ts = [threading.Thread(target=lambda u=u: out.update({u: example_bot.play(url, None, "", example_bot.decide_call, False, username=u, password=u)}))
          for u in ("zob", "xiaxia")]
    [t.start() for t in ts]
    time.sleep(1.0)
    status = json.loads(urllib.request.urlopen(f"http://{host}/match/status", timeout=5).read())
    assert status["started"] is False                                   # bots connected, nobody pressed ready
    assert all(v["client"] == "bot" and v["connected"] and not v["ready"] for v in status["scoreboard"].values())
    for u in ("zob", "xiaxia"):
        sit_ready(host, u, take=False)                                   # bots already took the seats
    [t.join(timeout=60) for t in ts]
    assert out["zob"]["hands"] == 2
    assert {out["zob"]["players"]["A"]["name"], out["zob"]["players"]["B"]["name"]} == {"zob", "xiaxia"}


def test_seat_view_shows_only_own_cards(server):
    host = server(MATCH_HANDS=6, MATCH_PLAYER_A="", MATCH_PLAYER_B="", MATCH_PACE=0.05)
    for u in ("zob", "xiaxia"):
        post(host, "/api/register", {"username": u, "password": u})
    fund(server, "zob", "xiaxia")
    session = sit_ready(host, "zob")
    r = {"session": session}
    frames, stop = [], threading.Event()

    def viewer():
        with connect(f"ws://{host}/match/seat") as ws:
            ws.send(json.dumps({"type": "hello", "session": r["session"]}))
            while not stop.is_set():
                try:
                    frames.append(json.loads(ws.recv(timeout=0.5)))
                except TimeoutError:
                    pass

    t = threading.Thread(target=viewer)
    t.start()
    time.sleep(0.3)
    url = f"ws://{host}/match/ws"
    out = {}
    ts = [threading.Thread(target=lambda u=u: out.update({u: example_bot.play(url, None, "", example_bot.decide_random, False, username=u, password=u)}))
          for u in ("zob", "xiaxia")]
    [x.start() for x in ts]
    time.sleep(0.5)
    sit_ready(host, "xiaxia", take=False)
    [x.join(timeout=60) for x in ts]
    time.sleep(0.3)
    stop.set()
    t.join(timeout=5)
    tables = [f["table"] for f in frames if f.get("table")]
    assert tables and all(f["you"] == "A" for f in frames)
    for tb in tables:
        me = tb["seats"].index("A")
        st = tb["state"]
        assert st["players"][me]["hole"] and len(st["players"][me]["hole"]) == 2        # my cards
        if not (st["finished"] and st["result"]["type"] == "showdown"):
            assert st["players"][1 - me]["hole"] is None                                  # never theirs
        assert st["legal"] == {} or st["to_act"] == me                                     # read-only view
    # bad session is rejected
    with connect(f"ws://{host}/match/seat") as ws:
        ws.send(json.dumps({"type": "hello", "session": "nope"}))
        with pytest.raises(websockets.exceptions.ConnectionClosed) as e:
            ws.recv(timeout=5)
    assert e.value.rcvd.code == 4003


def test_web_player_ready_flow_and_admin_controls(server):
    """A person plays from the browser (session login on /match/ws) against a bot; admin ends and restarts."""
    host = server(MATCH_HANDS=0, MATCH_PLAYER_A="", MATCH_PLAYER_B="", MATCH_ACTION_TIME=5)
    for u in ("zob", "xiaxia", "root"):
        post(host, "/api/register", {"username": u, "password": u})
    AccountStore(server.db).set_admin("root", True)
    fund(server, "zob", "xiaxia")
    A = {"username": "root", "password": "root"}
    url = f"ws://{host}/match/ws"
    s_zob = sit_ready(host, "zob")                         # human: seated and ready, but not connected yet
    st = post(host, "/api/admin/state", A)[1]["match"]
    assert not st["started"]

    # xiaxia's bot connects and takes seat B; xiaxia presses ready from the web
    bot_out = {}
    bt = threading.Thread(target=lambda: bot_out.update(r=example_bot.play(url, None, "", example_bot.decide_call, False,
                                                                           username="xiaxia", password="xiaxia")),
                          daemon=True)
    bt.start()
    time.sleep(0.8)
    s_x = post(host, "/api/login", {"username": "xiaxia", "password": "xiaxia"})[1]["session"]
    post(host, "/api/seat/ready", {"session": s_x, "ready": True})
    assert not post(host, "/api/admin/state", A)[1]["match"]["started"]   # zob's browser is not connected yet

    # zob plays from the "browser": hello with the session, then answers action requests
    hands_seen, kinds = set(), set()
    with connect(url) as ws:
        ws.send(json.dumps({"type": "hello", "session": s_zob}))
        deadline = time.time() + 30
        ended_requested = False
        for raw in ws:
            m = json.loads(raw)
            kinds.add(m["type"])
            if m["type"] == "action_request":
                lg = m["state"]["legal"]
                ws.send(json.dumps({"type": "action", "seq": m["seq"], "action": "check" if lg.get("can_check") else "call"}))
            if m["type"] == "hand_end":
                hands_seen.add(m["hand_no"])
                if len(hands_seen) >= 3 and not ended_requested:
                    assert post(host, "/api/seat/ready", {"session": s_zob, "ready": False})[0] == 409   # too late
                    assert post(host, "/api/admin/clear_seat", {**A, "slot": "B"})[0] == 409              # in play
                    assert post(host, "/api/admin/new_match", A)[0] == 409                                # end first
                    code, r = post(host, "/api/admin/end_match", A)
                    assert code == 200
                    ended_requested = True
            if m["type"] == "match_end":
                assert "管理員 root 結束比賽" in m["reason"]
                break
            assert time.time() < deadline
    assert {"welcome", "action_request", "hand_end", "match_end"} <= kinds
    st = post(host, "/api/admin/state", A)[1]["match"]
    assert st["finished"] and st["scoreboard"]["A"]["client"] is None

    # a new match keeps the seats but nobody is ready; the bot is told to reconnect
    code, r = post(host, "/api/admin/new_match", {**A, "hands": 2, "action_time": 7})
    assert code == 200
    st = post(host, "/api/admin/state", A)[1]["match"]
    assert st["match_id"] == r["match_id"] and not st["started"] and st["config"]["action_time"] == 7
    assert st["seats"] == {"A": "zob", "B": "xiaxia"}
    assert not any(v["ready"] for v in st["scoreboard"].values())
    # clearing a seat works between matches
    assert post(host, "/api/admin/clear_seat", {**A, "slot": "B"})[0] == 200
    st = post(host, "/api/admin/state", A)[1]["match"]
    assert st["seats"]["B"] is None
    assert post(host, "/api/admin/new_match", {"username": "zob", "password": "zob"})[0] == 403


def test_admin_can_end_a_match_stuck_on_a_disconnected_bot(server):
    host = server(MATCH_HANDS=0, MATCH_PLAYER_A="", MATCH_PLAYER_B="")
    for u in ("zob", "xiaxia", "root"):
        post(host, "/api/register", {"username": u, "password": u})
    AccountStore(server.db).set_admin("root", True)
    fund(server, "zob", "xiaxia", bb=3000)
    A = {"username": "root", "password": "root"}
    url = f"ws://{host}/match/ws"
    res = {}
    steady = threading.Thread(target=lambda: res.update(x=example_bot.play(url, None, "", example_bot.decide_call, False,
                                                                           username="xiaxia", password="xiaxia")), daemon=True)
    steady.start()

    def quitter():   # plays 3 hands, then the "bot is stopped" in the middle of hand 4
        with connect(url) as ws:
            ws.send(json.dumps({"type": "hello", "username": "zob", "password": "zob"}))
            ended = 0
            for raw in ws:
                m = json.loads(raw)
                if m["type"] == "hand_end":
                    ended = m["hand_no"]
                if m["type"] == "action_request":
                    if ended >= 3:
                        return                      # disconnect while it is our turn
                    lg = m["state"]["legal"]
                    ws.send(json.dumps({"type": "action", "seq": m["seq"], "action": "check" if lg.get("can_check") else "call"}))

    q = threading.Thread(target=quitter, daemon=True)
    q.start()
    time.sleep(0.6)
    sit_ready(host, "zob", take=False)
    sit_ready(host, "xiaxia", take=False)
    q.join(timeout=30)
    time.sleep(1.0)
    st = post(host, "/api/admin/state", A)[1]["match"]
    assert st["started"] and not st["finished"] and st["hand_no"] == 4          # stuck on hand 4
    code, r = post(host, "/api/admin/end_match", A)
    assert code == 200
    steady.join(timeout=10)
    assert res["x"] is not None and "結束比賽" in res["x"]["reason"]          # the connected bot got match_end
    st = post(host, "/api/admin/state", A)[1]["match"]
    assert st["finished"] and st["hand_no"] == 3                                  # hand 4 is void
    hands, summary = [], []
    for line in (server.logs / [f for f in os.listdir(server.logs) if f.endswith("_public.jsonl")][0]).read_text().splitlines():
        d = json.loads(line)
        (hands if d["type"] == "hand" else summary).append(d)
    assert [h["hand_no"] for h in hands] == [1, 2, 3] and summary
    store = AccountStore(server.db)
    zob_net = sum(h["result"]["net"][h["names"].index("zob")] for h in hands)
    assert store.balance("zob") == 300000 + zob_net and store.balance("xiaxia") == 300000 - zob_net
    # now the seats can be cleared
    assert post(host, "/api/admin/clear_seat", {**A, "slot": "A"})[0] == 200
    assert post(host, "/api/admin/clear_seat", {**A, "slot": "B"})[0] == 200
