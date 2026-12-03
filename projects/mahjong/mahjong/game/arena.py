"""Headless competition: python -m mahjong.game.arena --help.

Only this driver owns seeds/full state. Policies receive player_view snapshots.
Fast mode executes the SAME authoritative transition with legal-action and
invariant checks; strict mode additionally exercises submit's rollback adapter.
"""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import math
from pathlib import Path
import statistics
import time
import tracemalloc

from .. import GameEngine, RuleConfig, ScoreConfig, ScoreEngine, Seat, Action, ActionType
from .controllers import CONTROLLERS
from .advanced import StrategicAI, PolicyConfig, wants_orphans


def policy(name, configs):
    if name in configs or name == 'advanced':
        return StrategicAI(PolicyConfig(**configs.get(name, {})))
    if name not in CONTROLLERS or name == 'human':
        raise ValueError('unknown strategy: ' + name)
    return CONTROLLERS[name]


def run_match(job):
    seed, rotation, options = job
    names = options['strategies']
    seats = [names[(s - rotation) % 4] for s in range(4)]
    bots = [policy(n, options['configs']) for n in seats]
    engine = GameEngine(RuleConfig(), ScoreEngine(ScoreConfig(options['base'])), clock=lambda: 0)
    identities = {s: f'bot-{int(s)}' for s in Seat}
    totals = [0] * 4
    records, trace = [], []
    dealer, changes = Seat.EAST, 0
    cpu_start = time.process_time()
    if options.get('memory'):
        tracemalloc.start()
    for hand_index in range(options['max_hands']):
        hand_seed = int.from_bytes(hashlib.sha256(f'{seed}:{hand_index}'.encode()).digest()[:8], 'big')
        state = engine.start_round(identities, dealer, seed=hand_seed, round_id=f'arena-hand-{hand_index}')
        actions = [Counter() for _ in Seat]
        latencies = [[] for _ in Seat]
        orphan_entries = [False] * 4
        intent_keys = {}
        for step in range(1000):
            if state.result:
                break
            # Intent is private, determined from each seat's own projection.
            for s in Seat:
                p = state.players[s]
                if isinstance(bots[s], StrategicAI) and not p.picked_orphans and not p.is_declared_ting:
                    key = (tuple(t.instance_id for t in p.concealed_tiles), len(p.melds))
                    if intent_keys.get(s) == key:
                        continue
                    intent_keys[s] = key
                    v = engine.player_view(s)
                    enabled = wants_orphans(v, int(s), bots[s].config)
                    if p.orphan_pickup_enabled != enabled:
                        engine.set_orphan_pickup(s, enabled, expected_round_id=state.round_id, actor_id=identities[s])
            actor = (next((s for s in Seat if s in state.response_options and s not in state.pending_responses), None)
                     if state.phase.name == 'WAITING_FOR_RESPONSES' else state.current_player)
            if actor is None:
                raise RuntimeError(f'stalled seed={seed} hand={hand_index} step={step}')
            view = engine.player_view(actor)
            view['match_context'] = {'base_score': options['base'], 'totals': totals.copy(),
                'dealer_changes_left': max(0, options['rotations'] * 4 - changes) if options['rotations'] else None}
            began = time.perf_counter()
            decision = bots[actor].choose(view, int(actor))
            elapsed = (time.perf_counter() - began) * 1000
            latencies[actor].append(elapsed)
            if decision is None or decision.action not in view['legal_actions']:
                raise AssertionError('policy returned an unoffered action')
            a = decision.action
            actions[actor][a['type']] += 1
            orphan_entries[actor] |= a['type'] == 'PICK_ORPHAN'
            if options['trace']:
                trace.append({'hand': hand_index, 'seat': int(actor), 'view': view,
                              'action': a, 'reason': decision.reason})
            action = Action(ActionType[a['type']], actor, tuple(a['tile_ids']))
            if options['strict']:
                engine.submit(action, expected_revision=state.revision,
                              expected_round_id=state.round_id, actor_id=identities[actor])
            else:
                # No networking, rollback copies, UI or alternative rules engine.
                engine._execute(action)
                engine.assert_invariants()
                state.revision += 1
        if not state.result:
            raise RuntimeError(f'action limit seed={seed} hand={hand_index}')
        result = state.result
        scores = [int(result.settlement.transfers[s]) for s in Seat]
        assert sum(scores) == 0
        totals = [a + b for a, b in zip(totals, scores)]
        records.append({'scores': scores, 'winner': result.winner, 'source': result.source,
                        'method': result.method, 'patterns': result.patterns, 'turn': state.pickup_cycle,
                        'actions': [dict(a) for a in actions], 'orphan_entries': orphan_entries,
                        'timing': [{'n': len(v), 'sum': sum(v), 'max': max(v, default=0),
                                    'histogram_ms': dict(Counter(math.ceil(t) for t in v)),
                                    'over_200ms': sum(t > 200 for t in v), 'over_2s': sum(t > 2000 for t in v)} for v in latencies]})
        changes += int(dealer != result.next_dealer)
        dealer = result.next_dealer
        if (options['rotations'] and changes >= 4 * options['rotations']) or (
                not options['rotations'] and len(records) >= options['hands']):
            break
    complete = changes >= 4 * options['rotations'] if options['rotations'] else len(records) >= options['hands']
    if not complete:
        raise RuntimeError(f'match hand limit seed={seed}; results are censored, refusing to report as complete')
    peak = tracemalloc.get_traced_memory()[1] if options.get('memory') else None
    if options.get('memory'):
        tracemalloc.stop()
    return {'seed': seed, 'rotation': rotation, 'strategies': seats, 'totals': totals,
            'records': records, 'trace': trace, 'cpu_seconds': time.process_time() - cpu_start,
            'peak_traced_bytes': peak}


