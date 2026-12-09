"""Real HTTP + WebSocket clients against an ephemeral listening server.

Synthetic rule fixtures stay server-side and are used only to reach rare claims;
all player actions in these tests travel over authenticated WebSockets.
"""
import asyncio
import json
import unittest
from unittest.mock import patch
from aiohttp import ClientConnectionError, ClientSession, web

from lan_server import create_app, ROOMS, LOCAL, NETWORK, prune_rooms, FINISHED_ROOM_TTL
from network_admin import GameListener, create_admin_app
from mahjong import Seat
from mahjong.core.player import MeldType
from mahjong.game.debug import build_fixture, PlayerFixture
from mahjong.solver.thirteen_orphans import ORPHANS
from web_server import PLAYER_IDS
from tests.helpers import E, S, W, N


class LanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = create_app(seed=42)
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await self.site.start()
        port = self.site._server.sockets[0].getsockname()[1]
        self.url = f'http://127.0.0.1:{port}'
        self.http = ClientSession()
        self.sockets = []
        self.credentials = []
        self.views = {}

    async def asyncTearDown(self):
        await asyncio.gather(*(ws.close() for ws in self.sockets))
        await self.http.close()
        await self.runner.cleanup()

    async def post(self, path, body, status=200):
        async with self.http.post(self.url + path, json=body) as response:
            self.assertEqual(response.status, status, await response.text())
            return await response.json()

    async def read(self, ws, predicate=lambda m: m.get('type') == 'state'):
        async with asyncio.timeout(15):
            while True:
                data = await ws.receive_json()
                if predicate(data):
                    return data
                if data.get('type') == 'error':
                    self.fail(data)

    async def open_socket(self, credential):
        ws = await self.http.ws_connect(self.url + '/ws/' + credential['room_code'])
        self.sockets.append(ws)
        await ws.send_json({'type': 'authenticate', 'session_token': credential['session_token']})
        return ws

    async def setup_room(self, start=True, base_score=1, rotation_limit=0):
        first = await self.post('/api/rooms', {'nickname': '玩家东', 'base_score': base_score, 'rotation_limit': rotation_limit})
        self.code = first['room_code']
        self.room = self.app[ROOMS][self.code]
        self.credentials = [first]
        for i in range(1, 4):
            self.credentials.append(await self.post('/api/rooms/join', {'room_code': self.code, 'nickname': f'玩家{i}'}))
        self.clients = []
        for i, credential in enumerate(self.credentials):
            ws = await self.open_socket(credential)
            self.clients.append(ws)
            await self.read(ws)
            await ws.send_json({'type': 'choose_seat', 'seat': i})
            await self.read(ws, lambda m: m.get('type') == 'state' and m['you']['seat'] == i)
        if start:
            await self.clients[0].send_json({'type': 'start'})
            await self.all_states(lambda m: m['player_view'] is not None)
        else:
            await self.clients[0].send_json({'type': 'sync'})
            await self.all_states(lambda m: all(p['seat'] is not None for p in m['room']['members']))

    async def all_states(self, predicate):
        result = await asyncio.gather(*(self.read(ws, lambda m: m.get('type') == 'state' and predicate(m)) for ws in self.clients))
        self.views = dict(enumerate(result))
        return result

    def intent(self, seat, kind, **extra):
        view = self.views[seat]['player_view']
        action = next(a for a in view['legal_actions'] if a['type'] == kind)
        return {'type': 'action', 'intent': dict(round_id=view['round_id'], revision=view['revision'], **action, **extra)}

    async def act(self, seat, kind):
        command = self.intent(seat, kind)
        revision = command['intent']['revision']
        await self.clients[seat].send_json(command)
        await self.all_states(lambda m: m['player_view']['revision'] == revision + 1)
        return self.views[seat]['player_view']

    async def reject(self, seat, command):
        before = self.room.table.engine.state.revision if self.room.table else None
        await self.clients[seat].send_json(command)
        msg = await self.read(self.clients[seat], lambda m: m.get('type') == 'error')
        self.assertTrue(msg['error'])
        if before is not None:
            self.assertEqual(self.room.table.engine.state.revision, before)
        return msg

    async def fixture(self, players, **kwargs):
        async with self.room.lock:
            build_fixture(self.room.table.engine, players, **kwargs)
            for seat, p in self.room.table.engine.state.players.items():
                p.player_id = PLAYER_IDS[seat]
            self.room.touch()
            version = self.room.version
            await self.room.broadcast()
        await self.all_states(lambda m: m['room_version'] == version)

    async def ready_all(self, old):
        for seat in range(4):
            await self.clients[seat].send_json({'type':'ready_next_round', 'round_id':old['round_id'], 'enabled':True})
            if seat < 3:
                await self.all_states(lambda m: len(m['controls']['ready_seats']) == seat + 1)
                self.assertTrue(all(m['player_view']['round_id'] == old['round_id'] for m in self.views.values()))
        await self.all_states(lambda m: m['player_view']['round_id'] != old['round_id'])
        self.assertTrue(all(not m['controls']['ready_seats'] for m in self.views.values()))

    def assert_private(self):
        public = []
        for viewer, state in self.views.items():
            view = state['player_view']
            for seat in range(4):
                p = view['players'][str(seat)]
                self.assertEqual(p['concealed_count'], len(self.room.table.engine.state.players[Seat(seat)].concealed_tiles))
                for key in ('concealed_tiles', 'current_waits', 'declared_waits', 'last_drawn_tile',
                            'orphan_pickup_enabled', 'wait_hint', 'ai_decisions'):
                    self.assertEqual(key in p, seat == viewer or (key == 'concealed_tiles' and view['phase'] == 'ROUND_END'), (seat, viewer, key))
                if seat != viewer and p['ting_tile'] and view['phase'] != 'ROUND_END':
                    self.assertEqual(p['ting_tile'], {'hidden': True})
                self.assertEqual(p['picked_orphans'], self.views[0]['player_view']['players'][str(seat)]['picked_orphans'])
            encoded = json.dumps(state)
            for secret in ('shuffle_seed', 'seed', 'test_mode', 'event_log', 'response_options', 'pending_responses', 'session_token'):
                self.assertNotIn('"' + secret + '"', encoded)
            for credential in self.credentials:
                self.assertNotIn(credential['session_token'], encoded)
            wall = json.dumps(view['wall_view'])
            for secret in ('type', 'id', 'tile', 'tile_id', 'instance_id'):
                self.assertNotIn('"' + secret + '"', wall)
            self.assertIsInstance(view['legal_actions'], list)
            public.append({k: view[k] for k in ('round_id', 'revision', 'phase', 'wall_view', 'dice', 'dealer', 'discards', 'result')})
        self.assertTrue(all(p == public[0] for p in public))

    async def test_create_join_seats_and_host_start(self):
        await self.setup_room(start=False)
        self.assertEqual(len(self.code), 6)
        self.assertEqual(len({c['session_token'] for c in self.credentials}), 4)
        await self.post('/api/rooms/join', {'room_code': self.code, 'nickname': '第五人'}, 400)
        await self.reject(1, {'type': 'choose_seat', 'seat': 0})
        await self.reject(1, {'type': 'start'})
        await self.clients[0].send_json({'type': 'start'})
        await self.all_states(lambda m: m['player_view'] is not None)
        self.assertEqual([m['seat'] for m in self.views[0]['room']['members']], [0, 1, 2, 3])
        await self.reject(0, {'type': 'choose_seat', 'seat': 1})
        await self.post('/api/rooms/join', {'room_code': self.code, 'nickname': '新人'}, 400)
        self.assert_private()

    async def test_five_point_room_score_and_next_round(self):
        await self.setup_room(start=False, base_score=5)
        self.assertTrue(all(v['room']['base_score'] == 5 for v in self.views.values()))
        await self.clients[0].send_json({'type':'start'})
        await self.all_states(lambda m: m['player_view'] is not None)
        self.assertTrue(all(v['player_view']['match']['scoring']['base_score'] == 5 for v in self.views.values()))
        from tests.test_gold import WAIT
        await self.fixture({S:PlayerFixture(WAIT, declared=True), W:PlayerFixture([3,4,5,12,13,14,21,22,23,28,28,28,31], declared=True)}, gold=33, discard=(E,31))
        await self.act(2,'HU')
        await self.act(1,'HU')
        expected = {'0':'-15','1':'20','2':'0','3':'-5'}
        for v in self.views.values():
            self.assertEqual(v['player_view']['match']['scoring']['totals'], expected)
            self.assertEqual(v['player_view']['result']['settlement']['items']['other_hu'], [2])
        self.assert_private()
        old = self.views[0]['player_view']
        await self.ready_all(old)
        for v in self.views.values():
            self.assertEqual(v['player_view']['match']['scoring']['totals'], expected)
            self.assertEqual(v['player_view']['match']['scoring']['base_score'], 5)

    async def test_rotation_limit_validation_and_east_first(self):
        for limit in (-1, 100, True, '2', None, 1.5):
            await self.post('/api/rooms', {'nickname':'玩家','rotation_limit':limit}, 400)
        c = await self.post('/api/rooms', {'nickname':'房主','rotation_limit':1})
        ws = await self.open_socket(c)
        await self.read(ws)
        await ws.send_json({'type':'choose_seat','seat':2})
        await self.read(ws, lambda m: m.get('type') == 'state' and m['you']['seat'] == 2)
        await ws.send_json({'type':'start_ai'})
        v = await self.read(ws, lambda m: m.get('type') == 'state' and m['player_view'] is not None)
        self.assertEqual(v['player_view']['dealer'], 0)
        self.assertEqual(v['room']['rotation_limit'], 1)
        self.assertEqual(v['player_view']['match']['dealer_changes'], 0)

    async def test_rotation_progress_and_final_ready_block(self):
        from tests.test_gold import WAIT
        await self.setup_room(rotation_limit=1)
        # A dealer win repeats, so five hands with four changes end the match.
        for dealer, winner, changes in [
            (E, E, 0), (E, S, 1), (S, W, 2), (W, N, 3), (N, E, 4)
        ]:
            self.assertEqual(self.room.table.dealer, dealer)
            source = N if winner != N else E
            await self.fixture({winner: PlayerFixture(WAIT, declared=True)},
                               dealer=dealer, gold=33, discard=(source,31))
            await self.act(int(winner), 'HU')
            for v in self.views.values():
                self.assertEqual(v['player_view']['match']['dealer_changes'], changes)
                self.assertEqual(v['room']['match_finished'], changes == 4)
                self.assertEqual(v['controls']['can_next_round'], changes < 4)
            old = self.views[0]['player_view']
            if changes < 4:
                await self.ready_all(old)
                self.assertEqual(self.room.match_progress()['dealer_changes'], changes)
            else:
                self.assertEqual(old['match']['round_no'], 5)
                self.assertEqual(old['match']['scoring']['status'], 'READY')
                self.assertEqual(sum(map(float, old['match']['scoring']['totals'].values())), 0)
                await self.reject(0, {'type':'ready_next_round','round_id':old['round_id'],'enabled':True})
                self.assertEqual(self.room.table.round_no, 5)
        match_id = old['match']['match_id']
        async with self.http.get(self.url + '/api/rooms') as res:
            self.assertNotIn(self.code, [r['code'] for r in (await res.json())['rooms']])
        await self.post('/api/rooms/join', {'room_code':self.code,'nickname':'new'}, 400)
        for seat in range(4):
            await self.clients[seat].send_json({'type':'rematch','match_id':match_id,'enabled':True})
            if seat < 3:
                await self.all_states(lambda m: len(m['controls']['rematch_seats']) == seat + 1)
        await self.all_states(lambda m: m['player_view']['match']['match_id'] != match_id)
        for v in self.views.values():
            match = v['player_view']['match']
            self.assertEqual(match['round_no'], 1)
            self.assertEqual(match['dealer_changes'], 0)
            self.assertEqual(set(match['scoring']['totals'].values()), {'0'})
            self.assertEqual(v['player_view']['dealer'], 0)
            self.assertEqual(v['room']['code'], self.code)
        await self.reject(0, {'type':'rematch','match_id':match_id,'enabled':True})

    async def finish_rotation(self):
        from tests.test_gold import WAIT
        await self.setup_room(rotation_limit=1)
        for dealer, winner in [(E,S),(S,W),(W,N),(N,E)]:
            await self.fixture({winner: PlayerFixture(WAIT, declared=True)}, dealer=dealer,
                               gold=33, discard=(dealer,31))
            await self.act(int(winner), 'HU')
            old = self.views[0]['player_view']
            if dealer != N:
                await self.ready_all(old)
        self.assertTrue(self.room.match_progress()['match_finished'])
        return old['match']['match_id']

    async def test_finished_leave_host_transfer_and_ai_rematch(self):
        match_id = await self.finish_rotation()
        await self.clients[0].send_json({'type':'return_lobby','match_id':match_id})
        left = await self.read(self.clients[0], lambda m: m.get('type') == 'left')
        self.assertFalse(left['resumable'])
        remaining = await self.read(self.clients[1], lambda m: m.get('type') == 'state' and len(m['room']['members']) == 3)
        self.assertTrue(remaining['controls']['can_manage'])
        invalid = await self.open_socket(self.credentials[0])
        error = await self.read(invalid, lambda m: m.get('type') == 'error')
        self.assertTrue(error['invalid_session'])
        await self.clients[1].send_json({'type':'rematch_fill','match_id':match_id})
        await self.read(self.clients[1], lambda m: m.get('type') == 'state' and 0 in m['controls']['rematch_seats'])
        for seat in (1,2,3):
            await self.clients[seat].send_json({'type':'rematch','match_id':match_id,'enabled':True})
        new = await self.read(self.clients[1], lambda m: m.get('type') == 'state' and m['room']['match_id'] != match_id)
        self.assertEqual(new['player_view']['dealer'], 0)
        self.assertEqual(new['room']['vacant_controls'].get('0'), 'easy')
        self.assertEqual(new['player_view']['match']['round_no'], 1)

    async def test_finished_all_leave_destroys_room(self):
        match_id = await self.finish_rotation()
        for ws in self.clients:
            await ws.send_json({'type':'return_lobby','match_id':match_id})
            self.assertFalse((await self.read(ws, lambda m: m.get('type') == 'left'))['resumable'])
        # Acquire the lock to wait for the final release handler to complete.
        async with self.room.lock:
            self.assertNotIn(self.code, self.app[ROOMS])

    async def test_finished_timeout_and_reconnect(self):
        match_id = await self.finish_rotation()
        await self.clients[2].close()
        ws = await self.open_socket(self.credentials[2])
        v = await self.read(ws)
        self.assertEqual(v['room']['match_id'], match_id)
        self.assertTrue(v['controls']['can_rematch'])
        ended_at = self.room.finished_at
        await prune_rooms(self.app, now=ended_at + FINISHED_ROOM_TTL - 1)
        self.assertIn(self.code, self.app[ROOMS])
        await prune_rooms(self.app, now=ended_at + FINISHED_ROOM_TTL)
        self.assertNotIn(self.code, self.app[ROOMS])
        self.assertFalse(self.room.members)

    async def test_finished_reopen_waiting_room(self):
        match_id = await self.finish_rotation()
        await self.clients[3].send_json({'type':'return_lobby','match_id':match_id})
        await self.read(self.clients[3], lambda m: m.get('type') == 'left')
        await self.read(self.clients[0], lambda m: m.get('type') == 'state' and len(m['room']['members']) == 3)
        await self.clients[0].send_json({'type':'reopen_room','match_id':match_id})
        waiting = await self.read(self.clients[0], lambda m: m.get('type') == 'state' and not m['room']['started'])
        self.assertIsNone(waiting['player_view'])
        self.assertEqual(waiting['you']['seat'], 0)
        await self.post('/api/rooms/join', {'room_code':self.code,'nickname':'new'})

    async def test_invalid_base_scores_at_http_boundary(self):
        for base in (0, 2, True, '5', None):
            await self.post('/api/rooms', {'nickname':'玩家','base_score':base}, 400)
            await self.post('/api/new-round', {'base_score':base}, 400)
        result = await self.post('/api/new-round', {'base_score':5})
        self.assertEqual(result['table']['match']['scoring']['base_score'], 5)

    async def test_invalid_session_and_missing_room(self):
        c = await self.post('/api/rooms', {'nickname': '房主'})
        for code in (c['room_code'], 'ZZZZZZ'):
            ws = await self.open_socket({'room_code': code, 'session_token': 'forged'})
            error = await self.read(ws, lambda m: m.get('type') == 'error')
            self.assertTrue(error['invalid_session'])

    async def test_interrupted_authentication_leaves_saved_identity_valid(self):
        c = await self.post('/api/rooms', {'nickname': '房主'})
        async with self.http.ws_connect(self.url + '/ws/' + c['room_code']) as interrupted:
            await interrupted.send_str('{')
            self.assertEqual((await interrupted.receive(timeout=5)).type, web.WSMsgType.CLOSE)
        recovered = await self.open_socket(c)
        self.assertEqual((await self.read(recovered))['room']['code'], c['room_code'])

    async def test_identity_dealer_illegal_stale_and_hidden_data(self):
        await self.setup_room()
        command = self.intent(0, 'ROLL_DICE')
        await self.reject(1, command)
        await self.reject(1, {**command, 'seat': 0})
        await self.reject(1, {'type': 'action', 'intent': {**command['intent'], 'player_id': PLAYER_IDS[E]}})
        await self.reject(0, {'type': 'action', 'intent': {**command['intent'], 'type': 'HU'}})
        before = self.views[0]['player_view']['wall_view']['tiles_present']
        await self.act(0, 'ROLL_DICE')
        self.assertEqual(before, 136)
        self.assertEqual(self.views[0]['player_view']['wall_view']['tiles_present'], 83)
        await self.reject(0, command)
        await self.reject(1, self.intent(0, 'DISCARD'))
        self.assert_private()
        await self.act(0, 'DISCARD')
        self.assert_private()

    async def test_room_and_local_debug_are_isolated(self):
        await self.setup_room()
        await self.act(0, 'ROLL_DICE')
        initial = self.views[0]['player_view']['round_id']
        data = await self.post('/api/new-round', {'seed': '123', 'dealer': 2})
        self.assertTrue(data['table']['test_mode']['all_hands_open'])
        self.assertNotEqual(data['table']['round_id'], initial)
        self.assertEqual(self.room.table.engine.state.round_id, initial)
        self.assertIsNot(self.room.table, self.app[LOCAL])
        await self.reject(0, {'type': 'timeout-responses'})
        await self.reject(0, {'type': 'start', 'seed': 42})

    async def test_static_failure_does_not_poison_new_requests(self):
        failure = OSError("simulated Windows file transfer timeout")
        failure.winerror = 121
        with patch.object(web.FileResponse, 'prepare', side_effect=failure):
            async with asyncio.timeout(5):
                with self.assertRaises(ClientConnectionError):
                    async with self.http.get(self.url + '/') as response:
                        await response.read()
        async with self.http.get(self.url + '/api/health') as response:
            self.assertTrue((await response.json())['ok'])
        async with self.http.get(self.url + '/') as response:
            self.assertEqual(response.status, 200)
            self.assertIn('<html', (await response.text()).lower())

    async def test_probe_and_abrupt_disconnect_resume(self):
        await self.setup_room()
        old = self.views[2]
        await self.clients[2].send_json({'type': 'ping'})
        self.assertEqual(await self.read(self.clients[2], lambda m: m.get('type') == 'pong'),
                         {'type': 'pong'})
        # Abrupt TCP abort, without a WebSocket closing handshake.
        self.clients[2]._response.connection.transport.abort()
        await self.read(self.clients[0], lambda m: m.get('type') == 'state'
                        and not m['room']['members'][2]['connected'])
        self.clients[2] = await self.open_socket(self.credentials[2])
        recovered = await self.read(self.clients[2])
        self.assertEqual(recovered['you'], old['you'])
        self.assertEqual(recovered['player_view']['round_id'], old['player_view']['round_id'])
        self.assertEqual(recovered['player_view']['revision'], old['player_view']['revision'])
        self.assertEqual(recovered['player_view']['players']['2']['concealed_tiles'],
                         old['player_view']['players']['2']['concealed_tiles'])
        async with self.http.get(self.url + '/') as response:
            self.assertEqual(response.status, 200)
            await response.read()

    async def test_public_lobby_and_password_room(self):
        public = await self.post('/api/rooms', {'nickname':'host', 'name':'公开桌'})
        private = await self.post('/api/rooms', {'nickname':'host', 'name':'私密桌', 'password':'secret'})
        async with self.http.get(self.url + '/api/rooms') as res:
            data = await res.json()
        self.assertEqual([r['code'] for r in data['rooms']], [public['room_code']])
        self.assertNotIn('secret', json.dumps(data))
        await self.post('/api/rooms/join', {'room_code':private['room_code'], 'nickname':'guest'}, 400)
        await self.post('/api/rooms/join', {'room_code':private['room_code'], 'nickname':'guest', 'password':'secret'})

    async def test_release_and_replace_preserves_private_seat(self):
        await self.setup_room()
        await self.act(0, 'ROLL_DICE')
        old = self.views[2]['player_view']
        target = self.views[2]['you']['member_id']
        await self.reject(1, {'type':'remove_member','member_id':target})
        await self.clients[0].send_json({'type':'remove_member','member_id':target})
        left = await self.read(self.clients[2], lambda m:m.get('type')=='left')
        self.assertFalse(left['resumable'])
        await self.read(self.clients[0], lambda m:m.get('type')=='state' and len(m['room']['members'])==3)
        bad = await self.open_socket(self.credentials[2])
        self.assertTrue((await self.read(bad, lambda m:m.get('type')=='error'))['invalid_session'])
        replacement = await self.post('/api/rooms/join', {'room_code':self.code, 'nickname':'替补'})
        self.clients[2] = await self.open_socket(replacement)
        initial = await self.read(self.clients[2])
        self.assertIsNone(initial['player_view'])
        await self.clients[2].send_json({'type':'choose_seat','seat':2})
        recovered = await self.read(self.clients[2], lambda m:m.get('type')=='state' and m['you']['seat']==2)
        view = recovered['player_view']
        self.assertEqual(view['round_id'], old['round_id'])
        self.assertEqual(view['revision'], old['revision'])
        self.assertEqual(view['players']['2']['concealed_tiles'], old['players']['2']['concealed_tiles'])
        self.assertNotIn('concealed_tiles', view['players']['0'])

    async def test_ai_fill_and_pause_without_players(self):
        c = await self.post('/api/rooms', {'nickname':'host'})
        ws = await self.open_socket(c)
        await self.read(ws)
        await ws.send_json({'type':'choose_seat','seat':1})
        await self.read(ws, lambda m:m.get('type')=='state' and m['you']['seat']==1)
        await ws.send_json({'type':'start_ai'})
        state = await self.read(ws, lambda m:m.get('type')=='state' and m['player_view'] is not None)
        room = self.app[ROOMS][c['room_code']]
        self.assertEqual(state['room']['ai'], 3)
        await ws.send_json({'type':'pause','enabled':True})
        await self.read(ws, lambda m:m.get('type')=='state' and m['room']['paused'])
        revision = room.table.engine.state.revision
        await asyncio.sleep(.5)
        self.assertEqual(room.table.engine.state.revision, revision)
        await ws.close()
        async with asyncio.timeout(5):
            while any(p.connected for p in room.members.values()):
                await asyncio.sleep(.01)
        self.assertFalse(room.can_run())

    async def test_http_reset_preserves_identity_and_round(self):
        await self.setup_room()
        before = self.views[2]
        await self.post('/api/connections/reset', {'room_code':self.code,'session_token':'bad'}, 400)
        result = await self.post('/api/connections/reset', {'room_code':self.code,'session_token':self.credentials[2]['session_token']})
        self.assertGreaterEqual(result['closed'],1)
        self.clients[2] = await self.open_socket(self.credentials[2])
        current = await self.read(self.clients[2])
        self.assertEqual(current['you'],before['you'])
        self.assertEqual(current['player_view']['round_id'],before['player_view']['round_id'])

    async def test_admin_isolated_and_listener_restart_keeps_round(self):
        await self.setup_room()
        before = self.views[0]['player_view']['round_id']
        registry = self.app[NETWORK]
        port = self.site._server.sockets[0].getsockname()[1]
        listener = GameListener(self.runner,registry,'127.0.0.1',port,self.site)
        async def no_room_action(*args):
            self.fail('unexpected room action')
        admin = create_admin_app(registry,lambda:[],no_room_action,listener.restart)
        admin_runner = web.AppRunner(admin)
        await admin_runner.setup()
        try:
            site = web.TCPSite(admin_runner,'127.0.0.1',0)
            await site.start()
            url = 'http://127.0.0.1:'+str(site._server.sockets[0].getsockname()[1])
            async with self.http.get(self.url+'/api/status') as response:
                self.assertEqual(response.status,404)
            async with self.http.get(url+'/api/status',headers={'Host':'evil.example'}) as response:
                self.assertEqual(response.status,403)
            async with self.http.get(url+'/api/status') as response:
                status = await response.json()
            self.assertGreaterEqual(sum(c['kind']=='ws' for c in status['connections']),4)
            self.assertNotIn(self.credentials[0]['session_token'],json.dumps(status))
            async with self.http.post(url+'/api/manage',json={'action':'restart'}) as response:
                self.assertEqual(response.status,403)
            headers={'X-Admin-Token':status['token']}
            async with self.http.post(url+'/api/manage',json={'action':'restart'},headers={**headers,'Origin':'http://evil.example'}) as response:
                self.assertEqual(response.status,403)
            async with self.http.post(url+'/api/manage',json={'action':'restart'},headers=headers) as response:
                self.assertEqual(response.status,200,await response.text())
                self.assertGreaterEqual((await response.json())['closed'],4)
            self.clients[0] = await self.open_socket(self.credentials[0])
            current = await self.read(self.clients[0])
            self.assertEqual(current['player_view']['round_id'],before)
            async with self.http.get(self.url+'/') as response:
                self.assertEqual(response.status,200)
        finally:
            await admin_runner.cleanup()

    async def test_disconnect_refresh_and_multiple_tabs(self):
        await self.setup_room()
        await self.act(0, 'ROLL_DICE')
        old = self.views[2]['player_view']
        await self.clients[2].close()
        offline = await self.read(self.clients[0], lambda m: m.get('type') == 'state' and not m['room']['members'][2]['connected'])
        self.assertEqual(offline['player_view']['revision'], old['revision'])
        self.clients[2] = await self.open_socket(self.credentials[2])
        resumed = await self.read(self.clients[2])
        self.assertEqual(resumed['you']['seat'], 2)
        self.assertEqual(resumed['player_view']['round_id'], old['round_id'])
        self.assertEqual(resumed['player_view']['players']['2']['concealed_tiles'], old['players']['2']['concealed_tiles'])
        extra = await self.open_socket(self.credentials[2])
        await self.read(extra)
        await extra.close()
        msg = await self.read(self.clients[0], lambda m: m.get('type') == 'state' and m['room_version'] > resumed['room_version'])
        self.assertTrue(msg['room']['members'][2]['connected'])
        self.assertEqual(self.room.table.engine.state.revision, old['revision'])

    async def test_waiting_leave_frees_seat_revokes_token_and_transfers_host(self):
        await self.setup_room(start=False)
        await self.clients[0].send_json({'type': 'leave'})
        left = await self.read(self.clients[0], lambda m: m.get('type') == 'left')
        self.assertFalse(left['resumable'])
        msg = await self.read(self.clients[1], lambda m: m.get('type') == 'state' and len(m['room']['members']) == 3)
        self.assertEqual(msg['room']['host_id'], msg['you']['member_id'])
        ws = await self.open_socket(self.credentials[0])
        self.assertTrue((await self.read(ws, lambda m: m.get('type') == 'error'))['invalid_session'])
        c = await self.post('/api/rooms/join', {'room_code': self.code, 'nickname': '替补'})
        ws = await self.open_socket(c)
        await self.read(ws)
        await ws.send_json({'type': 'choose_seat', 'seat': 0})
        self.assertEqual((await self.read(ws))['you']['seat'], 0)

    async def test_in_game_leave_reserves_seat_and_can_resume(self):
        await self.setup_room()
        await self.clients[0].send_json({'type': 'leave'})
        msg = await self.read(self.clients[0], lambda m: m.get('type') == 'left')
        self.assertTrue(msg['resumable'])
        other = await self.read(self.clients[1], lambda m: m.get('type') == 'state' and not m['room']['members'][0]['connected'])
        self.assertEqual(other['room']['host_id'], other['you']['member_id'])
        self.clients[0] = await self.open_socket(self.credentials[0])
        msg = await self.read(self.clients[0])
        self.assertEqual(msg['you']['seat'], 0)
        self.assertEqual(msg['player_view']['legal_actions'][0]['type'], 'ROLL_DICE')

    async def test_chi_peng_hu_window_priority_and_stale_response(self):
        await self.setup_room()
        await self.fixture({S: PlayerFixture([0,1]), W: PlayerFixture([2,2]),
                            N: PlayerFixture([3,4,5,9,10,11,18,19,20,27,27,27,2], declared=True)}, gold=33, discard=(E,2))
        self.assertEqual({a['type'] for a in self.views[0]['player_view']['legal_actions']}, set())
        for seat, kind in ((1,'CHI'), (2,'PENG'), (3,'HU')):
            self.assertIn(kind, [a['type'] for a in self.views[seat]['player_view']['legal_actions']])
        stale = self.intent(2, 'PENG')
        await self.act(3, 'HU')
        self.assertEqual(self.views[0]['player_view']['phase'], 'WAITING_FOR_RESPONSES')
        self.assertEqual(self.views[3]['player_view']['legal_actions'], [])
        await self.clients[3].close()
        self.clients[3] = await self.open_socket(self.credentials[3])
        resumed = await self.read(self.clients[3])
        self.assertEqual(resumed['player_view']['legal_actions'], [])
        self.assertEqual(resumed['player_view']['phase'], 'WAITING_FOR_RESPONSES')
        await self.reject(2, stale)
        await self.act(2, 'PENG')
        await self.act(1, 'CHI')
        self.assertEqual(self.views[0]['player_view']['result']['winner'], 3)
        self.assert_private()
        old = self.views[0]['player_view']
        await self.reject(1, {'type': 'ready_next_round', 'round_id': 'stale', 'enabled': True})
        await self.clients[1].send_json({'type':'ready_next_round','round_id':old['round_id'],'enabled':True})
        await self.all_states(lambda m: m['controls']['ready_seats'] == [1])
        await self.clients[1].send_json({'type':'ready_next_round','round_id':old['round_id'],'enabled':False})
        await self.all_states(lambda m: not m['controls']['ready_seats'])
        await self.ready_all(old)
        for seat, msg in self.views.items():
            self.assertEqual(msg['room']['code'], self.code)
            self.assertEqual(msg['you']['seat'], seat)
            self.assertEqual(msg['player_view']['dealer'], 1)
            self.assertEqual(msg['player_view']['match']['round_no'], 2)
        await self.reject(0, {'type':'action', 'intent': {'round_id':old['round_id'], 'revision':0, 'type':'ROLL_DICE', 'tile_ids':[]}})
        await self.act(1, 'ROLL_DICE')
        self.assert_private()

    async def test_ming_gang_and_wall_sync(self):
        await self.setup_room()
        await self.fixture({S:PlayerFixture([0]*3+[9,10,11,18,19,20,27,27,27,31], declared=True)}, gold=33, discard=(E,0))
        before = self.views[0]['player_view']['wall_view']['tiles_present']
        occupied = {slot.position for slot in self.room.table.engine.state.wall.slots if not slot.drawn}
        await self.act(1, 'MING_GANG')
        remaining = {slot.position for slot in self.room.table.engine.state.wall.slots if not slot.drawn}
        removed, = occupied - remaining
        self.assertEqual((int(removed.side), removed.column, int(removed.layer)), (2, 16, 0))
        for state in self.views.values():
            view = state['player_view']
            self.assertEqual(view['gang_count'], 1)
            self.assertEqual(view['wall_view']['tiles_present'], before - 1)
            draw = next(event for event in view['presentation_events'] if event['type'] == 'TILE_DRAWN')
            self.assertEqual(draw['payload'], {'source':'GANG', 'position':{
                'side':int(removed.side), 'column':removed.column, 'layer':int(removed.layer)
            }})
        self.assert_private()

    async def test_an_gang_does_not_leak_in_animation_events(self):
        await self.setup_room()
        await self.fixture({E:PlayerFixture([0]*4+[9,10,11,18,19,20,27,27,27,31], declared=True, last_draw_type=0)}, gold=33)
        await self.act(0, 'AN_GANG')
        for seat, state in self.views.items():
            view = state['player_view']
            meld = view['players']['0']['melds'][0]
            event = next(e for e in view['presentation_events'] if e['type'] == 'GANG')
            if seat == 0:
                self.assertEqual(meld['tiles'], [0]*4)
                self.assertEqual(event['payload']['tile_types'], [0]*4)
            else:
                self.assertIsNone(meld['tiles'])
                self.assertNotIn('tile_types', event['payload'])
        self.assert_private()

    async def test_rob_bu_gang_window_and_reconnect_preserves_response(self):
        await self.setup_room()
        self.assertTrue(self.room.table.engine.rules.allow_rob_bu_gang)
        await self.fixture({E:PlayerFixture([0,1,2,3,4,5,6,7,8,9,9], melds=[(MeldType.PENG,[0]*3,W)], last_draw_type=0),
                            S:PlayerFixture([10,11,12,13,14,15,18,19,20,27,27,27,33], declared=True, shelves=1)}, gold=33)
        await self.act(0, 'BU_GANG')
        self.assertEqual(self.views[1]['player_view']['pending_claim']['kind'], 'ROB_BU_GANG')
        await self.clients[1].close()
        self.clients[1] = await self.open_socket(self.credentials[1])
        self.views[1] = await self.read(self.clients[1])
        self.assertIn('HU', [a['type'] for a in self.views[1]['player_view']['legal_actions']])
        await self.act(1, 'HU')
        self.assertEqual(self.views[0]['player_view']['result']['method'], 'ROB_GANG')
        payment = next(p for p in self.room.table.engine.state.result.settlement.items["payments"] if p["payer"] == E and p["receiver"] == S)
        self.assertEqual(payment["discard"], 5)
        await self.ready_all(self.views[0]["player_view"])
        self.assertTrue(self.room.table.engine.rules.allow_rob_bu_gang)
        self.assert_private()

    async def test_ting_tile_and_waits_are_private(self):
        from tests.test_gold import WAIT
        await self.setup_room()
        await self.fixture({E:PlayerFixture(WAIT+[7], last_draw_type=7)}, gold=33)
        self.assertIn('ting_previews', self.views[0]['player_view']['players']['0'])
        self.assertNotIn('ting_previews', self.views[1]['player_view']['players']['0'])
        await self.act(0, 'DECLARE_TING')
        own = self.views[0]['player_view']['players']['0']
        self.assertIsNotNone(own['ting_tile'])
        self.assertEqual([hint['type'] for hint in own['wait_hint']], own['current_waits'])
        self.assertTrue(own['wait_hint'])
        self.assertTrue(own['wait_patterns'])
        self.assertNotIn('wait_patterns', self.views[1]['player_view']['players']['0'])
        self.assert_private()

    async def test_owner_controls_managed_seat_across_reconnect(self):
        await self.setup_room()
        command = {'type': 'control', 'round_id': self.room.table.engine.state.round_id, 'mode': 'normal'}
        await self.reject(0, {**command, 'seat': 1})
        await self.reject(1, {**command, 'round_id': 'stale'})
        await self.clients[1].send_json(command)
        await self.all_states(lambda m: m['player_view']['players']['1']['controller'] == 'normal')
        self.assert_private()
        await self.clients[1].close()
        await self.read(self.clients[0], lambda m: not m['player_view']['players']['1']['connected'])
        self.clients[1] = await self.open_socket(self.credentials[1])
        resumed = await self.read(self.clients[1])
        self.assertEqual(resumed['player_view']['players']['1']['controller'], 'normal')

        await self.fixture({S: PlayerFixture([4], last_draw_type=4)}, gold=33, current=S)
        self.room.ai.kick()
        await self.all_states(lambda m: m['player_view']['revision'] == 1)
        self.assert_private()
        own = self.views[1]['player_view']['players']['1']
        self.assertEqual(own['ai_decisions'][0]['hand'], [4])
        self.assertEqual(own['ai_decisions'][0]['chosen']['type'], 'DISCARD')
        await self.clients[1].send_json({**command, 'round_id': self.room.table.engine.state.round_id, 'mode': 'human'})
        await self.all_states(lambda m: m['player_view']['players']['1']['controller'] == 'human')

    async def test_orphan_pickup_intent_only_updates_owner_and_survives_reconnect(self):
        await self.setup_room()
        public = self.views[0]
        extra = await self.open_socket(self.credentials[1])
        version = (await self.read(extra))['room_version']
        await self.all_states(lambda m: m['room_version'] == version)
        original = self.views[1]['player_view']
        command = {'type': 'orphan_pickup', 'round_id': original['round_id'], 'enabled': True}
        self.assertFalse(original['players']['1']['orphan_pickup_enabled'])
        await self.reject(1, {**command, 'seat': 0})
        await self.reject(1, {**command, 'round_id': 'previous-round'})
        await self.reject(1, {**command, 'enabled': 1})
        await self.clients[1].send_json(command)
        own = await self.read(self.clients[1], lambda m: m['player_view']['players']['1']['orphan_pickup_enabled'])
        self.assertEqual(await self.read(extra), own)
        self.assertEqual((own['room_version'], own['player_view']['revision']), (version, original['revision']))
        self.assertEqual(own['player_view']['presentation_events'], original['presentation_events'])
        for seat in (0, 2, 3):
            with self.assertRaises(asyncio.TimeoutError):
                await self.clients[seat].receive_json(timeout=0.12)

        await extra.close()
        await self.clients[1].close()
        self.clients[1] = await self.open_socket(self.credentials[1])
        self.views[1] = await self.read(self.clients[1])
        self.assertTrue(self.views[1]['player_view']['players']['1']['orphan_pickup_enabled'])
        self.assertNotIn('orphan_pickup_enabled', public['player_view']['players']['1'])
        await self.act(0, 'ROLL_DICE')
        self.assert_private()

    async def test_closing_lone_orphan_pickup_broadcasts_normal_draw(self):
        await self.setup_room()
        await self.fixture({W: PlayerFixture([3], orphan_pickup_enabled=True)}, gold=4, discard=(E, 0))
        before = self.views[0]
        self.assertEqual(before['player_view']['phase'], 'WAITING_FOR_RESPONSES')
        await self.clients[2].send_json({'type': 'orphan_pickup', 'round_id': 'debug', 'enabled': False})
        await self.all_states(lambda m: m['room_version'] == before['room_version'] + 1)
        for state in self.views.values():
            view = state['player_view']
            self.assertEqual((view['phase'], view['current_player'], view['revision']), ('TURN_ACTION', 1, 1))
            self.assertEqual(view['players']['2']['picked_orphans'], [])
            self.assertEqual(view['wall_view']['tiles_present'], before['player_view']['wall_view']['tiles_present'] - 1)
        self.assert_private()

    async def test_advanced_ai_orphan_pickup_transition_is_published(self):
        await self.setup_room()
        await self.fixture({W: PlayerFixture([3], orphan_pickup_enabled=True)}, gold=4, discard=(E, 0))
        before = self.views[0]
        self.assertEqual(before['player_view']['phase'], 'WAITING_FOR_RESPONSES')

        # The advanced controller declines its only pickup response. The
        # response window closes and the next (human) seat receives a draw,
        # leaving no AI ticket for AutoRunner to apply.
        with patch('mahjong.game.advanced.wants_orphans', return_value=False):
            await self.clients[2].send_json({
                'type': 'control', 'round_id': 'debug', 'mode': 'advanced'
            })
            await self.all_states(lambda m: m['player_view']['revision'] == before['player_view']['revision'] + 1)

        for state in self.views.values():
            view = state['player_view']
            self.assertEqual((view['phase'], view['current_player'], view['revision']),
                             ('TURN_ACTION', int(S), before['player_view']['revision'] + 1))
            self.assertEqual(view['players']['2']['controller'], 'advanced')
            self.assertEqual(view['players']['2']['picked_orphans'], [])
            self.assertEqual(view['wall_view']['tiles_present'],
                             before['player_view']['wall_view']['tiles_present'] - 1)
        self.assert_private()

    async def test_local_orphan_pickup_http_input_and_round_reset(self):
        async with self.http.get(self.url + '/api/table') as response:
            before = (await response.json())['table']
        body = {'seat': 1, 'round_id': before['round_id'], 'enabled': True}
        for bad in ({'seat': True}, {'round_id': 'previous-round'}, {'enabled': 1}, {'player_id': 'other'}):
            await self.post('/api/orphan-pickup', {**body, **bad}, 400)
        update = (await self.post('/api/orphan-pickup', body))['table']
        self.assertTrue(update['players']['1']['orphan_pickup_enabled'])
        self.assertEqual(update['revision'], before['revision'])
        async with self.http.get(self.url + '/api/table') as response:
            self.assertEqual((await response.json())['table'], update)
        new = (await self.post('/api/new-round', {'seed': 42}))['table']
        self.assertFalse(any(p['orphan_pickup_enabled'] for p in new['players'].values()))
        await self.post('/api/orphan-pickup', body, 400)

    async def test_orphan_pickup_stays_public_through_reconnect_and_win(self):
        await self.setup_room()
        hand = sorted(ORPHANS - {0, 8}) + [27, 1]
        await self.fixture({S: PlayerFixture(hand), W: PlayerFixture([8], orphan_pickup_enabled=True)},
                           gold=4, discard=(E, 0))
        self.assertFalse(self.views[1]['player_view']['legal_actions'])
        await self.reject(1, {'type': 'action', 'intent': {
            'round_id': 'debug', 'revision': 0, 'type': 'PICK_ORPHAN', 'tile_ids': [],
        }})
        await self.clients[1].send_json({'type': 'orphan_pickup', 'round_id': 'debug', 'enabled': True})
        self.views[1] = await self.read(self.clients[1], lambda m: m['player_view']['players']['1']['orphan_pickup_enabled'])
        walls_before = self.views[0]['player_view']['wall_view']
        await self.act(1, 'PICK_ORPHAN')
        await self.act(2, 'PASS')
        for message in self.views.values():
            view = message['player_view']
            self.assertEqual(view['players']['1']['picked_orphans'], [0])
            self.assertEqual(view['wall_view'], walls_before)
            self.assertEqual(view['discards'], [])
            self.assertEqual(view['current_player'], 1)
        self.assert_private()

        await self.clients[1].close()
        self.clients[1] = await self.open_socket(self.credentials[1])
        self.views[1] = await self.read(self.clients[1])
        self.assertEqual(self.views[1]['player_view']['players']['1']['picked_orphans'], [0])
        self.assertFalse(self.views[1]['player_view']['players']['1']['orphan_pickup_enabled'])
        await self.reject(1, {'type': 'orphan_pickup', 'round_id': 'debug', 'enabled': False})
        await self.act(1, 'DECLARE_TING')
        await self.act(2, 'DISCARD')
        await self.act(1, 'HU')
        for message in self.views.values():
            view = message['player_view']
            self.assertEqual(view['result']['patterns'], ['thirteen_orphans'])
            self.assertEqual(view['players']['1']['picked_orphans'], [0])
        self.assert_private()
        final = self.views[0]['player_view']
        await self.ready_all(final)
        for seat, state in self.views.items():
            players = state['player_view']['players']
            self.assertFalse(players[str(seat)]['orphan_pickup_enabled'])
            self.assertTrue(all(not p['picked_orphans'] for p in players.values()))

    async def test_complete_round_over_four_sockets_and_next_round(self):
        await self.setup_room()
        # A deterministic seed is injected on the server only, never via a route.
        self.room.table.new_round(seed=20260916)
        for seat in Seat:
            self.room.table.set_auto_ting(seat=seat, round_id=self.room.table.engine.state.round_id, enabled=False)
        async with self.room.lock:
            self.room.touch()
            version = self.room.version
            await self.room.broadcast()
        await self.all_states(lambda m: m['room_version'] == version)
        steps = 0
        while self.views[0]['player_view']['phase'] != 'ROUND_END':
            self.assert_private()
            options = [(seat, a) for seat, msg in self.views.items() for a in msg['player_view']['legal_actions']]
            self.assertTrue(options)
            # This is a test driver choosing *only* server-provided intents.
            seat, action = next(((s,a) for s,a in options if a['type'] == 'PASS'), options[0])
            await self.act(seat, action['type'])
            steps += 1
            self.assertLess(steps, 600)
        last = self.views[0]['player_view']
        self.assertEqual(last['result']['type'], 'DRAW')
        self.assert_private()
        self.assertGreater(steps, 50)
        await self.ready_all(last)
        for msg in self.views.values():
            self.assertEqual(msg['player_view']['dealer'], last['dealer'])
            self.assertEqual(msg['player_view']['match']['round_no'], 2)
            self.assertEqual(len(msg['room']['members']), 4)
        await self.act(last['dealer'], 'ROLL_DICE')
        self.assert_private()
        print(f'LAN complete round: {steps} authenticated actions, DRAW, next round dealt.')

    async def test_manual_discard_to_human_ting_ron_with_auto_enabled(self):
        await self.check_manual_ron_response(True, S, "HU")

    async def test_manual_discard_to_human_ting_ron_with_auto_disabled(self):
        await self.check_manual_ron_response(False, S, "HU")

    async def test_manual_discard_to_nonadjacent_ting_ron_with_auto_enabled(self):
        await self.check_manual_ron_response(True, W, "HU")

    async def test_manual_discard_to_human_ting_ron_explicit_pass(self):
        await self.check_manual_ron_response(True, S, "PASS")

    async def check_manual_ron_response(self, enabled, winner, response):
        from tests.test_gold import WAIT
        await self.setup_room()
        # Every seat stays human. Only the potential winner is declared ting.
        await self.fixture({E: PlayerFixture([31], last_draw_type=31),
                            winner: PlayerFixture(WAIT, declared=True)}, gold=33)
        seat = int(winner)
        for i in range(4):
            self.assertEqual(self.views[i]['player_view']['players'][str(i)]['controller'], 'human')
        self.assertFalse(self.views[0]['player_view']['players']['0']['declared_ting'])
        await self.clients[seat].send_json({'type': 'auto_ting', 'round_id': 'debug', 'enabled': enabled})
        self.views[seat] = await self.read(self.clients[seat], lambda m:
            m.get('type') == 'state' and m['player_view']['players'][str(seat)]['auto_ting'] == enabled)
        await self.act(0, 'DISCARD')
        view = self.views[seat]['player_view']
        revision = view['revision']
        wall = view['wall_view']
        self.assertEqual(view['phase'], 'WAITING_FOR_RESPONSES')
        self.assertTrue(view['players'][str(seat)]['declared_ting'])
        self.assertEqual({a['type'] for a in view['legal_actions']}, {'HU', 'PASS'})
        self.assertIsNone(self.room.table.ting_ticket())
        self.assertIsNone(self.room.table.ai_ticket())
        for _ in range(4):
            self.room.ai.kick()
            await asyncio.sleep(0.6)
            self.assertEqual(self.room.table.engine.state.revision, revision)
            current = self.room.table.view_for(winner)
            self.assertEqual(current['phase'], 'WAITING_FOR_RESPONSES')
            self.assertEqual(current['wall_view'], wall)
            self.assertEqual(len(current['discards']), 1)
            self.assertEqual({a['type'] for a in current['legal_actions']}, {'HU', 'PASS'})
        print(f'RON probe: auto={enabled} seat={seat} phase=WAITING_FOR_RESPONSES revision={revision}; preserved for 2.4 seconds')
        await self.act(seat, response)
        final = self.views[0]['player_view']
        if response == 'HU':
            self.assertEqual(final['phase'], 'ROUND_END')
            self.assertEqual(final['result']['winner'], seat)
            self.assertEqual(final['result']['source'], 0)
        else:
            self.assertEqual(final['phase'], 'TURN_ACTION')
            self.assertEqual(final['current_player'], 1)
        print(f'RON probe: explicit {response} accepted, phase={final["phase"]}')

    async def test_auto_ting_discard_waits_for_hu_over_four_sockets(self):
        from tests.test_gold import WAIT
        await self.setup_room()
        await self.fixture({
            E: PlayerFixture(WAIT + [32], declared=True, last_draw_type=32),
            S: PlayerFixture([3,4,5,12,13,14,21,22,23,28,28,28,32], declared=True),
            W: PlayerFixture([6,7,8,15,16,17,24,25,26,29,29,29,32], declared=True),
        }, gold=33)
        self.room.ai.kick()
        await self.all_states(lambda m: m['player_view']['phase'] == 'WAITING_FOR_RESPONSES')
        view = self.views[0]['player_view']
        revision = view['revision']
        remaining = view['normal_tiles_remaining']
        for seat in (1, 2):
            self.assertIn('HU', [a['type'] for a in self.views[seat]['player_view']['legal_actions']])
        await asyncio.sleep(1)
        self.assertEqual(self.room.table.engine.state.revision, revision)
        self.assertEqual(self.room.table.view_for(E)['normal_tiles_remaining'], remaining)
        await self.act(1, 'PASS')
        self.assertEqual(self.views[0]['player_view']['phase'], 'WAITING_FOR_RESPONSES')
        await self.act(2, 'HU')
        for message in self.views.values():
            final = message['player_view']
            self.assertEqual(final['phase'], 'ROUND_END')
            self.assertEqual(final['result']['source'], 0)
            self.assertEqual(final['result']['winner'], 2)
            self.assertTrue(all('concealed_tiles' in p for p in final['players'].values()))
        payment = next(p for p in self.room.table.engine.state.result.settlement.items["payments"] if p["payer"] == E and p["receiver"] == W)
        self.assertEqual(payment["discard"], 0)
        revision = self.room.table.engine.state.revision
        await asyncio.sleep(0.6)
        self.assertEqual(self.room.table.engine.state.revision, revision)
        self.assert_private()

    async def test_dealer_win_keeps_dealer_on_next_round(self):
        from tests.test_gold import WAIT
        await self.setup_room()
        await self.fixture({E:PlayerFixture(WAIT+[31], declared=True, last_draw_type=31)}, gold=33)
        await self.act(0, 'HU')
        last = self.views[0]['player_view']
        self.assertEqual(last['result']['winner'], 0)
        self.assert_private()
        await self.ready_all(last)
        self.assertTrue(all(m['player_view']['dealer'] == 0 for m in self.views.values()))
        self.assert_private()

    async def test_local_debug_denies_remote_clients(self):
        from types import SimpleNamespace
        from lan_server import local_only
        for address in ('192.168.1.20', '10.0.0.3', None):
            with self.assertRaises(web.HTTPForbidden):
                local_only(SimpleNamespace(remote=address))
        local_only(SimpleNamespace(remote='127.0.0.1'))

    async def test_cross_origin_and_server_files_blocked(self):
        async with self.http.post(self.url + '/api/rooms', json={'nickname':'x'}, headers={'Origin':'https://other.example'}) as res:
            self.assertEqual(res.status, 403)
        for path in ('/lan_server.py', '/mahjong/game/engine.py', '/.git/config'):
            async with self.http.get(self.url + path) as res:
                self.assertEqual(res.status, 404)
        await self.post('/api/rooms', {'nickname': ''}, 400)
        await self.post('/api/rooms', {'nickname': 'x', 'seed': 42}, 400)
        async with self.http.get(self.url + '/local.html') as res:
            self.assertEqual(res.status, 200)
            self.assertIn('四家明牌', await res.text())


if __name__ == '__main__':
    unittest.main()


class FinishedRoomDeadlineTests(unittest.TestCase):
    def test_exact_deadline_across_float_precision_boundary(self):
        import math
        from lan_server import Room
        room = Room('ABC123')
        self.assertFalse(room.finished_expired(10000))
        room.finished_at = math.nextafter(8000.0, math.inf)
        deadline = room.finished_at + FINISHED_ROOM_TTL
        self.assertFalse(room.finished_expired(math.nextafter(deadline, -math.inf)))
        self.assertTrue(room.finished_expired(deadline))
        self.assertTrue(room.finished_expired(math.nextafter(deadline, math.inf)))
