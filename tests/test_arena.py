import concurrent.futures
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import chess
from fastapi import HTTPException
from fastapi.testclient import TestClient

from studio import core,arena,local_table,local_assessment as assessment
from studio.app import app
from studio.knowledge import store,placement,curriculum
from scripts import live_maintenance


class ArenaTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.old=core.DB;core.DB=Path(self.temp.name)/'studio.sqlite3'
        self.env=patch.dict(os.environ,{'CHESS_KNOWLEDGE_DB':str(Path(self.temp.name)/'knowledge.sqlite3')});self.env.start()
        core.setup();store.setup();self.clients=[TestClient(app) for _ in range(3)];self.ids=[];self.headers=[]
        for i,client in enumerate(self.clients):
            response=client.post('/api/auth/register',json={'email':f'arena{i}@example.test','password':'arena-test-password-12345'})
            self.assertEqual(response.status_code,201,response.text)
            me=client.get('/api/me').json();self.ids.append(me['id']);self.headers.append({'X-CSRF-Token':me['csrf']})

    def tearDown(self):
        for client in self.clients:client.close()
        core.DB=self.old;self.env.stop();self.temp.cleanup()

    def post(self,index,path,body=None):
        return self.clients[index].post(path,json=body or {},headers=self.headers[index])

    def pair(self,rated=True):
        first=self.post(0,'/api/arena/queue',{'control':'5+3','rated':rated});self.assertTrue(first.json()['waiting'])
        second=self.post(1,'/api/arena/queue',{'control':'5+3','rated':rated});self.assertEqual(second.status_code,200,second.text)
        return second.json()['game']

    def current(self,index):return self.clients[index].get('/api/arena/state').json()['game']

    def action(self,index,kind='move',uci='',version=None,nonce=None):
        game=self.current(index)
        return self.post(index,'/api/arena/games/'+game['id']+'/command',{'version':game['version'] if version is None else version,
                         'nonce':nonce or __import__('secrets').token_hex(16),'kind':kind,'uci':uci})

    def test_local_account_does_not_require_external_username(self):
        me=self.clients[0].get('/api/me').json();self.assertIsNone(me['chess_username'])
        state=self.clients[0].get('/api/arena/state').json()
        self.assertEqual(state['profile']['rating'],1200);self.assertTrue(state['profile']['provisional'])
        self.assertEqual(self.clients[0].get('/api/assessment').json()['requires_chess_com'],False)

    def test_queue_matches_same_pool_and_cancels_transactionally(self):
        game=self.pair();self.assertEqual(self.current(0)['id'],game['id'])
        self.assertEqual({self.current(0)['side'],game['side']},{'white','black'})
        with core.connection() as db:self.assertEqual(db.execute('SELECT count(*) FROM arena_queue').fetchone()[0],0)
        self.assertEqual(game['match']['mode'],'skill')

    def test_no_compatible_player_is_reported_without_a_fake_bot(self):
        self.post(0,'/api/arena/queue',{'control':'3+2'})
        other=self.post(1,'/api/arena/queue',{'control':'15+10'}).json()
        self.assertTrue(other['waiting']);self.assertNotIn('game',other)
        self.assertEqual(self.clients[0].delete('/api/arena/queue',headers=self.headers[0]).status_code,200)

    def test_wrong_turn_illegal_moves_csrf_and_foreign_game_are_rejected(self):
        self.pair();white=0 if self.current(0)['side']=='white' else 1;black=1-white
        self.assertEqual(self.action(black,uci='e7e5').status_code,409)
        self.assertEqual(self.action(white,uci='e2e5').status_code,422)
        game=self.current(white)
        path='/api/arena/games/'+game['id']+'/command'
        self.assertEqual(self.clients[white].post(path,json={'version':0,'nonce':'a'*32,'kind':'move','uci':'e2e4'}).status_code,403)
        self.assertEqual(self.clients[2].get('/api/arena/games/'+game['id']).status_code,404)
        self.assertEqual(self.post(2,path,{'version':0,'nonce':'a'*32,'kind':'move','uci':'e2e4'}).status_code,404)

    def test_idempotency_and_stale_version_never_duplicate_moves(self):
        self.pair();white=0 if self.current(0)['side']=='white' else 1
        one=self.action(white,uci='e2e4',nonce='a'*32,version=0);self.assertEqual(one.status_code,200,one.text)
        again=self.action(white,uci='e2e4',nonce='a'*32,version=0)
        self.assertEqual(len(again.json()['moves']),1)
        self.assertEqual(self.action(white,uci='d2d4',nonce='a'*32,version=0).status_code,409)
        self.assertEqual(self.action(1-white,uci='e7e5',version=0).status_code,409)

    def test_mate_saves_complete_owned_pgn_and_updates_rating_once(self):
        self.pair();white=0 if self.current(0)['side']=='white' else 1;black=1-white
        for index,uci in ((white,'f2f3'),(black,'e7e5'),(white,'g2g4'),(black,'d8h4')):
            response=self.action(index,uci=uci);self.assertEqual(response.status_code,200,response.text)
        g=response.json();self.assertEqual(g['result'],'0-1');self.assertEqual(g['reason'],'checkmate')
        for i in (0,1):
            recorded=self.clients[i].get('/api/games').json()['games'];self.assertEqual(len(recorded),1)
            replay=self.clients[i].get('/api/games/'+str(recorded[0]['id'])).json()
            self.assertEqual(len(replay['moves']),4);self.assertEqual(replay['owner_color'],self.current(i)['side'])
            profile=self.clients[i].get('/api/arena/state').json()['profile'];self.assertEqual(profile['rated_games'],1)
        self.action(black,'resign')
        self.assertEqual(self.clients[black].get('/api/arena/state').json()['profile']['rated_games'],1)

    def test_timeout_is_server_authoritative_and_survives_reconnect(self):
        g=self.pair();now=arena.millis()
        with core.connection() as db:db.execute('UPDATE arena_games SET white_ms=500,turn_at=? WHERE id=?',(now-1000,g['id']))
        state=self.current(0);self.assertEqual(state['status'],'finished');self.assertEqual(state['result'],'0-1');self.assertEqual(state['reason'],'timeout')
        self.assertEqual(self.current(1)['result'],'0-1')

    def test_due_clock_is_settled_even_when_both_browsers_are_closed(self):
        g=self.pair();at=arena.millis()
        with core.connection() as db:db.execute('UPDATE arena_games SET white_ms=1,turn_at=?,deadline_ms=? WHERE id=?',(at-1000,at-999,g['id']))
        self.assertEqual(arena.sweep_once(),1);self.assertEqual(arena.sweep_once(),0)
        with core.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM arena_seats').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT result FROM arena_games WHERE id=?',(g['id'],)).fetchone()[0],'0-1')

    def test_increment_uses_server_time_not_client_claims(self):
        self.pair();white=0 if self.current(0)['side']=='white' else 1
        before=self.current(white)['white_ms'];response=self.action(white,uci='e2e4')
        self.assertGreater(response.json()['white_ms'],before+2000)
        g=self.current(1-white)
        invalid=self.post(1-white,'/api/arena/games/'+g['id']+'/command',{'version':g['version'],'nonce':'c'*32,'kind':'move','uci':'e7e5','time':100000})
        self.assertEqual(invalid.status_code,422)

    def test_special_moves_follow_the_rules_library(self):
        sequences=[('e2e4','e7e5','g1f3','b8c6','f1c4','g8f6','e1g1'),
                   ('e2e4','a7a6','e4e5','d7d5','e5d6'),
                   ('a2a4','h7h5','a4a5','h5h4','a5a6','h4h3','a6b7','h3g2','b7a8q')]
        for line in sequences:
            self.pair(False);white=0 if self.current(0)['side']=='white' else 1
            expected=chess.Board()
            for i,uci in enumerate(line):
                expected.push_uci(uci);response=self.action(white if i%2==0 else 1-white,uci=uci)
                self.assertEqual(response.status_code,200,response.text);self.assertEqual(response.json()['fen'],expected.fen())
            self.action(white,'resign')

    def test_chat_ownership_limits_and_bounded_json(self):
        game=self.pair();path='/api/arena/games/'+game['id']+'/messages'
        self.assertEqual(self.post(2,path,{'body':'not my game'}).status_code,404)
        self.assertEqual(self.post(0,path,{'body':'<script>test</script>'}).status_code,200)
        self.assertEqual(self.current(1)['messages'][-1]['body'],'<script>test</script>')
        raw='['*50+'0'+']'*50
        response=self.clients[0].post(path,content=raw,headers={**self.headers[0],'Content-Type':'application/json'})
        self.assertEqual(response.status_code,400)
        response=self.clients[0].post(path,content='x'*8193,headers=self.headers[0]);self.assertEqual(response.status_code,413)

    def test_direct_friend_invite_is_unrated_and_cannot_be_stolen(self):
        code=self.post(0,'/api/arena/invites',{'control':'10+5','rated':True}).json()['code']
        self.assertEqual(self.post(0,'/api/arena/invites/'+code+'/join').status_code,409)
        g=self.post(1,'/api/arena/invites/'+code+'/join').json();self.assertFalse(g['rated'])
        self.assertEqual(self.post(2,'/api/arena/invites/'+code+'/join').status_code,404)

    def test_matchmaking_uses_level_readiness_style_and_wait_band(self):
        a={'rating':1200,'readiness':60,'games':5,'style_json':json.dumps({'plies':60,'captures':10,'checks':5,'central_pawns':10})}
        b={**a,'rating':1230,'readiness':62};far={**b,'rating':1900}
        self.assertIsNone(arena.match_score(a,far,0,False))
        close=arena.match_score(a,b,0,False);self.assertTrue(close['style_used']);self.assertEqual(close['readiness_gap'],2)
        self.assertGreater(arena.match_score(a,b,0,True)['score'],close['score'])
        self.assertIsNotNone(arena.match_score(a,{**b,'rating':1400},45,False))
        self.assertIsNone(arena.match_score(a,{**b,'rating':1600},300,False))

    def test_many_incompatible_waiters_do_not_hide_a_suitable_player(self):
        at=arena.millis()
        with core.connection() as db:
            for i in range(205):
                uid=db.execute('INSERT INTO users(email,pass_hash,created_at) VALUES(?,?,?)',(f'queue-fixture-{i}@example.test','test-only',core.now())).lastrowid
                arena.profile(db,uid);db.execute('UPDATE arena_profiles SET rating=? WHERE user_id=?',(1200 if i==204 else 2600,uid))
                db.execute('INSERT INTO arena_queue VALUES(?,?,?,?,?)',(uid,'5+3',1,at-2000+i,at))
        self.assertIn('game',arena.queue(self.ids[0],'5+3',True))

    def test_concurrent_pairing_never_creates_two_seats_for_one_person(self):
        for uid in self.ids:
            with core.connection() as db:arena.profile(db,uid)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda uid:arena.queue(uid,'5+3',True),self.ids))
        with core.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM arena_games WHERE status='active'").fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM arena_seats').fetchone()[0],2)

    def test_coaching_is_disabled_during_online_play_and_returns_after_finish(self):
        self.pair()
        self.assertEqual(self.post(0,'/api/knowledge/position',{'fen':chess.STARTING_FEN}).status_code,409)
        self.action(0,'abort')
        self.assertEqual(self.clients[0].get('/api/assessment').status_code,200)

    def test_local_hotseat_rules_and_finished_review_are_account_owned(self):
        g=self.post(0,'/api/table/games',{'white_name':'Ali','black_name':'Friend'}).json()
        for i,uci in enumerate(('f2f3','e7e5','g2g4','d8h4')):
            response=self.post(0,'/api/table/games/'+g['id']+'/move',{'version':i,'nonce':str(i)*32,'uci':uci})
            self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['result'],'0-1')
        self.assertEqual(self.post(1,'/api/table/games/'+g['id']+'/move',{'version':4,'nonce':'d'*32,'uci':'a2a3'}).status_code,404)
        rows=self.clients[0].get('/api/games').json()['games'];self.assertEqual(rows[0]['origin'],'table')

    def test_external_unlink_keeps_platform_game_records(self):
        self.pair();self.action(0,'resign')
        with core.connection() as db:db.execute("UPDATE users SET chess_username='old-account' WHERE id=?",(self.ids[0],))
        response=self.clients[0].put('/api/settings',headers=self.headers[0],json={'chess_username':''})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(len(self.clients[0].get('/api/games').json()['games']),1)

    def test_account_close_settles_game_and_preserves_opponents_record(self):
        self.pair()
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE');arena.close_account(db,self.ids[0]);db.execute('DELETE FROM users WHERE id=?',(self.ids[0],))
        self.assertEqual(self.current(1)['status'],'finished')
        with core.connection() as db:self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())

    def test_maintenance_never_stops_live_clocks_and_gate_prevents_new_pairing(self):
        self.pair()
        with self.assertRaises(live_maintenance.LiveGamesBusy):live_maintenance.enter(core.DB)
        self.assertEqual(self.current(0)['status'],'active')
        self.action(0,'abort')
        with live_maintenance.window(core.DB):
            self.post(0,'/api/arena/queue',{'control':'5+3'})
            blocked=self.post(1,'/api/arena/queue',{'control':'5+3'})
            self.assertEqual(blocked.status_code,503,blocked.text)
        self.assertEqual(self.post(1,'/api/arena/queue',{'control':'5+3'}).status_code,200)


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.old=core.DB;core.DB=Path(self.temp.name)/'studio.sqlite3'
        self.env=patch.dict(os.environ,{'CHESS_KNOWLEDGE_DB':str(Path(self.temp.name)/'knowledge.sqlite3')});self.env.start();core.setup();store.setup()
        with core.connection() as db:self.uid=db.execute('INSERT INTO users(email,pass_hash,created_at) VALUES(?,?,?)',('assessment@example.test','test-only',core.now())).lastrowid
        # Test-only legal mate references. Production uses the licensed imported bank.
        board=chess.Board()
        for uci in ('f2f3','e7e5','g2g4'):board.push_uci(uci)
        fen=board.fen();before=chess.Board();before.push_uci('f2f3');before.push_uci('e7e5')
        with store.connection() as db:
            for i in range(40):db.execute('INSERT INTO kc_puzzles VALUES(?,?,?,?,?,?,?,?,?)',('fixture'+str(i),before.fen(),fen,json.dumps(['g2g4','d8h4']),500+i*20,'mate mateIn1','', '', 'test-fixture'))
    def tearDown(self):core.DB=self.old;self.env.stop();self.temp.cleanup()
    def test_32_tasks_resume_do_not_leak_and_produce_readiness_not_elo(self):
        state=assessment.start(self.uid);self.assertEqual(assessment.start(self.uid)['id'],state['id'])
        seen=[]
        while not state['completed']:
            with core.connection() as db:saved=json.loads(db.execute('SELECT state_json FROM local_assessments WHERE id=?',(state['id'],)).fetchone()[0])
            task=saved['task']
            if task['kind']=='quiz':
                lesson=curriculum.lesson(task['id']);choice=task['order'].index(lesson['quiz']['answer'])
                self.assertNotIn('answer',state['task']);state=assessment.answer(self.uid,state['id'],state['version'],choice=choice)
            else:
                self.assertNotIn('moves_json',state['task']);seen.append(task['id'])
                self.assertIn('d8h4',state['task']['legal_moves']);state=assessment.answer(self.uid,state['id'],state['version'],uci='d8h4')
        self.assertEqual(len(set(seen)),24);self.assertEqual(state['result']['readiness_percent'],100)
        self.assertNotIn('elo',state['result']);self.assertEqual(state['result']['total'],32)
        with core.connection() as db:
            p=arena.profile(db,self.uid);self.assertEqual(p['rating'],1200);self.assertEqual(p['rated_games'],0);self.assertEqual(p['readiness'],100)
        self.assertEqual(placement.latest(self.uid)['source'],'local-32-v1')
        with self.assertRaises(HTTPException) as exhausted:assessment.start(self.uid)
        self.assertEqual(exhausted.exception.status_code,503)  # 16 unseen fixture positions remain: never recycle solved tests.

    def test_owner_version_and_illegal_board_guards(self):
        state=assessment.start(self.uid)
        with self.assertRaises(HTTPException) as error:assessment.answer(self.uid+999,state['id'],0,skip=True)
        self.assertEqual(error.exception.status_code,404)
        state=assessment.answer(self.uid,state['id'],0,skip=True)
        with self.assertRaises(HTTPException) as error:assessment.answer(self.uid,state['id'],0,skip=True)
        self.assertEqual(error.exception.status_code,409)
        with self.assertRaises(HTTPException) as error:assessment.answer(self.uid,state['id'],state['version'],uci='a1a8')
        self.assertEqual(error.exception.status_code,422)


if __name__=='__main__':unittest.main()
