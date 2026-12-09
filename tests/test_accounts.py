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
    time.sleep(2.5)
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
    assert post(host, "/api/login", {"username": "root", "password": "root"})[1]["seat"] is None   # admins don't take seats
    assert post(host, "/api/login", {"username": "zob", "password": "zob"})[1]["seat"] == "A"
    assert post(host, "/api/login", {"username": "zob", "password": "zob"})[1]["seat"] == "A"       # same seat again
    assert post(host, "/api/login", {"username": "xiaxia", "password": "xiaxia"})[1]["seat"] == "B"
    assert post(host, "/api/login", {"username": "carol", "password": "carol"})[1]["seat"] is None  # full
    fund(server, "zob", "xiaxia")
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
    [t.join(timeout=60) for t in ts]
    assert out["zob"]["hands"] == 2
    assert {out["zob"]["players"]["A"]["name"], out["zob"]["players"]["B"]["name"]} == {"zob", "xiaxia"}


def test_seat_view_shows_only_own_cards(server):
    host = server(MATCH_HANDS=6, MATCH_PLAYER_A="", MATCH_PLAYER_B="", MATCH_PACE=0.05)
    for u in ("zob", "xiaxia"):
        post(host, "/api/register", {"username": u, "password": u})
    fund(server, "zob", "xiaxia")
    code, r = post(host, "/api/login", {"username": "zob", "password": "zob"})
    assert r["seat"] == "A" and r["session"]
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
