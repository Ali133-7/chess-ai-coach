'use strict';
(()=>{
 const $=id=>document.getElementById(id);if(!$('assessment-board'))return;
 const t=(ar,en)=>window.I18n?.lang==='en'?en:ar,pick=x=>typeof x==='string'?x:x?.[window.I18n?.lang==='en'?'en':'ar']||'';
 let state=null,busy=false,selected=null,timer=null,owner=null;
 const api=(path,body)=>request('/assessment'+path,body===undefined?{signal:new AbortController().signal}:{method:'POST',body});
 function status(message){$('assessment-status').textContent=message;}
 function labels(){
  $('assessment-heading').textContent=t('اختبار مستواي','Assess my skills');$('assessment-intro').textContent=t('32 مهمة: 8 أسئلة و24 تطبيقاً على الرقعة. تحفظ إجاباتك ويمكنك العودة لاحقاً.','32 tasks: 8 knowledge questions and 24 board exercises. Answers are saved so you can return later.');
  $('assessment-start').textContent=t('ابدأ أو أكمل الاختبار','Start or resume assessment');$('assessment-skip').textContent=t('لا أعرف، تابع','I am not sure, continue');
  if(S.view==='assessment')$('page-title').textContent=t('اختبار مستواي','Assess my skills');render();
 }
 function render(){
  $('assessment-progress').value=state?.answered||0;$('assessment-counter').textContent=(state?.answered||0)+' / 32';
  $('assessment-layout').hidden=!state||state.completed;$('assessment-result').hidden=!state?.completed;
  if(!state)return;
  if(state.completed){const r=state.result,box=$('assessment-result');box.replaceChildren();const h=document.createElement('h2');h.textContent=t('جاهزيتك في العينة: ','Sample readiness: ')+r.readiness_percent+'%';
   const note=document.createElement('p');note.textContent=t('هذه نتيجة تدريبية، وليست Elo من Chess.com أو FIDE. البداية المقترحة: المرحلة ','This is a training result, not Chess.com or FIDE Elo. Suggested starting stage: ')+r.start_stage;
   const basis=document.createElement('p');basis.className='arena-small-note';basis.textContent=t('وزن كل سؤال 1 وكل تمرين كامل 2. النسبة = النقاط المحققة ÷ 56 × 100. تصنيف اللعب يتغير من نتائج المباريات فقط.','Each quiz weighs 1 and each full puzzle weighs 2. Percentage = earned points / 56 × 100. Play rating changes through game results only.');
   const domains=document.createElement('div');domains.className='assessment-domains';for(const [domain,v] of Object.entries(r.domains)){const p=document.createElement('p');p.textContent=domain+': '+v.correct+'/'+v.total;domains.append(p);}
   const learn=document.createElement('button');learn.dataset.view='learning';learn.textContent=t('ابدأ مساري التعليمي','Start my learning path');const play=document.createElement('button');play.dataset.view='arena';play.textContent=t('العب مع شخص مناسب','Play a suitable opponent');box.append(h,note,basis,domains,learn,play);return;
  }
  const item=state.task,isBoard=item.kind==='board';$('assessment-board').hidden=!isBoard;$('assessment-options').hidden=isBoard;
  $('assessment-task-title').textContent=isBoard?t('طبّق على الرقعة','Try it on the board'):pick(item.title);
  $('assessment-instruction').textContent=isBoard?pick(item.instruction):pick(item.question);
  $('assessment-source').textContent=t('الأسئلة من المسار المحلي، والوضعيات من نسخة Lichess الموثقة. لا يلزم حساب خارجي.','Questions use the local curriculum; positions use the attributed Lichess dataset. No external account is needed.');
  if(isBoard){const legal=busy?[]:item.legal_moves;window.ChessBoardPro.render($('assessment-board'),item.fen,item.side,{selected,targets:selected?legal.filter(x=>x.startsWith(selected)).map(x=>x.slice(2,4)):[],legalMoves:legal,onClick:click,onMove:drop});}
  else{$('assessment-options').replaceChildren(...item.options.map((label,i)=>{const button=document.createElement('button');button.textContent=pick(label);button.disabled=busy;button.onclick=()=>answer({choice:i});return button;}));}
  $('assessment-skip').disabled=busy;
  const feedback=$('assessment-feedback');feedback.replaceChildren();if(state.feedback){const p=document.createElement('p');p.textContent=pick(state.feedback.note);feedback.append(p);if(state.feedback.explanation){const explanation=document.createElement('p');explanation.textContent=pick(state.feedback.explanation);feedback.append(explanation);}if(state.feedback.solution&&!state.feedback.correct){const line=document.createElement('p');line.dir='ltr';line.textContent=state.feedback.solution.slice(1).map(x=>x.san).join(' · ');feedback.append(line);}}
 }
 async function begin(){busy=true;clearTimeout(timer);try{owner=S.me.id;state=await api('/start',{});selected=null;status(t('خذ وقتك. لا تُحسب سرعة الإجابة ضمن النتيجة.','Take your time. Answer speed does not affect the result.'));}catch(e){status(e.message);}finally{busy=false;render();}}
 async function answer(body){if(busy||!state||state.completed)return;busy=true;selected=null;render();const currentOwner=S.me.id;
  try{const next=await api('/'+state.id+'/answer',{version:state.version,...body});if(currentOwner!==S.me?.id)return;
   if(next.feedback?.task_complete){status(next.feedback.correct?t('أحسنت. ننتقل خلال ثانية…','Well done. Moving on in one second…'):t('تابع بهدوء؛ سنستخدم النتيجة لتوجيه تدريبك.','Keep going; the result helps choose your training.'));timer=setTimeout(()=>{if(currentOwner!==S.me?.id)return;state=next;busy=false;status('');render();},1000);}
   else{state=next;busy=false;render();}
  }catch(e){busy=false;status(e.message);render();}
 }
 function click(square){if(busy)return;const legal=state?.task?.legal_moves||[];if(selected){const moves=legal.filter(x=>x.startsWith(selected+square));if(moves.length){window.ChessBoardPro.promotion(moves,uci=>answer({uci}));return;}}selected=legal.some(x=>x.startsWith(square))?square:null;render();}
 function drop(from,to){if(busy)return;window.ChessBoardPro.promotion((state?.task?.legal_moves||[]).filter(x=>x.startsWith(from+to)),uci=>answer({uci}));}
 $('assessment-start').onclick=begin;$('assessment-skip').onclick=()=>answer({skip:true});
 document.addEventListener('studio:view',async e=>{if(e.detail.view!=='assessment')return;try{owner=S.me.id;const data=await api('');state=data.latest;busy=false;selected=null;labels();}catch(error){status(error.message);}});
 document.addEventListener('studio:session',e=>{if(owner!==e.detail.id){clearTimeout(timer);state=null;selected=null;busy=false;owner=e.detail.id;render();}});
 document.addEventListener('languagechange',labels);labels();
})();
