"""Qingque value policy. This module accepts detached seat projections only.

No engine, wall, seed, transport or opponent private object is accessible here.
Bounded deterministic work (not wall-clock cutoffs) keeps replay reproducible.
"""
from collections import Counter
from dataclasses import dataclass
from math import exp

from .controllers import Decision, _distance
from .visibility import visible_remaining
from ..solver.thirteen_orphans import ORPHANS


@dataclass(frozen=True)
class PolicyConfig:
    structural_dp: bool = True
    efficiency: float = 1.0
    defense: float = 1.0
    gold_gate: float = 1.0
    match_strategy: float = 1.0
    search_nodes: int = 0
    orphan_margin: float = 0.0

    def __post_init__(self):
        if type(self.structural_dp) is not bool:
            raise ValueError('structural_dp must be boolean')
        if type(self.search_nodes) is not int or not 0 <= self.search_nodes <= 512:
            raise ValueError('search_nodes must be 0..512')
        for name in ('efficiency', 'defense', 'gold_gate', 'match_strategy', 'orphan_margin'):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not -10 <= value <= 10:
                raise ValueError('invalid policy weight')


from ..solver.distance import distance


def wants_orphans(view, seat, config=PolicyConfig(), quad_pairs=True):
    own = view['players'][seat]
    if own['picked_orphans'] or own['declared_ting'] or own['melds']:
        return False
    gold = view['gold_tile_type']
    if gold is None:
        return False
    counts = Counter(t['type'] for t in own['concealed_tiles'])
    numbers = tuple(counts[k] for k in range(34))
    orphan = distance(numbers, 0, gold, True, quad_pairs)
    regular = distance(numbers, 0, gold, False, quad_pairs)
    # Picking is irreversible, so require a near route and competitive distance.
    return orphan <= 3 and orphan <= regular + config.orphan_margin


