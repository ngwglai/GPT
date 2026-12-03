"""Structural completion distance with wildcards and optional discards.

Shared by the advanced policy and a sound rejection prefilter for exact waits.
The original group's enumeration is retained byte-for-byte except its name.
"""
from functools import lru_cache
from .thirteen_orphans import ORPHANS

@lru_cache(maxsize=24_000)
def groups(counts: tuple[int, ...], suited: bool) -> frozenset[tuple[int, int, int]]:
    """Enumerate the local complete sets, incomplete sets and candidate pair."""
    i = next((i for i, count in enumerate(counts) if count), None)
    if i is None:
        return frozenset({(0, 0, 0)})
    options = [((i,), (0, 0, 0))]
    if counts[i] >= 2:
        options += [((i, i), (0, 1, 0)), ((i, i), (0, 0, 1))]
    if counts[i] >= 3:
        options.append(((i, i, i), (1, 0, 0)))
    if suited:
        for gap in (1, 2):
            if i + gap < len(counts) and counts[i + gap]:
                options.append(((i, i + gap), (0, 1, 0)))
        if i <= 6 and counts[i + 1] and counts[i + 2]:
            options.append(((i, i + 1, i + 2), (1, 0, 0)))
    states = set()
    for tiles, (sets, incomplete, pair) in options:
        rest = list(counts)
        for tile in tiles:
            rest[tile] -= 1
        for m, t, p in groups(tuple(rest), suited):
            if p + pair <= 1:
                states.add((m + sets, t + incomplete, p + pair))
    return frozenset(states)


@lru_cache(maxsize=60_000)
def distance(counts, melds, gold, locked, quad_pairs):
    """Minimum abstract additions minus one, allowing discards and wildcards.

    Enumerate suit decompositions, then allocate real singletons to incomplete
    blocks. Unlike subtracting gold from ordinary shanten, this accounts for
    missing singleton blocks when several tiles are wild. Four-copy availability
    is handled separately by effective draws, not by this structural distance.
    """
    tiles = list(counts)
    wild = tiles[gold]
    tiles[gold] = 0
    orphan_used = sum(tiles[k] > 0 for k in ORPHANS) + any(tiles[k] >= 2 for k in ORPHANS)
    orphan = max(-1, 13 - orphan_used - wild)
    if locked:
        return max(orphan, 13 - sum(counts))
    states = {(0, 0, 0)}
    for begin, end in ((0, 9), (9, 18), (18, 27), (27, 34)):
        options = groups(tuple(tiles[begin:end]), begin != 27)
        states = {(m + m2, t + t2, p + p2) for m,t,p in states for m2,t2,p2 in options
                  if m + m2 + melds <= 4 and p + p2 <= 1}
    real = sum(tiles)
    target = 14 - 3 * melds
    best = target - 1
    for m, t, pair in states:
        if t > 4 - melds - m:
            continue  # Another partition can retain excess blocks as singles.
        single = real - 3*m - 2*t - 2*pair
        occupied = 3*m + 2*t + 2*pair + min(single, 4 - melds - m - t + 1 - pair)
        best = min(best, target - occupied - wild - 1)
    if not melds:
        pairs = sum(n // 2 if quad_pairs else n >= 2 for n in tiles)
        singles = sum(n % 2 if quad_pairs else n == 1 for n in tiles)
        pair_missing = 14 - 2*pairs - min(singles, 7-pairs) - wild - 1
        best = min(best, pair_missing, orphan)
    return max(-1, best, target - sum(counts) - 1)

