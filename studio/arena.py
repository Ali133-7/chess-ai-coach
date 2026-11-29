"""Local accounts, authoritative chess and clocks, transactional skill matchmaking.

HTTP mutations use Studio authentication/CSRF. SSE only publishes the caller's
state; SQLite is authoritative across reconnects and process restarts.
"""
import asyncio
import json
import secrets
import time
from datetime import datetime, timezone

import chess
import chess.pgn
from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from . import core

CONTROLS = {'3+2': (180, 2), '5+3': (300, 3), '10+5': (600, 5), '15+10': (900, 10)}
INITIAL_GAP,MAX_GAP,GAP_PER_SECOND=150,300,5


def millis():
    return time.time_ns() // 1_000_000


def setup(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS arena_profiles(
      user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      display_name TEXT NOT NULL, rating INTEGER NOT NULL DEFAULT 1200,
      rated_games INTEGER NOT NULL DEFAULT 0, games INTEGER NOT NULL DEFAULT 0,
      readiness REAL, style_json TEXT NOT NULL DEFAULT '{}', last_seen INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS arena_games(
      id TEXT PRIMARY KEY, white_id INTEGER REFERENCES users(id) ON DELETE SET NULL,black_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
      white_name TEXT NOT NULL,black_name TEXT NOT NULL,status TEXT NOT NULL,result TEXT NOT NULL DEFAULT '*',
      reason TEXT NOT NULL DEFAULT '',control TEXT NOT NULL,rated INTEGER NOT NULL,
      fen TEXT NOT NULL,moves_json TEXT NOT NULL DEFAULT '[]',version INTEGER NOT NULL DEFAULT 0,
      white_ms INTEGER NOT NULL,black_ms INTEGER NOT NULL,turn_at INTEGER NOT NULL,
      deadline_ms INTEGER NOT NULL DEFAULT 0,
      draw_by INTEGER,match_json TEXT NOT NULL,created_at INTEGER NOT NULL,finished_at INTEGER);
    CREATE INDEX IF NOT EXISTS arena_white_history ON arena_games(white_id,created_at DESC);
    CREATE INDEX IF NOT EXISTS arena_black_history ON arena_games(black_id,created_at DESC);
    CREATE INDEX IF NOT EXISTS arena_profile_rating ON arena_profiles(rating);
    CREATE TABLE IF NOT EXISTS arena_seats(user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      game_id TEXT NOT NULL REFERENCES arena_games(id));
    CREATE TABLE IF NOT EXISTS arena_queue(user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      control TEXT NOT NULL,rated INTEGER NOT NULL,joined_at INTEGER NOT NULL,heartbeat INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS arena_queue_pool ON arena_queue(control,rated,joined_at);
    CREATE INDEX IF NOT EXISTS arena_queue_heartbeat ON arena_queue(heartbeat);
    CREATE TABLE IF NOT EXISTS arena_invites(code TEXT PRIMARY KEY,owner INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      control TEXT NOT NULL,expires INTEGER NOT NULL,game_id TEXT);
    CREATE TABLE IF NOT EXISTS arena_commands(game_id TEXT NOT NULL REFERENCES arena_games(id),user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      nonce TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(game_id,user_id,nonce));
    CREATE TABLE IF NOT EXISTS arena_messages(id INTEGER PRIMARY KEY,game_id TEXT NOT NULL REFERENCES arena_games(id),
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,body TEXT NOT NULL,created_at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS arena_chat ON arena_messages(game_id,id);
    CREATE TABLE IF NOT EXISTS arena_streams(token TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,expires INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS arena_stream_owner ON arena_streams(user_id,expires);
    ''')
    columns={r['name'] for r in db.execute('PRAGMA table_info(arena_games)')}
    if 'deadline_ms' not in columns:db.execute('ALTER TABLE arena_games ADD COLUMN deadline_ms INTEGER NOT NULL DEFAULT 0')
    db.execute("UPDATE arena_games SET deadline_ms=turn_at+CASE WHEN fen LIKE '% w %' THEN white_ms ELSE black_ms END WHERE status='active' AND deadline_ms=0")
    db.execute('CREATE INDEX IF NOT EXISTS arena_due_clock ON arena_games(status,deadline_ms)')


def profile(db, uid):
    row=db.execute('SELECT * FROM arena_profiles WHERE user_id=?',(uid,)).fetchone()
    if row:return dict(row)
    db.execute('INSERT OR IGNORE INTO arena_profiles(user_id,display_name) VALUES(?,?)', (uid, 'Player ' + str(uid)))
    return dict(db.execute('SELECT * FROM arena_profiles WHERE user_id=?',(uid,)).fetchone())


def public_profile(p):
    style = json.loads(p['style_json'])
    return {k: p[k] for k in ('user_id', 'display_name', 'rating', 'rated_games', 'games', 'readiness')} | {
        'provisional': p['rated_games'] < 20, 'style': style,
        'rating_basis': 'Local Elo, initial 1200; K=40 for first 30 rated games, then 20. Not Chess.com/FIDE Elo.',
        'style_ready': p['games'] >= 3 and style.get('plies', 0) >= 40}


def active(db, uid):
    row = db.execute('SELECT g.* FROM arena_games g JOIN arena_seats s ON s.game_id=g.id WHERE s.user_id=?', (uid,)).fetchone()
    return dict(row) if row else None


def owned(db, gid, uid):
    row = db.execute('SELECT * FROM arena_games WHERE id=? AND (white_id=? OR black_id=?)', (gid, uid, uid)).fetchone()
    if not row:
        raise HTTPException(404, 'Game not found / المباراة غير موجودة')
    return dict(row)


def board_for(g):
    board = chess.Board()
    for item in json.loads(g['moves_json']):
        board.push_uci(item['uci'])
    return board


def remaining(g, at):
    w, b = g['white_ms'], g['black_ms']
    if g['status'] == 'active':
        elapsed = max(0, at - g['turn_at'])
        if chess.Board(g['fen']).turn:
            w = max(0, w - elapsed)
        else:
            b = max(0, b - elapsed)
    return w, b


def update_style(db, uid, board, colour):
    p = profile(db, uid)
    style = json.loads(p['style_json'])
    counts = {k: style.get(k, 0) for k in ('plies', 'captures', 'checks', 'castle_early', 'central_pawns')}
    replay = chess.Board()
    for move in board.move_stack:
        if replay.turn == colour:
            counts['plies'] += 1
            counts['captures'] += int(replay.is_capture(move))
            counts['checks'] += int(replay.gives_check(move))
            counts['castle_early'] += int(replay.is_castling(move) and replay.fullmove_number <= 10)
            counts['central_pawns'] += int(replay.piece_type_at(move.from_square) == chess.PAWN and chess.square_file(move.to_square) in (3, 4))
        replay.push(move)
    db.execute('UPDATE arena_profiles SET games=games+1,style_json=? WHERE user_id=?', (json.dumps(counts), uid))


def save_record(db, g, board):
    game = chess.pgn.Game.from_board(board)
    date = datetime.fromtimestamp(g['created_at'] / 1000, timezone.utc)
    game.headers.update(Event='Chess Studio online', Site='Chess Studio', Date=date.strftime('%Y.%m.%d'),
                        White=g['white_name'], Black=g['black_name'], Result=g['result'],
                        TimeControl=str(CONTROLS[g['control']][0]) + '+' + str(CONTROLS[g['control']][1]),
                        Termination=g['reason'])
    for uid, colour in ((g['white_id'], 'white'), (g['black_id'], 'black')):
        db.execute('''INSERT OR IGNORE INTO games(user_id,external_id,url,pgn,finished_at,white,black,result,time_class,
                      stage,created_at,origin,owner_color) VALUES(?,?,?,?,?,?,?,?,?,'pending',?,'arena',?)''',
                   (uid, 'arena:' + g['id'], '', str(game), g['finished_at']//1000, g['white_name'], g['black_name'],
                    g['result'], 'blitz' if CONTROLS[g['control']][0] < 600 else 'rapid', core.now(), colour))


def finish(db, g, result, reason, at, board=None):
    if g['status'] != 'active':
        return
    board = board or board_for(g)
    w,b=remaining(g,at)
    g.update(status='finished', result=result, reason=reason, finished_at=at, version=g['version']+1,white_ms=w,black_ms=b)
    db.execute('UPDATE arena_games SET status=?,result=?,reason=?,finished_at=?,version=?,white_ms=?,black_ms=? WHERE id=? AND status=\'active\'',
               ('finished', result, reason, at, g['version'], w,b,g['id']))
    db.execute('DELETE FROM arena_seats WHERE game_id=?', (g['id'],))
    if result != '*':
        if g['rated']:
            a, b = profile(db, g['white_id']), profile(db, g['black_id'])
            score = {'1-0': 1, '0-1': 0, '1/2-1/2': .5}[result]
            expected = 1 / (1 + 10 ** ((b['rating']-a['rating'])/400))
            for p, actual, exp in ((a, score, expected), (b, 1-score, 1-expected)):
                rating = max(100, min(3500, round(p['rating']+(40 if p['rated_games'] < 30 else 20)*(actual-exp))))
                db.execute('UPDATE arena_profiles SET rating=?,rated_games=rated_games+1 WHERE user_id=?', (rating, p['user_id']))
        if board.ply():
            update_style(db, g['white_id'], board, chess.WHITE)
            update_style(db, g['black_id'], board, chess.BLACK)
        save_record(db, g, board)


def expire(db, g, at):
    if not g or g['status'] != 'active':
        return
    w, b = remaining(g, at)
    if not w or not b:
        board = board_for(g)
        loser = board.turn
        result = '1/2-1/2' if board.has_insufficient_material(not loser) else ('0-1' if loser else '1-0')
        g['white_ms'], g['black_ms'] = w, b
        db.execute('UPDATE arena_games SET white_ms=?,black_ms=? WHERE id=?', (w, b, g['id']))
        finish(db, g, result, 'timeout', at, board)


def packed(db, g, uid, at=None):
    at = at or millis()
    board = chess.Board(g['fen'])
    white, black = remaining(g, at)
    opponent = g['black_id'] if uid == g['white_id'] else g['white_id']
    seen = db.execute('SELECT last_seen FROM arena_profiles WHERE user_id=?', (opponent,)).fetchone()
    messages = [dict(x) for x in db.execute('SELECT id,user_id,body,created_at FROM arena_messages WHERE game_id=? ORDER BY id DESC LIMIT 50', (g['id'],))][::-1]
    review=db.execute('SELECT id FROM games WHERE user_id=? AND external_id=?',(uid,'arena:'+g['id'])).fetchone() if g['status']=='finished' else None
    return {k: g[k] for k in ('id','status','result','reason','control','rated','fen','version','draw_by','white_name','black_name')} | {
        'mode':'online',
        'review_game_id':review[0] if review else None,
        'side': 'white' if uid == g['white_id'] else 'black', 'white_ms': white, 'black_ms': black,
        'server_now': at, 'legal_moves': [m.uci() for m in board.legal_moves] if g['status']=='active' and board.turn==(uid==g['white_id']) else [],
        'moves': json.loads(g['moves_json']), 'messages': messages, 'opponent_online': bool(seen and at-seen[0] < 20000),
        'match': {k:v for k,v in json.loads(g['match_json']).items() if k!='readiness_gap'}}


def match_score(a, b, age, recent):
    distance = abs(a['rating']-b['rating'])
    band = min(MAX_GAP, INITIAL_GAP + age*GAP_PER_SECOND)
    if distance > band:
        return None
    readiness = abs(a['readiness']-b['readiness'])/100 if a['readiness'] is not None and b['readiness'] is not None else .5
    sa, sb = json.loads(a['style_json']), json.loads(b['style_json'])
    ready = a['games'] >= 3 and b['games'] >= 3 and min(sa.get('plies',0), sb.get('plies',0)) >= 40
    style = sum(abs(sa.get(k,0)/sa['plies']-sb.get(k,0)/sb['plies']) for k in ('captures','checks','central_pawns'))/3 if ready else .5
    # Rating dominates. Early assessment refines provisional pairings, and
    # modest style diversity gives practice against different observed habits.
    score = .70*distance/MAX_GAP + .15*readiness + .10*(1-style) + (.25 if recent else 0) - .05*min(age/60,1)
    return {'score': round(score,5), 'rating_gap': distance, 'rating_band': round(band),
            'readiness_gap': round(readiness*100,1) if a['readiness'] is not None and b['readiness'] is not None else None,
            'assessment_used':a['readiness'] is not None and b['readiness'] is not None,
            'style_used': ready, 'recent_rematch': recent, 'basis': 'rating .70; assessment .15; observed style diversity .10; waiting .05; recent rematch penalty .25'}


def create_game(db, a, b, control, rated, match, at):
    gate=db.execute("SELECT value FROM app_config WHERE key='arena_maintenance_gate'").fetchone()
    if gate and int(gate[0].split(':',1)[0])>at:
        raise HTTPException(503,'Brief maintenance; no live game was started / صيانة قصيرة؛ لم تبدأ مباراة جديدة')
    if active(db,a['user_id']) or active(db,b['user_id']):
        raise HTTPException(409, 'A player is already in a game / أحد اللاعبين في مباراة')
    if secrets.randbelow(2):
        a, b = b, a
    match={**match,'white_rating':a['rating'],'black_rating':b['rating'],
           'white_provisional':a['rated_games']<20,'black_provisional':b['rated_games']<20}
    gid = secrets.token_hex(16)
    ms = CONTROLS[control][0]*1000
    db.execute('''INSERT INTO arena_games(id,white_id,black_id,white_name,black_name,status,control,rated,fen,
                  white_ms,black_ms,turn_at,deadline_ms,match_json,created_at) VALUES(?,?,?,?,?,'active',?,?,?,?,?,?,?,?,?)''',
               (gid,a['user_id'],b['user_id'],a['display_name'],b['display_name'],control,int(rated),chess.STARTING_FEN,ms,ms,at,at+ms,json.dumps(match),at))
    db.executemany('INSERT INTO arena_seats VALUES(?,?)', [(a['user_id'],gid),(b['user_id'],gid)])
    db.executemany('DELETE FROM arena_queue WHERE user_id=?', [(a['user_id'],),(b['user_id'],)])
    return owned(db,gid,a['user_id'])


def queue(uid, control, rated):
    at = millis()
    with core.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        a = profile(db,uid)
        g = active(db,uid)
        expire(db,g,at)
        a=profile(db,uid)
        if active(db,uid):
            return {'game': packed(db,g,uid,at)}
        db.execute('DELETE FROM arena_queue WHERE heartbeat<?', (at-30000,))
        db.execute('UPDATE arena_profiles SET last_seen=? WHERE user_id=?', (at,uid))
        old = db.execute('SELECT * FROM arena_queue WHERE user_id=?', (uid,)).fetchone()
        if old and (old['control'] != control or old['rated'] != int(rated)):
            raise HTTPException(409, 'Cancel the existing search first / ألغ البحث السابق أولاً')
        db.execute('INSERT INTO arena_queue VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET heartbeat=excluded.heartbeat', (uid,control,int(rated),at,at))
        joined = old['joined_at'] if old else at
        candidates = db.execute('''SELECT p.*,q.joined_at FROM arena_queue q JOIN arena_profiles p ON p.user_id=q.user_id
            JOIN users u ON u.id=q.user_id WHERE q.control=? AND q.rated=? AND q.user_id<>? AND u.disabled=0
            AND p.rating BETWEEN ? AND ?
            AND NOT EXISTS(SELECT 1 FROM arena_seats s WHERE s.user_id=q.user_id)
            ORDER BY abs(p.rating-?),q.joined_at LIMIT 200''', (control,int(rated),uid,max(100,a['rating']-MAX_GAP),a['rating']+MAX_GAP,a['rating'])).fetchall()
        choices = []
        recent_games=db.execute('SELECT white_id,black_id FROM arena_games WHERE (white_id=? OR black_id=?) AND created_at>? ORDER BY created_at DESC LIMIT 20',
                                (uid,uid,at-3600000)).fetchall()
        rivals={r['black_id'] if r['white_id']==uid else r['white_id'] for r in recent_games}
        for row in candidates:
            b = dict(row)
            recent = b['user_id'] in rivals
            value = match_score(a,b,max(at-joined,at-b['joined_at'])/1000,recent)
            if value:
                choices.append((value['score'],b['joined_at'],b,value))
        if choices:
            _, _, b, value = min(choices,key=lambda x:(x[0],x[1],x[2]['user_id']))
            g = create_game(db,a,b,control,rated,{'mode':'skill',**value},at)
            return {'game': packed(db,g,uid,at)}
        return {'waiting': True, 'joined_at': joined, 'pool': len(candidates), 'rating_band': min(MAX_GAP,round(INITIAL_GAP+(at-joined)*GAP_PER_SECOND/1000)),
                'notice': 'No compatible online opponent yet; invite a friend or choose training. No bot is presented as a person.'}


def command(uid, gid, version, nonce, kind, uci=''):
    at = millis()
    payload = json.dumps([version,kind,uci])
    with core.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        g = owned(db,gid,uid)
        previous = db.execute('SELECT payload FROM arena_commands WHERE game_id=? AND user_id=? AND nonce=?', (gid,uid,nonce)).fetchone()
        if previous:
            if previous[0] != payload:
                raise HTTPException(409,'Command ID reused / أُعيد استخدام رمز الطلب')
            return packed(db,g,uid,at)
        expire(db,g,at)
        if g['status'] != 'active':
            return packed(db,g,uid,at)
        if version != g['version']:
            raise HTTPException(409,'Board changed; synchronize / تغيرت الرقعة؛ أعد المزامنة')
        board = board_for(g)
        if kind == 'move':
            if board.turn != (uid == g['white_id']):
                raise HTTPException(409,'Wait for your turn / انتظر دورك')
            try:
                move = board.parse_uci(uci)
            except ValueError:
                raise HTTPException(422,'Illegal move / نقلة غير قانونية') from None
            w, b = remaining(g,at)
            increment = CONTROLS[g['control']][1]*1000
            if board.turn: w += increment
            else: b += increment
            moves = json.loads(g['moves_json'])
            san = board.san(move)
            board.push(move)
            moves.append({'ply':board.ply(),'uci':uci,'san':san,'fen_after':board.fen()})
            g.update(fen=board.fen(),moves_json=json.dumps(moves),version=g['version']+1,white_ms=w,black_ms=b,turn_at=at,draw_by=None)
            db.execute('UPDATE arena_games SET fen=?,moves_json=?,version=?,white_ms=?,black_ms=?,turn_at=?,deadline_ms=?,draw_by=NULL WHERE id=?',
                       (g['fen'],g['moves_json'],g['version'],w,b,at,at+(w if board.turn else b),gid))
            outcome = board.outcome(claim_draw=False)
            if outcome: finish(db,g,outcome.result(),outcome.termination.name.lower(),at,board)
            elif board.ply() >= 600: finish(db,g,'1/2-1/2','platform_600_ply_limit',at,board)
        elif kind == 'resign':
            finish(db,g,'0-1' if uid==g['white_id'] else '1-0','resignation',at,board)
        elif kind == 'abort':
            if board.ply() >= 2: raise HTTPException(409,'Abort is available before two half-moves only / الإلغاء في البداية فقط')
            finish(db,g,'*','aborted',at,board)
        elif kind == 'offer_draw':
            g.update(draw_by=uid,version=g['version']+1)
            db.execute('UPDATE arena_games SET draw_by=?,version=? WHERE id=?',(uid,g['version'],gid))
        elif kind == 'accept_draw':
            if not g['draw_by'] or g['draw_by']==uid: raise HTTPException(409,'No opponent draw offer / لا يوجد عرض تعادل من الخصم')
            finish(db,g,'1/2-1/2','agreement',at,board)
        elif kind == 'claim_draw':
            if board.turn != (uid==g['white_id']) or not board.can_claim_draw(): raise HTTPException(409,'No legal draw claim / لا يحق طلب التعادل هنا')
            finish(db,g,'1/2-1/2','claimed_draw',at,board)
        db.execute('INSERT INTO arena_commands VALUES(?,?,?,?)',(gid,uid,nonce,payload))
        return packed(db,g,uid,at)


def bundle(uid, previous=None, touch=False):
    at = millis()
    with core.connection() as db:
        if touch:db.execute('BEGIN IMMEDIATE')
        p = profile(db,uid)
        if touch:
            db.execute('UPDATE arena_profiles SET last_seen=? WHERE user_id=?',(at,uid))
            db.execute('UPDATE arena_queue SET heartbeat=? WHERE user_id=?',(at,uid))
        g = active(db,uid)
        if not g:
            gate=db.execute("SELECT value FROM app_config WHERE key='arena_maintenance_gate'").fetchone()
            if gate and int(gate[0].split(':',1)[0])>at:
                return {'maintenance':True,'server_now':at,'signature':['maintenance']}
        if g and g['status']=='active' and min(remaining(g,at))==0 and not touch:
            db.execute('BEGIN IMMEDIATE');g=active(db,uid)
        expire(db,g,at)
        p=profile(db,uid)
        # Keep the last result available when a game ended from the other tab.
        if not g:
            row = db.execute('SELECT * FROM arena_games WHERE white_id=? OR black_id=? ORDER BY created_at DESC LIMIT 1',(uid,uid)).fetchone()
            g = dict(row) if row else None
        q = db.execute('SELECT * FROM arena_queue WHERE user_id=? AND heartbeat>?',(uid,at-30000)).fetchone()
        chat_id = db.execute('SELECT max(id) FROM arena_messages WHERE game_id=?',(g['id'],)).fetchone()[0] if g else None
        signature = [g['id'] if g else None,g['version'] if g else None,chat_id,q['joined_at'] if q else None]
        value = {'server_now':at,'signature':signature}
        if signature != previous:
            value.update(profile=public_profile(p), game=packed(db,g,uid,at) if g else None, queue=dict(q) if q else None)
        else:
            value['heartbeat'] = True
            if g:
                opponent=g['black_id'] if uid==g['white_id'] else g['white_id']
                seen=db.execute('SELECT last_seen FROM arena_profiles WHERE user_id=?',(opponent,)).fetchone()
                value['opponent_online']=bool(seen and at-seen[0]<20000)
        return value


def assistance_guard(uid,path):
    help_route=path.startswith(('/api/teacher/','/api/play/','/api/assessment','/api/knowledge/position','/api/knowledge/move',
                                '/api/knowledge/recognize','/api/knowledge/openings','/api/learning/')) or '/coach/' in path or path.endswith('/reanalyze')
    if help_route:
        with core.connection() as db:
            if db.execute('SELECT 1 FROM arena_seats WHERE user_id=?',(uid,)).fetchone():
                raise HTTPException(409,'Learning assistance is paused during your live game / تتوقف مساعدة التدريب أثناء المباراة الحية')


def close_account(db,uid):
    g=active(db,uid)
    if g:finish(db,g,'0-1' if uid==g['white_id'] else '1-0','account_closed',millis())
    db.execute("UPDATE arena_games SET white_name='Deleted player' WHERE white_id=?",(uid,))
    db.execute("UPDATE arena_games SET black_name='Deleted player' WHERE black_id=?",(uid,))


def sweep_once():
    at=millis()
    with core.connection() as db:
        due=[r[0] for r in db.execute("SELECT id FROM arena_games WHERE status='active' AND deadline_ms<=? ORDER BY deadline_ms LIMIT 100",(at,))]
    for gid in due:
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT * FROM arena_games WHERE id=? AND status='active'",(gid,)).fetchone()
            if row:expire(db,dict(row),millis())
    return len(due)


async def clock_loop():
    while True:
        await asyncio.sleep(2)
        try:await asyncio.to_thread(sweep_once)
        except asyncio.CancelledError:raise
        except Exception:
            import logging
            logging.getLogger('studio.arena').exception('Live clock sweep failed; requests still validate the authoritative clock')


def install(app, auth, ratelimit):
    tasks={}
    @app.on_event('startup')
    async def start_clocks():
        loop=asyncio.get_running_loop()
        if loop not in tasks:tasks[loop]=asyncio.create_task(clock_loop())
    @app.on_event('shutdown')
    async def stop_clocks():
        task=tasks.pop(asyncio.get_running_loop(),None)
        if task:
            task.cancel()
            try:await task
            except asyncio.CancelledError:pass
    class Strict(BaseModel):
        model_config = ConfigDict(extra='forbid')
    class Join(Strict):
        control: Literal['3+2','5+3','10+5','15+10']='5+3'
        rated: bool=True
    class Name(Strict):
        display_name: str=Field(min_length=2,max_length=30)
    class Command(Strict):
        version: int=Field(ge=0,le=5000)
        nonce: str=Field(pattern='^[a-zA-Z0-9_-]{16,64}$')
        kind: Literal['move','resign','abort','offer_draw','accept_draw','claim_draw']
        uci: str=Field(default='',pattern='^$|^[a-h][1-8][a-h][1-8][qrbn]?$')
    class Message(Strict):
        body: str=Field(min_length=1,max_length=300)

    @app.get('/api/arena/state')
    def state(user=Depends(auth)):
        return bundle(user['id'],touch=True)

    @app.put('/api/arena/profile')
    def name(body:Name,user=Depends(auth)):
        value=' '.join(body.display_name.split())
        if len(value)<2 or any(ord(x)<32 or 0x202a<=ord(x)<=0x202e or 0x2066<=ord(x)<=0x2069 for x in value):
            raise HTTPException(422,'Invalid display name / اسم عرض غير صالح')
        with core.connection() as db:
            profile(db,user['id'])
            db.execute('UPDATE arena_profiles SET display_name=? WHERE user_id=?',(value,user['id']))
            return public_profile(profile(db,user['id']))

    @app.post('/api/arena/queue')
    def join(body:Join,user=Depends(auth)):
        ratelimit('arena-search:'+str(user['id']),40,60)
        return queue(user['id'],body.control,body.rated)

    @app.delete('/api/arena/queue')
    def cancel(user=Depends(auth)):
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE');g=active(db,user['id'])
            if g:return {'cancelled':False,'game':packed(db,g,user['id'])}
            db.execute('DELETE FROM arena_queue WHERE user_id=?',(user['id'],))
        return {'cancelled':True}

    @app.post('/api/arena/invites')
    def invite(body:Join,user=Depends(auth)):
        ratelimit('arena-invite:'+str(user['id']),10,300)
        at=millis()
        with core.connection() as db:
            profile(db,user['id'])
            g=active(db,user['id']);expire(db,g,at)
            if active(db,user['id']):raise HTTPException(409,'Finish your game first / أكمل المباراة الحالية')
            db.execute('UPDATE arena_profiles SET last_seen=? WHERE user_id=?',(at,user['id']))
            db.execute('DELETE FROM arena_invites WHERE owner=? AND game_id IS NULL',(user['id'],))
            code=secrets.token_urlsafe(18)
            db.execute('INSERT INTO arena_invites VALUES(?,?,?,?,NULL)',(code,user['id'],body.control,at+900000))
        return {'code':code,'expires':at+900000,'rated':False,'url':'/?arena='+code}

    @app.post('/api/arena/invites/{code}/join')
    def accept(code:str,user=Depends(auth)):
        if len(code)>40:raise HTTPException(404,'Invite not found')
        ratelimit('arena-accept:'+str(user['id']),15,60)
        at=millis()
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM arena_invites WHERE code=?',(code,)).fetchone()
            if not row or row['expires']<at:raise HTTPException(404,'Invite expired / انتهت الدعوة')
            if row['game_id']:
                return packed(db,owned(db,row['game_id'],user['id']),user['id'],at)
            if row['owner']==user['id']:raise HTTPException(409,'Share with another player / أرسل الدعوة للاعب آخر')
            enabled=db.execute('SELECT disabled FROM users WHERE id=?',(row['owner'],)).fetchone()
            a,b=profile(db,row['owner']),profile(db,user['id'])
            if not enabled or enabled[0] or at-a['last_seen']>30000:raise HTTPException(409,'Friend is offline / الصديق غير متصل')
            for uid in (a['user_id'],b['user_id']):expire(db,active(db,uid),at)
            g=create_game(db,a,b,row['control'],False,{'mode':'friend','basis':'Direct invitation; unrated'},at)
            db.execute('UPDATE arena_invites SET game_id=? WHERE code=?',(g['id'],code))
            return packed(db,g,user['id'],at)

    @app.post('/api/arena/games/{gid}/command')
    def play(gid:str,body:Command,user=Depends(auth)):
        ratelimit('arena-command:'+str(user['id']),60,10)
        return command(user['id'],gid,body.version,body.nonce,body.kind,body.uci)

    @app.get('/api/arena/games/{gid}')
    def game(gid:str,user=Depends(auth)):
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE');g=owned(db,gid,user['id']);expire(db,g,millis())
            return packed(db,g,user['id'])

    @app.post('/api/arena/games/{gid}/messages')
    def message(gid:str,body:Message,user=Depends(auth)):
        ratelimit('arena-chat:'+str(user['id']),10,60)
        with core.connection() as db:
            g=owned(db,gid,user['id'])
            if g['status']!='active':raise HTTPException(409,'Chat is available during the game / المحادثة أثناء المباراة فقط')
            if db.execute('SELECT count(*) FROM arena_messages WHERE game_id=?',(gid,)).fetchone()[0]>=200:raise HTTPException(429,'Game chat limit reached')
            text=' '.join(body.body.split())
            if not text:raise HTTPException(422,'Empty message')
            db.execute('INSERT INTO arena_messages(game_id,user_id,body,created_at) VALUES(?,?,?,?)',(gid,user['id'],text,millis()))
        return {'sent':True}

    @app.get('/api/arena/events')
    async def events(request:Request,user=Depends(auth)):
        uid=user['id'];token=secrets.token_hex(16)
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            gate=db.execute("SELECT value FROM app_config WHERE key='arena_maintenance_gate'").fetchone()
            if gate and int(gate[0].split(':',1)[0])>millis():raise HTTPException(503,'Brief maintenance / صيانة قصيرة')
            db.execute('DELETE FROM arena_streams WHERE expires<?',(millis(),))
            if db.execute('SELECT count(*) FROM arena_streams WHERE user_id=?',(uid,)).fetchone()[0]>=3:raise HTTPException(429,'Close an extra game tab / أغلق تبويب لعب إضافياً')
            db.execute('INSERT INTO arena_streams VALUES(?,?,?)',(token,uid,millis()+30000))
        async def stream():
            previous=None;last_touch=0
            try:
                while not await request.is_disconnected():
                    touch=millis()-last_touch>=10000
                    if touch:
                        await auth(request)  # Expired/disabled/MFA-revoked sessions cannot keep streaming.
                        with core.connection() as db:db.execute('UPDATE arena_streams SET expires=? WHERE token=?',(millis()+30000,token))
                        last_touch=millis()
                    value=await asyncio.to_thread(bundle,uid,previous,touch)
                    if not value.get('heartbeat') or touch:
                        yield 'data: '+json.dumps(value,separators=(',',':'))+'\n\n'
                    if value.get('maintenance'):return
                    previous=value['signature']
                    await asyncio.sleep(.5)
            except (HTTPException,asyncio.CancelledError):
                return
            finally:
                with core.connection() as db:db.execute('DELETE FROM arena_streams WHERE token=?',(token,))
        return StreamingResponse(stream(),media_type='text/event-stream',headers={'X-Accel-Buffering':'no','Cache-Control':'no-store'})