def interval(values):
    mean = statistics.mean(values) if values else 0
    error = 1.96 * statistics.stdev(values) / math.sqrt(len(values)) if len(values) > 1 else None
    return {'mean': mean, 'ci95': [mean - error, mean + error] if error is not None else None, 'n': len(values)}


def ratio_interval(pairs):
    """Normal cluster-robust interval for a ratio of totals, by independent seed."""
    numerator = sum(a for a,b in pairs); denominator = sum(b for a,b in pairs)
    mean = numerator / denominator if denominator else 0
    n = len(pairs)
    error = (1.96 * math.sqrt(n/(n-1) * sum((a-mean*b)**2 for a,b in pairs)) / denominator
             if n > 1 and denominator else None)
    return {'mean':mean, 'ci95':[mean-error,mean+error] if error is not None else None, 'n':n}


def summarize(matches):
    summary = {}
    for name in sorted({s for m in matches for s in m['strategies']}):
        rounds = wins = selfdraw = ron = dealt = first = last = entries = orphan_wins = entry_wins = 0
        ranks, match_scores = [], []
        counters = Counter(); timing = Counter(); histogram = Counter(); max_ms = 0
        # Cluster all duplicate seat rotations/opponents under the independent seed.
        clusters = {}
        for m in matches:
            for s, strategy in enumerate(m['strategies']):
                if strategy != name:
                    continue
                total = m['totals'][s]
                rank = 1 + sum(t > total for t in m['totals']) + 0.5 * (m['totals'].count(total) - 1)
                ranks.append(rank); match_scores.append(total)
                first += (1 / m['totals'].count(total)) if total == max(m['totals']) else 0
                last += (1 / m['totals'].count(total)) if total == min(m['totals']) else 0
                cluster = clusters.setdefault(m['seed'], [0, 0, 0, 0, 0, 0, 0, 0])
                cluster[0] += total; cluster[1] += len(m['records']); cluster[2] += 1
                for r in m['records']:
                    rounds += 1
                    counters.update(r['actions'][s]); entries += r['orphan_entries'][s]
                    for k in ('n', 'sum', 'over_200ms', 'over_2s'):
                        timing[k] += r['timing'][s][k]
                    max_ms = max(max_ms, r['timing'][s]['max'])
                    histogram.update({int(k):v for k,v in r['timing'][s].get('histogram_ms',{}).items()})
                    if r['winner'] == s:
                        cluster[3] += 1
                        wins += 1; selfdraw += r['source'] is None; ron += r['source'] is not None
                        cluster[5] += r['scores'][s]; cluster[7] += r['turn']
                        orphan_wins += 'thirteen_orphans' in r['patterns']
                        entry_wins += r['orphan_entries'][s]
                    if r['source'] == s:
                        cluster[4] += 1
                        dealt += 1; cluster[6] -= r['scores'][s]
        quantiles = {}
        if sum(histogram.values()) == timing['n'] and timing['n']:
            for label, q in [('p50',.5),('p95',.95),('p99',.99)]:
                cumulative = 0
                for bound,n in sorted(histogram.items()):
                    cumulative += n
                    if cumulative >= timing['n']*q:
                        quantiles[label] = bound
                        break
        summary[name] = {'seat_rounds': rounds, 'net_per_round': sum(match_scores) / max(1, rounds),
            'seed_cluster_net_per_round': ratio_interval([(c[0],c[1]) for c in clusters.values()]),
            'match_net': ratio_interval([(c[0],c[2]) for c in clusters.values()]),
            'win_rate_ci': ratio_interval([(c[3],c[1]) for c in clusters.values()]),
            'deal_in_rate_ci': ratio_interval([(c[4],c[1]) for c in clusters.values()]), 'average_rank': statistics.mean(ranks),
            'first_rate': first / len(ranks), 'last_rate': last / len(ranks),
            'win_rate': wins / rounds, 'self_draw_rate': selfdraw / rounds, 'ron_rate': ron / rounds,
            'deal_in_rate': dealt / rounds, 'win_net': ratio_interval([(c[5],c[3]) for c in clusters.values()]),
            'deal_in_net_loss': ratio_interval([(c[6],c[4]) for c in clusters.values()]),
            'win_turn': ratio_interval([(c[7],c[3]) for c in clusters.values()]), 'actions_per_round': {k: v / rounds for k, v in counters.items()},
            'orphan_entry_rate': entries / rounds, 'orphan_win_rate': orphan_wins / rounds,
            'orphan_success_per_entry': entry_wins / entries if entries else None,
            'decision_mean_ms': timing['sum'] / max(1, timing['n']), 'decision_max_ms': max_ms,
            'decision_quantile_upper_ms': quantiles, 'decisions': timing['n'], 'over_200ms': timing['over_200ms'], 'over_2s': timing['over_2s']}
    return summary


