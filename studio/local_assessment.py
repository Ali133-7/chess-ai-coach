"""32 saved tasks: eight curricular quizzes and 24 distinct licensed puzzles.

Readiness is observed reference-task success, never a converted Chess.com Elo.
Puzzle ratings select difficulty only; they do not become the player's rating.
"""
import json
import random
import secrets

import chess
from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import core
from .knowledge import curriculum, placement, store

TOTAL = 32


def setup(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS local_assessments(
      id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      state_json TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 0,completed INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS local_assessment_owner ON local_assessments(user_id,created_at DESC);
      CREATE UNIQUE INDEX IF NOT EXISTS local_assessment_active ON local_assessments(user_id) WHERE completed=0;
      CREATE TABLE IF NOT EXISTS local_assessment_seen(user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        puzzle_id TEXT NOT NULL,PRIMARY KEY(user_id,puzzle_id));''')


def quiz_ids():
    rng=random.SystemRandom()
    return [rng.choice([x['id'] for x in curriculum.data()['lessons'] if x['stage']==stage]) for stage in range(1,9)]


def next_puzzle(state):
    used=state['seen']
    sql=' AND p.id NOT IN ('+','.join('?' for _ in used)+')' if used else ''
    with store.connection() as db:
        db.execute('ATTACH DATABASE ? AS learner',(str(core.DB),))
        rows=db.execute('''SELECT p.id,p.fen,p.moves_json,p.themes,p.rating FROM kc_puzzles p
           WHERE NOT EXISTS(SELECT 1 FROM kc_generated_exercises g WHERE g.puzzle_id=p.id)
           AND NOT EXISTS(SELECT 1 FROM learner.local_assessment_seen h WHERE h.user_id=? AND h.puzzle_id=p.id)
           AND NOT EXISTS(SELECT 1 FROM learner.knowledge_puzzle_history h WHERE h.user_id=? AND h.puzzle_id=p.id)
           AND json_array_length(p.moves_json) BETWEEN 2 AND 9'''+sql+' ORDER BY abs(p.rating-?),p.id LIMIT 48',
                        [state['uid'],state['uid'],*used,state['difficulty']]).fetchall()
    if not rows:
        raise HTTPException(503,'Not enough new assessment positions; try learning or play and return later / لا توجد وضعيات اختبار جديدة كافية؛ جرّب التعلم أو اللعب وعد لاحقاً')
    counts=state['themes']
    def theme(row):
        return next((x for x in row['themes'].split() if x not in ('short','long','veryLong','middlegame','endgame','opening','oneMove')), 'calculation')
    row=min(rows,key=lambda x:(counts.get(theme(x),0),abs(x['rating']-state['difficulty']),x['id']))
    item=dict(row);item.update(kind='board',cursor=1,theme=theme(row))
    state['seen'].append(item['id'])
    return item


def task(state):
    index=len(state['answers'])
    if index>=TOTAL:
        return None
    if index%4==0:
        stage=index//4+1
        return {'kind':'quiz','id':state['quizzes'][stage-1],'stage':stage,'order':random.SystemRandom().sample([0,1,2],3)}
    return next_puzzle(state)


def public(row):
    state=json.loads(row['state_json'])
    value={'id':row['id'],'version':row['version'],'completed':bool(row['completed']),
           'answered':len(state['answers']),'total':TOTAL,'result':state.get('result'),'feedback':state.get('feedback')}
    item=state.get('task')
    if item and item['kind']=='quiz':
        lesson=curriculum.lesson(item['id']);q=lesson['quiz']
        value['task']={'kind':'quiz','question':q['question'],'options':[q['options'][i] for i in item['order']],
                       'title':lesson['title'],'domain':'principles'}
    elif item:
        board=chess.Board(item['fen']);line=json.loads(item['moves_json'])
        for uci in line[:item['cursor']]:board.push_uci(uci)
        value['task']={'kind':'board','fen':board.fen(),'side':'white' if board.turn else 'black',
                       'legal_moves':[m.uci() for m in board.legal_moves], 'domain':item['theme'],
                       'source':'Lichess puzzle database (local licensed copy)',
                       'instruction':{'ar':'ابحث عن الاستمرار التكتيكي. الرد التالي يُلعب تلقائياً.','en':'Find the tactical continuation. The next reply is played automatically.'}}
    return value


def start(uid):
    with core.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        old=db.execute('SELECT * FROM local_assessments WHERE user_id=? AND completed=0',(uid,)).fetchone()
        if old:return public(dict(old))
        with store.connection() as kb:
            kb.execute('ATTACH DATABASE ? AS learner',(str(core.DB),))
            count=kb.execute('''SELECT count(*) FROM kc_puzzles p WHERE json_array_length(p.moves_json) BETWEEN 2 AND 9
                AND NOT EXISTS(SELECT 1 FROM kc_generated_exercises g WHERE g.puzzle_id=p.id)
                AND NOT EXISTS(SELECT 1 FROM learner.local_assessment_seen h WHERE h.user_id=? AND h.puzzle_id=p.id)
                AND NOT EXISTS(SELECT 1 FROM learner.knowledge_puzzle_history h WHERE h.user_id=? AND h.puzzle_id=p.id)''',(uid,uid)).fetchone()[0]
        if count<24:raise HTTPException(503,'The assessment needs 24 unseen positions; try learning or play and return later / نحتاج إلى 24 وضعية جديدة للاختبار؛ يمكنك التعلم أو اللعب والعودة لاحقاً')
        state={'uid':uid,'answers':[],'quizzes':quiz_ids(),'difficulty':900,'seen':[],'themes':{}}
        state['task']=task(state);sid=secrets.token_hex(16)
        db.execute('INSERT INTO local_assessments VALUES(?,?,?,0,0,?,?)',(sid,uid,json.dumps(state),core.now(),core.now()))
        return public(dict(db.execute('SELECT * FROM local_assessments WHERE id=?',(sid,)).fetchone()))


def answer(uid,sid,version,choice=None,uci='',skip=False):
    with core.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM local_assessments WHERE id=? AND user_id=?',(sid,uid)).fetchone()
        if not row:raise HTTPException(404,'Assessment not found / الاختبار غير موجود')
        row=dict(row)
        if row['version']!=version or row['completed']:raise HTTPException(409,'Assessment changed / تغير الاختبار')
        state=json.loads(row['state_json']);item=state['task'];correct=False;done=True
        if item['kind']=='quiz':
            lesson=curriculum.lesson(item['id'])
            if not skip and choice is None:raise HTTPException(422,'Select an answer / اختر إجابة')
            correct=not skip and item['order'][choice]==lesson['quiz']['answer']
        elif not skip:
            board=chess.Board(item['fen']);line=json.loads(item['moves_json'])
            for move in line[:item['cursor']]:board.push_uci(move)
            try:move=board.parse_uci(uci)
            except ValueError:raise HTTPException(422,'Illegal move / نقلة غير قانونية') from None
            board.push(move)
            correct=uci==line[item['cursor']] or board.is_checkmate()
            if correct and not board.is_checkmate():
                item['cursor']+=1
                if item['cursor']<len(line):
                    board.push_uci(line[item['cursor']]);item['cursor']+=1
                done=item['cursor']>=len(line)
        feedback={'correct':bool(correct),'task_complete':done,'reference_match':bool(correct),
                  'note':{'ar':'تطابق الحل المرجعي' if correct else 'لم تطابق المرجع. النقلة القانونية البديلة لا تُعد بالضرورة سيئة؛ راجع الفكرة.',
                          'en':'Matched the reference' if correct else 'Reference not matched. A different legal move is not necessarily bad; review the idea.'}}
        if item['kind']=='quiz':feedback['explanation']=lesson['quiz']['explanation']
        elif done:
            replay=chess.Board(item['fen']);solution=[]
            for move in json.loads(item['moves_json']):
                san=replay.san(chess.Move.from_uci(move));replay.push_uci(move)
                solution.append({'uci':move,'san':san,'fen':replay.fen()})
            feedback['solution']=solution
        if done:
            state['answers'].append({'kind':item['kind'],'domain':item.get('theme','principles'),'stage':item.get('stage'),
                                     'correct':bool(correct),'skipped':skip})
            if item['kind']=='board':
                state['difficulty']=max(400,min(2400,state['difficulty']+(75 if correct else -75)))
                state['themes'][item['theme']]=state['themes'].get(item['theme'],0)+1
            if len(state['answers'])==TOTAL:
                items=state['answers'];weight=sum((1 if x['kind']=='quiz' else 2)*x['correct'] for x in items)
                score=round(100*weight/56,1)
                weak=next((x['stage'] for x in items if x['kind']=='quiz' and not x['correct']),8)
                stage=min(weak,max(1,min(8,int(score//12.5)+1)))
                result={'status':'assessed','source':'local-32-v1','start_stage':stage,'correct':sum(x['correct'] for x in items),
                        'total':TOTAL,'readiness_percent':score,'scores':[], 'rating':{'source':'local-assessment','ratings':{}},
                        'basis':'8 theory tasks weight 1; 24 full reference puzzle solutions weight 2; percentage = earned/56*100. Not calibrated Elo.',
                        'domains':{d:{'correct':sum(x['correct'] for x in items if x['domain']==d),'total':sum(x['domain']==d for x in items)} for d in {x['domain'] for x in items}},
                        'created_at':core.now()}
                state['result']=result;state['task']=None;row['completed']=1
                from .arena import profile
                profile(db,uid)
                db.execute('UPDATE arena_profiles SET readiness=? WHERE user_id=?',(score,uid))
                db.execute('INSERT INTO learning_placement_results VALUES(?,?,?,?,?)',
                           ('local-'+sid,uid,placement.VERSION,json.dumps(result),core.now()))
            else:
                state['task']=task(state)
                if state['task']['kind']=='board':db.execute('INSERT OR IGNORE INTO local_assessment_seen VALUES(?,?)',(uid,state['task']['id']))
        state['feedback']=feedback;row['version']+=1;row['state_json']=json.dumps(state)
        db.execute('UPDATE local_assessments SET state_json=?,version=?,completed=?,updated_at=? WHERE id=?',
                   (row['state_json'],row['version'],row['completed'],core.now(),sid))
        return public(row)


def install(app,auth,ratelimit):
    class Answer(BaseModel):
        model_config=ConfigDict(extra='forbid')
        version:int=Field(ge=0,le=1000)
        choice:int|None=Field(default=None,ge=0,le=2)
        uci:str=Field(default='',pattern='^$|^[a-h][1-8][a-h][1-8][qrbn]?$')
        skip:bool=False
    @app.get('/api/assessment')
    def status(user=Depends(auth)):
        with core.connection() as db:
            row=db.execute('SELECT * FROM local_assessments WHERE user_id=? ORDER BY created_at DESC LIMIT 1',(user['id'],)).fetchone()
        return {'latest':public(dict(row)) if row else None,'requires_chess_com':False,'total':TOTAL}
    @app.post('/api/assessment/start')
    def begin(user=Depends(auth)):
        ratelimit('local-assessment-start:'+str(user['id']),8,3600)
        return start(user['id'])
    @app.post('/api/assessment/{sid}/answer')
    def submit(sid:str,body:Answer,user=Depends(auth)):
        ratelimit('local-assessment-answer:'+str(user['id']),120,60)
        return answer(user['id'],sid,body.version,body.choice,body.uci,body.skip)
