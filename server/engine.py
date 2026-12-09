"""Heads-up no-limit hold'em engine. Server-authoritative: all cards live here.

Two seats (0 and 1). The button posts the small blind and acts first preflop,
last postflop (standard heads-up rules). Amounts are integer chips; BB = 100 chips.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

from .cards import Deck, card_str
from .evaluator import evaluate, describe

STREETS = ["preflop", "flop", "turn", "river"]


class IllegalAction(ValueError):
    pass


@dataclass
class Player:
    name: str
    stack: int
    hole: list[int] = field(default_factory=list)
    committed: int = 0      # chips put in on the current street
    contributed: int = 0    # chips put in during the whole hand
    folded: bool = False
    acted: bool = False     # has acted on the current street since the last raise

    @property
    def all_in(self) -> bool:
        return self.stack == 0 and not self.folded


class Hand:
    def __init__(self, stacks: list[int], button: int, sb: int = 50, bb: int = 100,
                 names: tuple[str, str] = ("你", "BOT"), rng: random.Random | None = None):
        self.sb, self.bb = sb, bb
        self.button = button
        self.players = [Player(names[i], stacks[i]) for i in range(2)]
        self.deck = Deck(rng)
        self.board: list[int] = []
        self.street = 0
        self.log: list[dict] = []
        self.finished = False
        self.result: dict | None = None
        self.last_raise_size = bb
        self.notes: list[str] = []  # bot reasoning, revealed only after the hand

        for p in self.players:
            p.hole = self.deck.deal(2)
        sb_seat, bb_seat = button, 1 - button
        self._post(sb_seat, sb, "小盲")
        self._post(bb_seat, bb, "大盲")
        self.to_act = sb_seat
        # If someone is all-in from the blinds, the action may already be closed.
        self._advance_if_needed()

    # ---------- helpers ----------
    def _post(self, seat: int, amount: int, label: str) -> None:
        p = self.players[seat]
        amt = min(amount, p.stack)
        p.stack -= amt
        p.committed += amt
        p.contributed += amt
        self.log.append({"street": "preflop", "seat": seat, "action": "post", "label": label, "amount": amt})

    @property
    def pot(self) -> int:
        return sum(p.contributed for p in self.players)

    @property
    def current_bet(self) -> int:
        return max(p.committed for p in self.players)

    def legal(self, seat: int | None = None) -> dict:
        seat = self.to_act if seat is None else seat
        if self.finished or seat != self.to_act:
            return {}
        me, opp = self.players[seat], self.players[1 - seat]
        to_call = min(self.current_bet - me.committed, me.stack)
        my_max = me.committed + me.stack
        opp_max = opp.committed + opp.stack
        cap = min(my_max, opp_max)  # never bet more than the opponent can match
        can_raise = (not opp.all_in) and me.stack > to_call and cap > self.current_bet
        min_raise_to = min(self.current_bet + self.last_raise_size, cap)
        return {
            "can_fold": to_call > 0,
            "can_check": to_call == 0,
            "to_call": to_call,
            "can_raise": can_raise,
            "min_raise_to": min_raise_to if can_raise else None,
            "max_raise_to": cap if can_raise else None,
            "is_bet": self.current_bet == 0,
        }

    # ---------- actions ----------
    def act(self, seat: int, action: str, amount: int | None = None) -> None:
        if self.finished:
            raise IllegalAction("牌局已結束")
        if seat != self.to_act:
            raise IllegalAction("還沒輪到你")
        lg = self.legal(seat)
        me = self.players[seat]
        st = STREETS[self.street]

        if action == "fold":
            if not lg["can_fold"]:
                raise IllegalAction("不需要棄牌，可以過牌")
            me.folded = True
            self.log.append({"street": st, "seat": seat, "action": "fold"})
            self._finish_fold(winner=1 - seat)
            return

        if action == "check":
            if not lg["can_check"]:
                raise IllegalAction("面對下注不能過牌")
            me.acted = True
            self.log.append({"street": st, "seat": seat, "action": "check"})

        elif action == "call":
            if lg["to_call"] <= 0:
                raise IllegalAction("沒有需要跟注的金額")
            amt = lg["to_call"]
            self._put(me, amt)
            me.acted = True
            self.log.append({"street": st, "seat": seat, "action": "call", "amount": amt, "all_in": me.all_in})

        elif action == "raise":
            if not lg["can_raise"]:
                raise IllegalAction("現在不能加注")
            if amount is None:
                raise IllegalAction("需要加注金額")
            amount = int(amount)
            if amount > lg["max_raise_to"] or amount < lg["min_raise_to"]:
                raise IllegalAction(f"加注金額需介於 {lg['min_raise_to']} 與 {lg['max_raise_to']}")
            prev_bet = self.current_bet
            self._put(me, amount - me.committed)
            raise_size = amount - prev_bet
            if raise_size >= self.last_raise_size:
                self.last_raise_size = raise_size
            me.acted = True
            self.players[1 - seat].acted = False
            self.log.append({"street": st, "seat": seat, "action": "bet" if prev_bet == 0 else "raise",
                             "amount": amount, "all_in": me.all_in})
        else:
            raise IllegalAction(f"未知動作 {action}")

        self.to_act = 1 - seat
        self._advance_if_needed()

    def _put(self, p: Player, amt: int) -> None:
        amt = min(amt, p.stack)
        p.stack -= amt
        p.committed += amt
        p.contributed += amt

    # ---------- flow ----------
    def _street_closed(self) -> bool:
        a, b = self.players
        bets_equal = a.committed == b.committed
        for p in self.players:
            if p.all_in:
                continue
            opp = self.players[1 - self.players.index(p)]
            if not p.acted and not (opp.all_in and p.committed >= opp.committed):
                return False
        if bets_equal:
            return True
        # Unequal bets are only fine if the smaller one is all-in.
        small = a if a.committed < b.committed else b
        return small.all_in

    def _advance_if_needed(self) -> None:
        while not self.finished and self._street_closed():
            if any(p.all_in for p in self.players) or self.street == 3:
                self._runout_and_showdown()
                return
            self._next_street()
        # Skip a player who has no decision left (all-in).
        if not self.finished and self.players[self.to_act].all_in:
            self.to_act = 1 - self.to_act

    def _next_street(self) -> None:
        self.street += 1
        for p in self.players:
            p.committed = 0
            p.acted = False
        self.last_raise_size = self.bb
        self.board += self.deck.deal(3 if self.street == 1 else 1)
        self.log.append({"street": STREETS[self.street], "action": "deal",
                         "cards": [card_str(c) for c in self.board]})
        self.to_act = 1 - self.button  # out of position acts first postflop

    def _refund_uncalled(self) -> None:
        a, b = self.players
        diff = a.contributed - b.contributed
        if diff:
            p = a if diff > 0 else b
            p.contributed -= abs(diff)
            p.stack += abs(diff)

    def _finish_fold(self, winner: int) -> None:
        self._refund_uncalled()
        pot = self.pot
        self.players[winner].stack += pot
        self.finished = True
        self.result = {"type": "fold", "winners": [winner], "pot": pot,
                       "net": self._net(winner_shares={winner: pot})}

    def _runout_and_showdown(self) -> None:
        self._refund_uncalled()
        while len(self.board) < 5:
            self.street = min(self.street + 1, 3)
            self.board += self.deck.deal(3 if len(self.board) == 0 else 1)
            self.log.append({"street": STREETS[self.street], "action": "deal",
                             "cards": [card_str(c) for c in self.board]})
        scores = [evaluate(p.hole + self.board) for p in self.players]
        pot = self.pot
        if scores[0] > scores[1]:
            shares = {0: pot}
        elif scores[1] > scores[0]:
            shares = {1: pot}
        else:
            half = pot // 2
            odd = pot - 2 * half
            # Odd chip goes to the out-of-position player (big blind).
            shares = {0: half, 1: half}
            shares[1 - self.button] += odd
        for seat, amt in shares.items():
            self.players[seat].stack += amt
        self.finished = True
        self.result = {
            "type": "showdown",
            "winners": [s for s, v in shares.items() if v * 2 >= pot],
            "pot": pot,
            "hands": [describe(s) for s in scores],
            "net": self._net(shares),
        }

    def _net(self, winner_shares: dict[int, int]) -> list[int]:
        return [winner_shares.get(i, 0) - self.players[i].contributed for i in range(2)]

    # ---------- views ----------
    def view(self, seat: int) -> dict:
        """What `seat` is allowed to see. Opponent cards only at showdown."""
        showdown = self.finished and self.result and self.result["type"] == "showdown"
        players = []
        for i, p in enumerate(self.players):
            visible = i == seat or showdown
            players.append({
                "name": p.name,
                "stack": p.stack,
                "committed": p.committed,
                "folded": p.folded,
                "all_in": p.all_in,
                "hole": [card_str(c) for c in p.hole] if visible else None,
            })
        return {
            "street": STREETS[self.street],
            "board": [card_str(c) for c in self.board],
            "pot": self.pot,
            "button": self.button,
            "to_act": None if self.finished else self.to_act,
            "players": players,
            "legal": self.legal(seat) if not self.finished else {},
            "log": self.log,
            "finished": self.finished,
            "result": self.result,
            "bb": self.bb,
        }

    def history(self) -> dict:
        """Full record for the hand-history file (server side only)."""
        return {
            "button": self.button,
            "players": [{"name": p.name, "hole": [card_str(c) for c in p.hole]} for p in self.players],
            "board": [card_str(c) for c in self.board],
            "log": self.log,
            "result": self.result,
            "bot_notes": self.notes,
        }
