"""Hand evaluator for 5-7 cards. Returns a tuple that compares correctly: higher is better."""
from .cards import rank, suit

HIGH_CARD, PAIR, TWO_PAIR, TRIPS, STRAIGHT, FLUSH, FULL_HOUSE, QUADS, STRAIGHT_FLUSH = range(9)

CATEGORY_ZH = ["高牌", "一對", "兩對", "三條", "順子", "同花", "葫蘆", "四條", "同花順"]


def _straight_high(rank_set: set[int]) -> int:
    """Highest card of the best straight in rank_set, or -1. Handles the A-2-3-4-5 wheel."""
    for hi in range(12, 3, -1):
        if all((hi - k) in rank_set for k in range(5)):
            return hi
    if {12, 0, 1, 2, 3} <= rank_set:
        return 3
    return -1


def evaluate(cards: list[int]) -> tuple:
    counts = [0] * 13
    suit_cards: list[list[int]] = [[], [], [], []]
    for c in cards:
        counts[rank(c)] += 1
        suit_cards[suit(c)].append(rank(c))

    # Flush / straight flush
    for sc in suit_cards:
        if len(sc) >= 5:
            sf = _straight_high(set(sc))
            if sf >= 0:
                return (STRAIGHT_FLUSH, sf)
            flush = (FLUSH, *sorted(sc, reverse=True)[:5])
            break
    else:
        flush = None

    quads = [r for r in range(12, -1, -1) if counts[r] == 4]
    trips = [r for r in range(12, -1, -1) if counts[r] == 3]
    pairs = [r for r in range(12, -1, -1) if counts[r] == 2]

    if quads:
        q = quads[0]
        kicker = max(r for r in range(13) if counts[r] and r != q)
        return (QUADS, q, kicker)
    if trips and (len(trips) >= 2 or pairs):
        t = trips[0]
        p = max(trips[1:] + pairs)
        return (FULL_HOUSE, t, p)
    if flush:
        return flush
    st = _straight_high({r for r in range(13) if counts[r]})
    if st >= 0:
        return (STRAIGHT, st)
    singles = [r for r in range(12, -1, -1) if counts[r] == 1]
    if trips:
        return (TRIPS, trips[0], *singles[:2])
    if len(pairs) >= 2:
        p1, p2 = pairs[0], pairs[1]
        kicker = max(r for r in range(13) if counts[r] and r not in (p1, p2))
        return (TWO_PAIR, p1, p2, kicker)
    if pairs:
        return (PAIR, pairs[0], *singles[:3])
    return (HIGH_CARD, *singles[:5])


def describe(score: tuple) -> str:
    if score[0] == STRAIGHT_FLUSH and score[1] == 12:
        return "皇家同花順"
    return CATEGORY_ZH[score[0]]
