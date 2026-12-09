import itertools
import random

import pytest

from server.cards import parse_many
from server.engine import Hand, IllegalAction
from server.evaluator import evaluate, describe


def ev(s):
    return evaluate(parse_many(s))


# ---------------- evaluator ----------------
def test_categories():
    assert describe(ev("As Ks Qs Js Ts 2d 3c")) == "皇家同花順"
    assert describe(ev("5s 4s 3s 2s As Kd Kc")) == "同花順"
    assert describe(ev("9h 9d 9s 9c 2d 3c 4h")) == "四條"
    assert describe(ev("9h 9d 9s 2c 2d 3c 4h")) == "葫蘆"
    assert describe(ev("9h 9d 9s 2c 2d 2h 4h")) == "葫蘆"
    assert describe(ev("Ah 9h 7h 4h 2h Kd Kc")) == "同花"
    assert describe(ev("Ah 2d 3c 4h 5s Kd Qc")) == "順子"
    assert describe(ev("9h 9d 9s Ac 2d 3c 4h")) == "三條"
    assert describe(ev("9h 9d 2s 2c Ad 3c 4h")) == "兩對"
    assert describe(ev("9h 9d 2s 7c Ad 3c 4h")) == "一對"
    assert describe(ev("9h Td 2s 7c Ad 3c 4h")) == "高牌"


def test_orderings():
    assert ev("Ah 2d 3c 4h 5s Kd Qc") < ev("2h 3d 4c 5h 6s Kd Qc")  # wheel < six-high straight
    assert ev("Ts Js Qs Ks As 2c 3c") > ev("9s Ts Js Qs Ks 2c 3c")
    assert ev("Ah Ad Kc Kd 2s 3c 4h") > ev("Ah Ad Qc Qd Js Tc 9h")  # AAKK > AAQQ
    assert ev("Ah Ad Kc Kd Qs Qc 4h")[1:] == (12, 11, 10)  # three pairs: best two + kicker Q
    assert ev("Ah Ad 7c 7d Ks 3c 4h") > ev("Ah Ad 7c 7d Qs 3c 4h")  # kicker matters
    assert ev("Kh Kd Kc Qd Qs 2c 2h") == ev("Kh Kd Kc Qd Qs 3c 3h")  # full house same


def test_flush_beats_straight_and_picks_top_five():
    assert ev("2h 4h 6h 8h Th Qh 3d") == ev("4h 6h 8h Th Qh 3d 5c")
    assert ev("2h 4h 6h 8h Th 7c 9d") > ev("5c 6d 7h 8s 9c 2d 3d")


# ---------------- engine ----------------
def total(h):
    return sum(p.stack + p.contributed for p in h.players) if not h.finished else sum(p.stack for p in h.players)


def test_blinds_and_preflop_order():
    h = Hand([10000, 10000], button=0, rng=random.Random(1))
    assert h.to_act == 0  # SB/button first preflop
    assert h.players[0].committed == 50 and h.players[1].committed == 100
    h.act(0, "call")
    assert not h.finished and h.to_act == 1 and h.street == 0  # BB option
    h.act(1, "check")
    assert h.street == 1 and len(h.board) == 3 and h.to_act == 1  # BB first postflop


def test_min_raise_rules():
    h = Hand([10000, 10000], button=0, rng=random.Random(2))
    lg = h.legal()
    assert lg["min_raise_to"] == 200 and lg["max_raise_to"] == 10000
    with pytest.raises(IllegalAction):
        h.act(0, "raise", 150)
    h.act(0, "raise", 300)  # raise size 200
    assert h.legal()["min_raise_to"] == 500
    with pytest.raises(IllegalAction):
        h.act(1, "check")
    h.act(1, "raise", 900)
    assert h.legal()["min_raise_to"] == 1500


def test_fold_awards_pot():
    h = Hand([10000, 10000], button=1, rng=random.Random(3))
    h.act(1, "raise", 250)
    h.act(0, "fold")
    assert h.finished and h.players[1].stack == 10100 and h.players[0].stack == 9900
    assert h.result["net"] == [-100, 100]


def test_all_in_runout_and_uncalled_refund():
    h = Hand([10000, 3000], button=0, rng=random.Random(4))
    lg = h.legal()
    assert lg["max_raise_to"] == 3000  # capped at what the opponent can match
    h.act(0, "raise", 3000)
    h.act(1, "call")
    assert h.finished and len(h.board) == 5
    assert sum(p.stack for p in h.players) == 13000


def test_short_blind_all_in():
    h = Hand([10000, 30], button=0, rng=random.Random(5))  # BB can only post 30
    assert h.finished  # SB already covers it; uncalled 20 refunded
    assert sum(p.stack for p in h.players) == 10030


def test_wrong_turn_rejected():
    h = Hand([10000, 10000], button=0, rng=random.Random(6))
    with pytest.raises(IllegalAction):
        h.act(1, "check")


def test_view_hides_opponent_cards():
    h = Hand([10000, 10000], button=0, rng=random.Random(7))
    v = h.view(0)
    assert v["players"][0]["hole"] and v["players"][1]["hole"] is None
    assert "deck" not in str(v.keys())


@pytest.mark.parametrize("seed", range(300))
def test_random_play_conserves_chips(seed):
    rng = random.Random(seed)
    stacks = [rng.choice([500, 2000, 10000, 25000]), rng.choice([150, 3000, 10000])]
    h = Hand(stacks[:], button=seed % 2, rng=rng)
    steps = 0
    while not h.finished:
        lg = h.legal()
        opts = []
        if lg["can_check"]:
            opts.append(("check", None))
        if lg["can_fold"]:
            opts += [("fold", None), ("call", None), ("call", None)]
        if lg["can_raise"]:
            opts.append(("raise", rng.randint(lg["min_raise_to"], lg["max_raise_to"])))
        a, amt = rng.choice(opts)
        h.act(h.to_act, a, amt)
        steps += 1
        assert steps < 100
    assert sum(p.stack for p in h.players) == sum(stacks)
    assert sum(h.result["net"]) == 0