class StrategicAI:
    def __init__(self, config=None):
        self.config = config or PolicyConfig()

    def choose(self, view, seat, *, quad_pairs=True):
        actions = view['legal_actions']
        if not actions:
            return None
        for action in actions:
            if action['type'] in ('HU', 'ROLL_DICE'):
                return Decision(action, '执行合法胡牌' if action['type'] == 'HU' else '庄家掷骰')
        if len(actions) == 1:
            return Decision(actions[0], '唯一合法操作；可见有效牌无需比较')
        cfg = self.config
        shape_distance = distance if cfg.structural_dp else _distance
        own = view['players'][seat]
        hand = {t['id']: t['type'] for t in own['concealed_tiles']}
        fixed = Counter(own['picked_orphans'])
        cards = Counter((*hand.values(), *own['picked_orphans']))
        gold = view['gold_tile_type']
        unseen = visible_remaining(view, seat)
        unknown = max(1, sum(unseen))
        turns = max(1, (view['normal_tiles_remaining'] or 0) / 4)
        melds = len(own['melds'])
        locked = bool(own['picked_orphans'])
        public = view.get('match_context', {})
        base = public.get('base_score', 1)
        totals = public.get('totals', [0] * 4)
        changes_left = public.get('dealer_changes_left')
        risk = 1.0
        if changes_left is not None and changes_left <= 4:
            gap = totals[seat] - max(totals[s] for s in range(4) if s != seat)
            risk += cfg.match_strategy * max(-0.5, min(0.6, gap / (20 * base)))

        def danger(kind, declared):
            if not cfg.defense:
                return 0.0
            loss = 0.0
            for other, p in view['players'].items():
                if other == seat or not p['declared_ting']:
                    continue  # Undeclared players cannot win in this ruleset.
                if p['picked_orphans'] and kind not in ORPHANS and kind != gold:
                    continue
                # No furiten: previous discards reduce a prior, never prove safety.
                copies = unseen[kind]
                probability = (0.025 + 0.012 * copies) if kind < 27 else 0.012 * copies
                if kind < 27 and 2 <= kind % 9 <= 6:
                    probability *= 1.25
                if any(d['seat'] == other and d['type'] == kind for d in view['discards']):
                    probability *= 0.65
                if p['picked_orphans']:
                    probability = 0.12 if kind not in p['picked_orphans'] else 0.025
                # Marginal source penalty plus accelerating an opponent's win.
                payment = base * (2 if view['dealer'] in (other, seat) else 1) + 5 * p['shelf_count']
                loss += probability * (payment + (0 if declared else 5))
            return loss * cfg.defense * risk

        cache = {}
        def evaluate(numbers, sets, route, shelf, declared):
            key = (numbers, sets, route, shelf, declared)
            if key in cache:
                return cache[key]
            d = shape_distance(numbers, sets, gold, route, quad_pairs)
            effective = 0
            if cfg.efficiency:
                for tile, count in enumerate(unseen):
                    if count and numbers[tile] < 4:
                        after = list(numbers)
                        after[tile] += 1
                        if shape_distance(tuple(after), sets, gold, route, quad_pairs) < d:
                            effective += count
            # Smooth race probability surrogate, explicitly not a calibrated posterior.
            speed = (0.12 + effective / unknown) * max(1, turns) / max(1, d + 1)
            probability = (1 - exp(-speed)) * exp(-0.85 * max(0, d))
            reward = base * (6 if seat == view['dealer'] else 4.5) + 15 * shelf
            value = probability * reward - 2.8 * d + cfg.efficiency * effective * 0.055
            if not shelf and (numbers[gold] or any(gold in m['tiles'] for m in own['melds'])):
                value -= cfg.gold_gate * (4.5 + 2 / max(1, d + 1))
            if declared:
                value += 1.5 + probability * 2
            cache[key] = (value, d, effective)
            return cache[key]

        candidates = []
        seen_actions = set()
        for action in actions:
            kind, ids = action['type'], action['tile_ids']
            signature = (kind, tuple(sorted(hand[i] for i in ids)))
            if signature in seen_actions:
                continue
            seen_actions.add(signature)
            remaining = cards.copy()
            remaining.subtract(hand[i] for i in ids)
            sets = melds + (kind in ('CHI', 'PENG', 'AN_GANG', 'MING_GANG'))
            route = locked or kind == 'PICK_ORPHAN'
            shelf = own['shelf_count'] + (kind == 'SHELVE_GOLD')
            declared = own['declared_ting'] or kind == 'DECLARE_TING'
            if kind == 'PICK_ORPHAN':
                remaining[view['pending_claim']['tile_type']] += 1
            variants = [tuple(remaining[t] for t in range(34))]
            if kind in ('CHI', 'PENG', 'PICK_ORPHAN'):
                variants = []
                for tile in sorted({hand[i] for i in hand if i not in ids} - {gold}):
                    after = remaining.copy()
                    after[tile] -= 1
                    variants.append(tuple(after[t] for t in range(34)))
            if not variants:
                continue
            numbers = max(variants, key=lambda n: evaluate(n, sets, route, shelf, declared)[0])
            value, d, effective = evaluate(numbers, sets, route, shelf, declared)
            if kind in ('AN_GANG', 'MING_GANG', 'BU_GANG'):
                value += 6 if kind == 'AN_GANG' else 3
            if kind in ('DISCARD', 'BU_GANG'):
                value -= danger(hand[ids[0]], declared)
            if kind in ('CHI', 'PENG'):
                value -= 0.25  # Lost flexibility, not a fictitious closed-hand bonus.
            if kind == 'PASS':
                value += 0.05
            candidates.append([value, action, numbers, sets, route, shelf, declared, d, effective])

        # Deterministic two-step improvement search on the top three candidates.
        # Enumerate legal unseen draws, remove one copy, then choose a next discard.
        # This is own-hand expectimax, not sampling a real or imagined hidden state.
        candidates.sort(key=lambda c: -c[0])
        nodes = 0
        if cfg.search_nodes:
            for c in candidates[:3]:
                limit = nodes + cfg.search_nodes // min(3, len(candidates))
                if c[6] or c[7] > 2:
                    continue
                gain = weight = 0.0
                for draw in sorted(range(34), key=lambda t: (-unseen[t], t)):
                    if not unseen[draw] or c[2][draw] == 4 or nodes >= limit:
                        continue
                    after = list(c[2]); after[draw] += 1
                    frontier = sum(count > fixed[tile] and tile != gold for tile, count in enumerate(after))
                    if nodes + frontier > limit:
                        break
                    best = c[0]
                    for discard, count in enumerate(after):
                        if count > fixed[discard] and discard != gold:
                            child = after.copy(); child[discard] -= 1
                            dd = shape_distance(tuple(child), c[3], gold, c[4], quad_pairs)
                            best = max(best, c[0] + (c[7] - dd) * 2.8)
                            nodes += 1
                    gain += (best - c[0]) * unseen[draw]
                    weight += unseen[draw]
                if weight:
                    c[0] += 0.4 * gain / weight
        selected = max(candidates, key=lambda c: c[0])
        return Decision(selected[1], f'收益估计 {selected[0]:.2f}，向听估计 {selected[7]}，'
                        f'可见有效牌 {selected[8]}，搜索节点 {nodes}')
