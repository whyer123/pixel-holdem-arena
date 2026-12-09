"""Card representation: ints 0..51, rank = c // 4 (0 = deuce .. 12 = ace), suit = c % 4."""
import random

RANKS = "23456789TJQKA"
SUITS = "shdc"  # spades, hearts, diamonds, clubs


def rank(c: int) -> int:
    return c // 4


def suit(c: int) -> int:
    return c % 4


def card_str(c: int) -> str:
    return RANKS[rank(c)] + SUITS[suit(c)]


def parse(s: str) -> int:
    return RANKS.index(s[0].upper()) * 4 + SUITS.index(s[1].lower())


def parse_many(s: str) -> list[int]:
    return [parse(x) for x in s.split()]


class Deck:
    def __init__(self, rng: random.Random | None = None):
        self.rng = rng or random.SystemRandom()
        self.cards = list(range(52))
        self.rng.shuffle(self.cards)

    def deal(self, n: int = 1) -> list[int]:
        out, self.cards = self.cards[:n], self.cards[n:]
        return out
