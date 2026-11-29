"""Unrated pass-and-play on one device; rules and records still live on server."""
import json
import secrets
from datetime import datetime,timezone

import chess
import chess.pgn
from fastapi import Depends, HTTPException
from pydantic import BaseModel,ConfigDict,Field

from . import core


def setup(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS local_table_games(
      id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      white_name TEXT NOT NULL,black_name TEXT NOT NULL,moves_json TEXT NOT NULL DEFAULT '[]',
      version INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'active',result TEXT NOT NULL DEFAULT '*',created_at TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS local_table_owner ON local_table_games(user_id,created_at DESC);
      CREATE UNIQUE INDEX IF NOT EXISTS local_table_active ON local_table_games(user_id) WHERE status='active';''')


def owned(db,gid,uid):
    row=db.execute('SELECT * FROM local_table_games WHERE id=? AND user_id=?',(gid,uid)).fetchone()
    if not row:raise HTTPException(404,'Table game not found / المباراة المحلية غير موجودة')
    return dict(row)


def pack(g,db=None):
    board=chess.Board();moves=[]
    for item in json.loads(g['moves_json']):
        uci=item['uci'];san=board.san(chess.Move.from_uci(uci));board.push_uci(uci)
        moves.append({'uci':uci,'san':san,'ply':board.ply(),'fen_after':board.fen()})
    review=None
    if g['status']=='finished':
        if db:review=db.execute('SELECT id FROM games WHERE user_id=? AND external_id=?',(g['user_id'],'table:'+g['id'])).fetchone()
        else:
            with core.connection() as read:review=read.execute('SELECT id FROM games WHERE user_id=? AND external_id=?',(g['user_id'],'table:'+g['id'])).fetchone()
    return {k:g[k] for k in ('id','white_name','black_name','version','status','result')} | {
        'review_game_id':review[0] if review else None,
        'mode':'table','rated':False,'side':'both','fen':board.fen(),'moves':moves,
        'legal_moves':[m.uci() for m in board.legal_moves] if g['status']=='active' else [],'messages':[],
        'reason':'local_table','match':{'mode':'table','basis':'Two people on one device, without rating or clock'}}


def move(uid,gid,version,nonce,uci='',resign=False):
    with core.connection() as db:
        db.execute('BEGIN IMMEDIATE');g=owned(db,gid,uid);items=json.loads(g['moves_json'])
        for item in items:
            if item.get('nonce')==nonce:
                if item['uci']!=uci:raise HTTPException(409,'Command ID reused')
                return pack(g)
        if g['status']!='active':return pack(g)
        if g['version']!=version:raise HTTPException(409,'Synchronize the board / أعد مزامنة الرقعة')
        board=chess.Board()
        for item in items:board.push_uci(item['uci'])
        if resign:result='0-1' if board.turn else '1-0'
        else:
            try:board.push_uci(uci)
            except ValueError:raise HTTPException(422,'Illegal move / نقلة غير قانونية') from None
            items.append({'uci':uci,'nonce':nonce})
            outcome=board.outcome(claim_draw=True)
            result=outcome.result() if outcome else '1/2-1/2' if len(items)>=600 else '*'
        g.update(moves_json=json.dumps(items),version=g['version']+1,status='active' if result=='*' else 'finished',result=result)
        db.execute('UPDATE local_table_games SET moves_json=?,version=?,status=?,result=? WHERE id=?',
                   (g['moves_json'],g['version'],g['status'],result,gid))
        if result!='*':
            game=chess.pgn.Game.from_board(board)
            game.headers.update(Event='Chess Studio local table',White=g['white_name'],Black=g['black_name'],Result=result,Date=g['created_at'][:10].replace('-','.'))
            db.execute('''INSERT OR IGNORE INTO games(user_id,external_id,url,pgn,finished_at,white,black,result,time_class,stage,created_at,origin)
                          VALUES(?,?,?,?,?,?,?,?,?,'pending',?,'table')''',
                       (uid,'table:'+gid,'',str(game),int(datetime.now(timezone.utc).timestamp()),g['white_name'],g['black_name'],result,'casual',core.now()))
        return pack(g,db)


def install(app,auth,ratelimit):
    class New(BaseModel):
        model_config=ConfigDict(extra='forbid')
        white_name:str=Field(default='White',min_length=1,max_length=30)
        black_name:str=Field(default='Black',min_length=1,max_length=30)
    class Move(BaseModel):
        model_config=ConfigDict(extra='forbid')
        version:int=Field(ge=0,le=1000)
        nonce:str=Field(pattern='^[a-zA-Z0-9_-]{16,64}$')
        uci:str=Field(default='',pattern='^$|^[a-h][1-8][a-h][1-8][qrbn]?$')
        resign:bool=False
    @app.get('/api/table/current')
    def current(user=Depends(auth)):
        with core.connection() as db:
            row=db.execute('SELECT * FROM local_table_games WHERE user_id=? ORDER BY created_at DESC LIMIT 1',(user['id'],)).fetchone()
        return {'game':pack(dict(row)) if row else None}
    @app.post('/api/table/games')
    def create(body:New,user=Depends(auth)):
        ratelimit('table-new:'+str(user['id']),10,60)
        from .arena import active
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if active(db,user['id']):raise HTTPException(409,'Finish the online game first / أكمل المباراة الحية أولاً')
            row=db.execute("SELECT * FROM local_table_games WHERE user_id=? AND status='active'",(user['id'],)).fetchone()
            if row:return pack(dict(row))
            gid=secrets.token_hex(16)
            db.execute('INSERT INTO local_table_games(id,user_id,white_name,black_name,created_at) VALUES(?,?,?,?,?)',
                       (gid,user['id'],' '.join(body.white_name.split()) or 'White',' '.join(body.black_name.split()) or 'Black',core.now()))
            return pack(owned(db,gid,user['id']))
    @app.post('/api/table/games/{gid}/move')
    def submit(gid:str,body:Move,user=Depends(auth)):
        ratelimit('table-move:'+str(user['id']),120,60)
        return move(user['id'],gid,body.version,body.nonce,body.uci,body.resign)

    @app.post('/api/play/games/{gid}/archive')
    def archive_training(gid:str,user=Depends(auth)):
        from . import play_groq
        from .arena import profile
        with core.connection() as db:
            db.execute('BEGIN IMMEDIATE');row=play_groq.owned(db,gid,user['id'])
            state=play_groq.pack(row)
            if state['state']!='finished' or state['result'] not in ('1-0','0-1','1/2-1/2'):
                raise HTTPException(409,'Finish the training game first / أكمل المباراة التدريبية أولاً')
            board,_=play_groq.replay(row);p=profile(db,user['id']);colour=row['player_color']
            white=p['display_name'] if colour=='white' else 'Stockfish'
            black=p['display_name'] if colour=='black' else 'Stockfish'
            game=chess.pgn.Game.from_board(board)
            game.headers.update(Event='Chess Studio training',White=white,Black=black,Result=state['result'],Date=row['created_at'][:10].replace('-','.'))
            db.execute('''INSERT OR IGNORE INTO games(user_id,external_id,url,pgn,finished_at,white,black,result,time_class,
                          stage,created_at,origin,owner_color) VALUES(?,?,?,?,?,?,?,?,?,'pending',?,'training',?)''',
                       (user['id'],'training:'+gid,'',str(game),int(datetime.now(timezone.utc).timestamp()),white,black,state['result'],'training',core.now(),colour))
            saved=db.execute('SELECT id FROM games WHERE user_id=? AND external_id=?',(user['id'],'training:'+gid)).fetchone()
        return {'game_id':saved[0]}
