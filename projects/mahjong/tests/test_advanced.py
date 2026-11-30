import copy
import json
from pathlib import Path
import tempfile
import unittest

from mahjong import GameEngine, RuleConfig, Seat
from mahjong.game.advanced import StrategicAI, PolicyConfig, distance, wants_orphans
from mahjong.game.arena import run_match, replay, summarize
from mahjong.game.controllers import CONTROLLERS
from mahjong.solver.thirteen_orphans import ORPHANS


class AdvancedTests(unittest.TestCase):
    def engine(self, seed=42):
        engine = GameEngine(RuleConfig())
        engine.start_round({s: f'bot-{int(s)}' for s in Seat}, seed=seed, round_id='same-observation')
        return engine

    def test_hidden_hands_wall_seed_do_not_change_input_or_decision(self):
        for seed in range(12):
            engine = self.engine(seed)
            original = engine.player_view(Seat.EAST)
            decision = StrategicAI().choose(original, 0)
            for shift in range(3):
                other = copy.deepcopy(engine)
                s = other.state
                s.shuffle_seed = 999999 + shift
                a, b = s.players[Seat.SOUTH], s.players[Seat.WEST]
                a.concealed_tiles[shift], b.concealed_tiles[shift] = b.concealed_tiles[shift], a.concealed_tiles[shift]
                slots = [slot for slot in s.wall.slots if not slot.drawn and not slot.is_gold_indicator]
                slots[shift].tile, slots[-1-shift].tile = slots[-1-shift].tile, slots[shift].tile
                other.assert_invariants()
                view = other.player_view(Seat.EAST)
                self.assertEqual(original, view)
                self.assertEqual(decision, StrategicAI().choose(view, 0))
            self.assertEqual(original, engine.player_view(Seat.EAST))

    def test_completed_shapes_use_actual_wildcard_rules(self):
        def counts(types):
            return tuple(types.count(t) for t in range(34))
        self.assertEqual(distance(counts([0,0,0,1,2,3,9,10,11,18,19,20,27,27]),0,33,False,True), -1)
        self.assertEqual(distance(counts(list(ORPHANS)+[33]),0,33,True,True), -1)
        self.assertGreaterEqual(distance(counts([0]*4+[1]*4+[2]*4+[3,33]),0,33,True,True), 0)

    def test_old_advanced_is_preserved(self):
        self.assertTrue(CONTROLLERS['legacy_advanced'].advanced)
        self.assertFalse(CONTROLLERS['normal'].advanced)

    def test_configs_reject_unbounded_or_nonfinite_work(self):
        for args in ({'search_nodes':513}, {'search_nodes':-1}, {'defense':float('nan')}):
            with self.assertRaises(ValueError):
                PolicyConfig(**args)

    def test_fast_and_transactional_engine_match_and_trace_replays(self):
        options = {'strategies':['advanced','normal','legacy_advanced','easy'], 'configs':{},
                   'base':5, 'max_hands':10, 'rotations':0, 'hands':2, 'trace':True, 'strict':False}
        fast = run_match((83, 2, options))
        strict = run_match((83, 2, {**options,'strict':True}))
        self.assertEqual(fast['totals'], strict['totals'])
        self.assertEqual(fast['trace'], strict['trace'])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'trace.json'
            path.write_text(json.dumps({'options':options,'matches':[fast]}))
            self.assertEqual(replay(path), len(fast['trace']))
        self.assertEqual(sum(fast['totals']),0)
        summary = summarize([fast])
        self.assertEqual(set(summary),set(options['strategies']))

    def test_public_match_context_in_live_ticket(self):
        from web_server import LocalTable
        table = LocalTable(seed=42, base_score=5)
        table.rotation_limit = 2
        table.set_control(seat=Seat.EAST, round_id=table.engine.state.round_id,mode='advanced')
        context = table.ai_ticket().view['match_context']
        self.assertEqual(context, {'base_score':5,'totals':[0]*4,'dealer_changes_left':8})


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_policy_failure_falls_back_without_stale_application(self):
        import asyncio
        from unittest.mock import patch
        from mahjong.game.autoplay import AutoRunner
        from web_server import LocalTable
        table = LocalTable(seed=42)
        table.set_control(seat=Seat.EAST, round_id=table.engine.state.round_id, mode='advanced')
        runner = AutoRunner(table, asyncio.Lock(), delay=0)
        async def stop_after_one():
            table.set_control(seat=Seat.EAST, round_id=table.engine.state.round_id, mode='human')
        runner.publish = stop_after_one
        with patch('mahjong.game.autoplay.decide', side_effect=RuntimeError('synthetic')):
            runner.kick()
            await asyncio.wait_for(runner.task, 5)
        self.assertEqual(table.engine.state.revision, 1)
        self.assertIn('降级', table.decisions[Seat.EAST][-1]['reason'])
        await runner.close()