def replay(path, *, show=False, hand=None, seat=None):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    checked = 0
    for match in data['matches']:
        bots = [policy(n, data['options']['configs']) for n in match['strategies']]
        for row in match['trace']:
            view = row['view']; view['players'] = {int(k): v for k, v in view['players'].items()}
            decision = bots[row['seat']].choose(view, row['seat'])
            if decision.action != row['action']:
                raise AssertionError('decision replay diverged')
            checked += 1
            if show and (hand is None or row['hand'] == hand) and (seat is None or row['seat'] == seat):
                print(json.dumps({'hand':row['hand'], 'seat':row['seat'], 'revision':view['revision'],
                                  'hand_tiles':view['players'][row['seat']]['concealed_tiles'],
                                  'legal_actions':view['legal_actions'], 'action':row['action'],
                                  'reason':row['reason']}, ensure_ascii=False))
    if not checked:
        raise ValueError('record has no decision trace; run with --trace')
    return checked


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--strategies', default='advanced,normal,normal,normal')
    p.add_argument('--matches', type=int, default=4, help='independent seeds; each has four seat rotations')
    p.add_argument('--seed', type=int, default=1000)
    p.add_argument('--hands', type=int, default=1)
    p.add_argument('--rotations', type=int, default=0, help='dealer cycles per match; overrides --hands')
    p.add_argument('--max-hands', type=int, default=1000)
    p.add_argument('--base', type=int, choices=(1, 5), default=1)
    p.add_argument('--workers', type=int, default=1)
    p.add_argument('--configs', type=Path)
    p.add_argument('--output', type=Path, default=Path('work/arena.json'))
    p.add_argument('--trace', action='store_true')
    p.add_argument('--strict', action='store_true')
    p.add_argument('--memory', action='store_true')
    p.add_argument('--replay', type=Path)
    p.add_argument('--show', action='store_true', help='print replay decisions as JSON lines')
    p.add_argument('--replay-hand', type=int)
    p.add_argument('--replay-seat', type=int, choices=range(4))
    args = p.parse_args()
    if args.replay:
        print({'replayed_decisions': replay(args.replay, show=args.show, hand=args.replay_hand, seat=args.replay_seat)}); return
    if min(args.matches, args.hands, args.workers, args.max_hands) < 1 or args.rotations < 0:
        p.error('positive counts and nonnegative rotations required')
    options = vars(args).copy()
    options['strategies'] = args.strategies.split(',')
    if len(options['strategies']) != 4:
        p.error('exactly four strategies required')
    options['configs'] = json.loads(args.configs.read_text()) if args.configs else {}
    for name in options['strategies']:
        policy(name, options['configs'])
    del options['output']; del options['replay']
    jobs = [(args.seed + i, rotation, options) for i in range(args.matches) for rotation in range(4)]
    began = time.perf_counter()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    matches = []
    try:
        if args.workers == 1:
            for job in jobs:
                matches.append(run_match(job))
        else:
            with ProcessPoolExecutor(max_workers=args.workers) as pool:
                for m in pool.map(run_match, jobs):
                    matches.append(m)
    except Exception as exc:
        args.output.with_suffix('.error.json').write_text(json.dumps({'completed': len(matches), 'error': str(exc)}))
        raise
    report = {'schema': 1, 'options': options, 'elapsed_seconds': time.perf_counter() - began,
              'rounds': sum(len(m['records']) for m in matches), 'summary': summarize(matches), 'matches': matches}
    args.output.write_text(json.dumps(report, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k not in ('matches', 'options')}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from multiprocessing import freeze_support
    freeze_support()
    main()