class StrategyRuleTests(unittest.TestCase):
    def test_orphan_route_uses_public_pickup_and_locks(self):
        from tests.helpers import engine, build_fixture, PlayerFixture, E, S, play
        from mahjong import Action, ActionType
        e = engine()
        hand = [0,8,9,17,18,26,27,28,29,30,31,3,5]
        build_fixture(e, {S:PlayerFixture(hand, orphan_pickup_enabled=True)}, gold=4, discard=(E,32))
        view = e.player_view(S)
        self.assertTrue(wants_orphans(view, int(S)))
        decision = StrategicAI().choose(view,int(S))
        self.assertEqual(decision.action['type'],'PICK_ORPHAN')
        play(e,Action(ActionType.PICK_ORPHAN,S))
        self.assertTrue(e.state.players[S].picked_orphans)
        next_action=StrategicAI().choose(e.player_view(S),int(S))
        self.assertEqual(next_action.action['type'],'DISCARD')
        discarded=next(t.type_id for t in e.state.players[S].concealed_tiles if t.instance_id==next_action.action['tile_ids'][0])
        self.assertNotIn(discarded,ORPHANS)

    def test_declaration_is_preferred_and_gold_gate_is_respected(self):
        from tests.helpers import engine, build_fixture, PlayerFixture, E
        from tests.test_gold import WAIT
        e=engine()
        build_fixture(e,{E:PlayerFixture(WAIT+[7],last_draw_type=7)},gold=33)
        self.assertEqual(StrategicAI().choose(e.player_view(E),0).action['type'],'DECLARE_TING')
        build_fixture(e,{E:PlayerFixture(WAIT+[33],last_draw_type=33)},gold=33)
        self.assertEqual(StrategicAI().choose(e.player_view(E),0).action['type'],'SHELVE_GOLD')

    def test_generated_complete_shapes_against_authoritative_solver(self):
        from random import Random
        from collections import Counter
        from mahjong import WinSolver
        rng=Random(99); solver=WinSolver()
        for _ in range(500):
            gold=rng.randrange(34); types=[]
            for _ in range(4):
                if rng.randrange(2):
                    t=rng.randrange(34); types.extend([t]*3)
                else:
                    t=rng.randrange(3)*9+rng.randrange(7); types.extend([t,t+1,t+2])
            t=rng.randrange(34); types.extend([t,t])
            for _ in range(rng.randrange(4)):
                types[rng.randrange(14)]=gold
            if rng.randrange(2): types[rng.randrange(14)]=rng.randrange(34)
            if max(Counter(types).values())>4: continue
            numbers=tuple(types.count(k) for k in range(34))
            self.assertEqual(distance(numbers,0,gold,False,True)==-1,bool(solver.check_types(types,[],gold)))

class WaitPrefilterTests(unittest.TestCase):
    def test_prefilter_matches_unfiltered_waits_in_both_quad_modes(self):
        from random import Random
        from mahjong import WinSolver, tiles_from_types
        rng=Random(456)
        for quad in (False,True):
            solver=WinSolver(quad)
            for _ in range(150):
                gold=rng.randrange(34)
                types=rng.sample(list(range(34))*4,13)
                tiles=tiles_from_types(types)
                for locked in (False,True):
                    expected={t for t in range(34) if solver.check_types(types+[t],[],gold,thirteen_orphans_only=locked)}
                    self.assertEqual(solver.find_waits(tiles,[],gold,thirteen_orphans_only=locked), expected)
        # A high-shanten custom winning condition must bypass the built-in filter.
        solver.register('custom',lambda counts,wild,melds: True)
        hand=tiles_from_types(list(range(13)))
        self.assertTrue(solver.find_waits(hand,[],33))
