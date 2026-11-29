'use strict';
(()=>{
 const $=id=>document.getElementById(id);if(!$('arena-board'))return;
 const t=(ar,en)=>window.I18n?.lang==='en'?en:ar;
 const A={owner:null,profile:null,game:null,queue:null,selected:null,flipped:false,busy:false,stream:null,searchTimer:null,refreshing:false,received:0,dismissed:null};
 const api=(path,options={})=>request('/arena'+path,{...options,...(!options.method?{signal:new AbortController().signal}:{})});
 const uid=()=>S.me?.id;
 const nonce=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
 function status(value,error=false){$('arena-status').textContent=value;$('arena-status').classList.toggle('arena-error',error);}
 const texts={
  'arena-heading':['العب على نفس الطاولة','Play at the same table'],'arena-intro':['خصم حقيقي، رقعة واضحة، وساعة متزامنة.','A real opponent, a clear board, and synchronized clocks.'],
  'arena-name-label':['اسمك على المنصة','Your platform name'],'arena-name-save':['حفظ الاسم','Save name'],'arena-control-label':['وقت المباراة','Time control'],
  'arena-rated-label':['احتساب التصنيف المحلي','Count local rating'],'arena-search':['ابحث عن خصم مناسب','Find a suitable opponent'],'arena-cancel':['إلغاء البحث','Cancel search'],
  'arena-invite':['ادع صديقاً','Invite a friend'],'arena-table':['لاعبان على هذا الجهاز','Two players on this device'],
  'arena-code-label':['لديك دعوة؟ الصق الرمز أو الرابط','Have an invite? Paste the code or link'],'arena-join':['قبول الدعوة','Accept invite'],
  'arena-flip':['تدوير الرقعة','Flip board'],'arena-auto-flip-text':['تدوير تلقائي بعد الدور','Rotate after each turn'],
  'arena-resign':['استسلام','Resign'],'arena-draw':['عرض تعادل','Offer draw'],'arena-accept-draw':['قبول التعادل','Accept draw'],
  'arena-claim':['طلب تعادل قانوني','Claim a legal draw'],'arena-abort':['إلغاء البداية','Abort at start'],'arena-again':['مباراة أخرى','Another game'],
  'arena-review':['شاهد النقلات والتحليل','Watch moves and review'],'arena-moves-label':['تسلسل النقلات','Move sequence'],
  'arena-chat-label':['محادثة الطاولة','Table chat'],'arena-mute-label':['إخفاء المحادثة','Hide chat'],'arena-chat-send':['إرسال','Send'],
  'native-heading':['حسابك على المنصة','Your platform account'],'native-note':['تعلّم والعب دون حساب Chess.com. ربط الأرشيف الخارجي اختياري.','Learn and play without Chess.com. Linking an external archive is optional.'],
  'native-live-link':['العب مباشرة','Play live'],'native-assessment-link':['قيّم مستواي','Assess my skills']
  ,'native-auth-note':['حساب Chess.com اختياري؛ يمكنك التعلّم واللعب بحساب المنصة.','Chess.com is optional; learn and play with your platform account.'],'native-footer':['Chess Studio · تعلّم وتدرّب والعب بحساب المنصة · تصنيف محلي مستقل عن Chess.com','Chess Studio · Learn, train and play with your platform account · Independent local rating'],'arena-nav-label':['اللعب المباشر','Live play'],'training-live-link':['العب مع شخص آخر','Play another person'],'training-archive':['شاهد نقلات هذه المباراة','Watch this game']
 };
 function labels(){for(const [id,values] of Object.entries(texts))if($(id))$(id).textContent=t(...values);
  $('arena-match-note').textContent=t('المستوى أولاً، ثم الاختبار والأسلوب المرصود. يتسع فرق المستوى تدريجياً مع الانتظار، وقد لا يتوفر خصم. دعوات الأصدقاء بلا تصنيف.','Rating first, then assessment and observed style. The rating band widens gradually while waiting; an opponent may be unavailable. Friend invites are unrated.');
  for(const span of document.querySelectorAll('[data-target-label]'))span.textContent=t('إظهار النقلات المسموحة','Show legal destinations');
  for(const box of document.querySelectorAll('[data-legal-targets]'))box.checked=window.ChessBoardPro.legalTargetsVisible;
  for(const option of $('arena-control').options){const [minutes,seconds]=option.value.split('+');option.textContent=t(minutes+' دقائق + '+seconds+' ثوانٍ لكل نقلة',minutes+' min + '+seconds+' sec per move');}
  $('arena-board').setAttribute('aria-label',t('رقعة اللعب المباشر','Live chess board'));$('arena-chat-input').setAttribute('aria-label',t('رسالة إلى الخصم','Message to opponent'));$('arena-invite-link').setAttribute('aria-label',t('رابط الدعوة','Invitation link'));
  if(S.view==='arena')$('page-title').textContent=t('اللعب المباشر','Live play');
  renderProfile();renderGame();
 }
 function renderProfile(){if(!A.profile)return;const p=A.profile;
  const rating=t('تصنيف محلي: ','Local rating: ')+p.rating+(p.provisional?t(' · مبدئي، ',' · provisional, ')+p.rated_games+'/20':'');
  $('native-rating').textContent=rating+(p.readiness===null?t(' · ابدأ الاختبار لتحديد تدريبك.',' · Take the assessment to find your starting point.'):t(' · جاهزية التدريب: ',' · Training readiness: ')+p.readiness+'%');
  $('arena-profile-rating').textContent=rating;
  if(document.activeElement!==$('arena-name'))$('arena-name').value=p.display_name;
  if(S.me){S.me.display_name=p.display_name;$('current-player').textContent=p.display_name;}
 }
 function clockText(ms){const seconds=Math.max(0,Math.ceil(ms/1000));return Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0');}
 function orientation(){const g=A.game;if(!g)return 'white';let side=g.side==='both'?($('arena-auto-flip').checked?(g.fen.split(' ')[1]==='w'?'white':'black'):'white'):g.side;return A.flipped?(side==='white'?'black':'white'):side;}
 function players(){const g=A.game;if(!g)return;const bottom=orientation(),top=bottom==='white'?'black':'white';
  for(const [id,side] of [['arena-north',top],['arena-south',bottom]]){const el=$(id);el.dataset.color=side;el.querySelector('strong').textContent=g[side+'_name'];el.querySelector('small').textContent=t(side==='white'?'الأبيض':'الأسود',side==='white'?'White':'Black')+(g.side===side?t(' · أنت',' · You'):'')+(g.match?.[side+'_rating']?' · '+g.match[side+'_rating']+(g.match[side+'_provisional']?' ?':''):'');}
  clocks();
 }
 function clocks(){const g=A.game;if(!g||S.view!=='arena'||document.hidden)return;const turn=g.fen.split(' ')[1]==='w'?'white':'black',bottom=orientation();
  for(const [id,side] of [['arena-north',bottom==='white'?'black':'white'],['arena-south',bottom]]){const clock=$(id).querySelector('.arena-clock');clock.hidden=g.mode==='table';const elapsed=g.status==='active'&&turn===side?Math.max(0,Date.now()-A.received):0;clock.textContent=clockText(g[side+'_ms']-elapsed);clock.dataset.turn=String(g.status==='active'&&turn===side);}
 }
 function renderGame(){const g=A.game,waiting=!!A.queue,show=!!g&&g.id!==A.dismissed&&!(waiting&&g.status!=='active');
  $('arena-game').hidden=!show;$('arena-lobby').hidden=show;$('arena-cancel').hidden=!waiting;$('arena-search').disabled=waiting||A.busy;
  $('arena-control').disabled=waiting;$('arena-rated').disabled=waiting;
  if(!show)return;
  const live=g.status==='active',table=g.mode==='table',turn=g.fen.split(' ')[1]==='w'?'white':'black',mine=table||turn===g.side;
  const allowed=live&&!A.busy?(g.legal_moves||[]):[],targets=A.selected?allowed.filter(x=>x.startsWith(A.selected)).map(x=>x.slice(2,4)):[];
  const last=g.moves.at(-1)?.uci;
  window.ChessBoardPro.render($('arena-board'),g.fen,orientation(),{selected:A.selected,targets,legalMoves:allowed,last:last?[last.slice(0,2),last.slice(2,4)]:[],lastUci:last,onClick:click,onMove:drop});
  players();$('arena-turn').textContent=live?(mine?t(table?'دور '+(turn==='white'?'الأبيض':'الأسود'):'دورك',table?turn+' to move':'Your turn'):t('دور الخصم','Opponent to move')):t('انتهت المباراة: ','Game over: ')+g.result;
  $('arena-result').textContent=live?(table?t('طاولة محلية · بلا تصنيف','Local table · unrated'):g.rated?t('مباراة بتصنيف محلي','Locally rated game'):t('مباراة ودية','Friendly game')):g.result;
  $('arena-connection').textContent=table?t('لاعبان يتناوبان على هذا الجهاز.','Two people take turns on this device.'):g.opponent_online?t('الخصم متصل','Opponent online'):t('الخصم يعيد الاتصال؛ الساعة مستمرة.','Opponent reconnecting; the clock continues.');
  const m=g.match||{};$('arena-match-reason').textContent=m.mode==='skill'?t('فرق التصنيف: ','Rating gap: ')+m.rating_gap+(m.style_used?t(' · أُخذ الأسلوب المرصود بالحسبان.',' · Observed style was considered.'):t(' · الأسلوب غير محسوم بعد.',' · Not enough style evidence yet.')):t('لعب ودي دون تغيير التصنيف.','Friendly play without rating changes.');
  for(const id of ['arena-resign','arena-draw','arena-claim','arena-abort'])$(id).hidden=!live||table&&id!=='arena-resign'||id==='arena-abort'&&g.moves.length>=2;
  $('arena-accept-draw').hidden=!live||table||!g.draw_by||g.draw_by===uid();$('arena-again').hidden=live;$('arena-review').hidden=live||g.result==='*';$('arena-chat').hidden=table;
  $('arena-auto-flip-label').hidden=!table;
  $('arena-moves').replaceChildren(...g.moves.map((m,i)=>{const el=document.createElement('span');el.textContent=Math.floor(i/2+1)+(i%2?'...':'.')+' '+m.san;return el;}));
  const log=$('arena-chat-log');log.hidden=$('arena-mute').checked;
  log.replaceChildren(...(g.messages||[]).map(m=>{const el=document.createElement('p');el.textContent=(m.user_id===uid()?t('أنت: ','You: '):t('الخصم: ','Opponent: '))+m.body;return el;}));
  $('arena-chat-input').disabled=!live;$('arena-chat-send').disabled=!live;
 }
 function setGame(g){if(!g)return;if(A.game?.id===g.id&&A.game.version>g.version)return;if(A.game?.status==='active'&&A.game.mode==='online'&&g.mode==='online'&&g.id!==A.game.id&&g.status!=='active')return;const finished=A.game?.id===g.id&&A.game.status==='active'&&g.status!=='active';if(A.game?.fen!==g.fen||A.game?.id!==g.id)A.selected=null;A.game=g;A.received=Date.now();A.queue=null;clearTimeout(A.searchTimer);if(g.status==='active')status('');if(finished)closeStream();
  if(g.status!=='active')window.StudioRequests?.invalidate();renderGame();
 }
 function receive(value){if(A.owner!==uid())return;if(value.maintenance){closeStream();status(t('صيانة قصيرة. سيعود الاتصال تلقائياً.','Brief maintenance. Reconnecting automatically.'));const owner=uid();setTimeout(()=>{if(owner===uid()&&S.view==='arena')refresh().then(stream);},5000);return;}if(value.profile){A.profile=value.profile;renderProfile();}
  if('queue'in value)A.queue=value.queue;
  if(value.game&&!(A.game?.mode==='table'&&A.game.status==='active'&&value.game.status!=='active'))setGame(value.game);
  if(value.queue){A.queue=value.queue;renderGame();}
  if('opponent_online'in value&&A.game){A.game.opponent_online=value.opponent_online;$('arena-connection').textContent=value.opponent_online?t('الخصم متصل','Opponent online'):t('الخصم يعيد الاتصال؛ الساعة مستمرة.','Opponent reconnecting; the clock continues.');}
  const active=!!A.game&&A.game.mode==='online'&&A.game.status==='active';let banner=$('arena-active-banner');
  if(!banner){banner=document.createElement('button');banner.id='arena-active-banner';banner.className='arena-banner';banner.dataset.view='arena';$('workspace').querySelector('main').prepend(banner);}
  banner.textContent=t('لديك مباراة حية — ارجع للطاولة','Live game in progress — return to the table');banner.hidden=!active||S.view==='arena';
 }
 async function refresh(){if(!uid()||A.refreshing)return;A.refreshing=true;const owner=uid();try{const value=await api('/state');if(owner===uid()){A.owner=owner;receive(value);}}catch(e){if(e.name!=='AbortError'&&S.view==='arena')status(e.message,true);}finally{A.refreshing=false;}}
 function stream(){if(!uid()||A.owner!==uid()||A.stream||!window.EventSource)return;const owner=uid();const source=new EventSource('/api/arena/events');A.stream=source;
  source.onmessage=e=>{if(owner!==uid())return;try{receive(JSON.parse(e.data));}catch{status(t('تعذر مزامنة الطاولة.','Could not synchronize the table.'),true);}};
  source.onerror=()=>{if(owner===uid()){if(S.view==='arena')status(t('جارٍ إعادة الاتصال… الساعة يحسبها الخادم.','Reconnecting… the server keeps the clock.'),true);refresh();}};
  source.onopen=()=>{if(S.view==='arena'&&!A.queue)status(A.game?.status==='active'?'':t('متصل بالخادم','Connected to server'));};
 }
 function closeStream(){A.stream?.close();A.stream=null;}
 function inviteFromUrl(){const code=new URL(location.href).searchParams.get('arena');if(code&&uid()){$('arena-code').value=code;setTimeout(()=>switchView('arena'),0);}}
 async function search(){if(!uid()||S.view!=='arena')return;try{const value=await api('/queue',{method:'POST',body:{control:$('arena-control').value,rated:$('arena-rated').checked}});
  if(value.game){setGame(value.game);stream();status(t('وُجد خصم مناسب. بالتوفيق!','A suitable opponent was found. Good luck!'));return;}
  A.queue=value;renderGame();status(t('نبحث عن لاعب متصل يناسب مستواك. يمكنك دعوة صديق دون انتظار.','Looking for a compatible online player. You can invite a friend instead.'));clearTimeout(A.searchTimer);A.searchTimer=setTimeout(search,3000);stream();
 }catch(e){A.queue=null;renderGame();status(e.message,true);}}
 async function cancel(){clearTimeout(A.searchTimer);A.searchTimer=null;try{const result=await api('/queue',{method:'DELETE'});if(result.game){setGame(result.game);stream();status(t('بدأت المباراة بالفعل؛ ارجع للطاولة.','The game has already started; return to the table.'));return;}A.queue=null;renderGame();status(t('أُلغي البحث','Search cancelled'));}catch(e){status(e.message,true);}}
 async function send(kind,uci=''){const g=A.game;if(!g||A.busy||g.status!=='active')return;A.busy=true;A.selected=null;renderGame();
  try{let result;if(g.mode==='table')result=await request('/table/games/'+g.id+'/move',{method:'POST',body:{version:g.version,nonce:nonce(),uci,resign:kind==='resign'}});
   else result=await api('/games/'+g.id+'/command',{method:'POST',body:{version:g.version,nonce:nonce(),kind,uci}});
   if(A.owner===uid())setGame(result);
  }catch(e){status(e.message,true);if(g.mode==='table'){const value=await request('/table/current',{signal:new AbortController().signal}).catch(()=>null);if(value?.game)setGame(value.game);}else await refresh();}
  finally{A.busy=false;renderGame();}
 }
 function click(square){const legal=A.game?.legal_moves||[];if(A.busy)return;
  if(A.selected){const choices=legal.filter(x=>x.startsWith(A.selected+square));if(choices.length){window.ChessBoardPro.promotion(choices,uci=>send('move',uci));return;}}
  A.selected=legal.some(x=>x.startsWith(square))?square:null;renderGame();
 }
 function drop(from,to){if(A.busy)return;window.ChessBoardPro.promotion((A.game?.legal_moves||[]).filter(x=>x.startsWith(from+to)),uci=>send('move',uci));}
 $('arena-search').onclick=search;$('arena-cancel').onclick=cancel;
 $('arena-name-save').onclick=async()=>{try{A.profile=await api('/profile',{method:'PUT',body:{display_name:$('arena-name').value}});renderProfile();status(t('حُفظ الاسم','Name saved'));}catch(e){status(e.message,true);}};
 $('arena-invite').onclick=async()=>{try{if(A.queue)await cancel();const data=await api('/invites',{method:'POST',body:{control:$('arena-control').value,rated:false}});$('arena-invite-link').value=new URL(data.url,location.origin).href;$('arena-invite-link').hidden=false;$('arena-invite-link').focus();$('arena-invite-link').select();stream();status(t('انسخ الرابط وأرسله لصديقك. الدعوة لمدة 15 دقيقة.','Copy the link and share it with your friend. It expires in 15 minutes.'));}catch(e){status(e.message,true);}};
 $('arena-join-form').onsubmit=async event=>{event.preventDefault();let code=$('arena-code').value.trim();try{if(code.includes('://'))code=new URL(code).searchParams.get('arena')||'';if(!/^[A-Za-z0-9_-]{20,40}$/.test(code))throw new Error(t('رمز الدعوة غير صالح','Invalid invite code'));const g=await api('/invites/'+encodeURIComponent(code)+'/join',{method:'POST',body:{}});setGame(g);stream();history.replaceState(null,'',location.pathname);status(t('بدأت المباراة الودية','Friendly game started'));}catch(e){status(e.message,true);}};
 $('arena-table').onclick=async()=>{try{if(A.queue)await cancel();const g=await request('/table/games',{method:'POST',body:{white_name:A.profile?.display_name||t('الأبيض','White'),black_name:t('الصديق','Friend')}});setGame(g);status(t('تبادلا الأدوار على نفس الجهاز.','Take turns on this device.'));}catch(e){status(e.message,true);}};
 $('arena-flip').onclick=()=>{A.flipped=!A.flipped;renderGame();};$('arena-auto-flip').onchange=renderGame;
 $('arena-resign').onclick=()=>{if(confirm(t('تأكيد الاستسلام؟','Confirm resignation?')))send('resign');};
 $('arena-draw').onclick=()=>send('offer_draw');$('arena-accept-draw').onclick=()=>send('accept_draw');$('arena-claim').onclick=()=>send('claim_draw');$('arena-abort').onclick=()=>send('abort');
 $('arena-again').onclick=()=>{A.dismissed=A.game?.id;A.game=null;renderGame();};$('arena-review').onclick=async()=>{const gid=A.game?.review_game_id;if(gid){switchView('games');await openGame(gid);}else switchView('games');};
 $('arena-chat-form').onsubmit=async e=>{e.preventDefault();const input=$('arena-chat-input');try{await api('/games/'+A.game.id+'/messages',{method:'POST',body:{body:input.value}});input.value='';}catch(error){status(error.message,true);}};
 $('arena-mute').onchange=renderGame;
 document.addEventListener('change',e=>{if(e.target.matches('[data-legal-targets]'))window.ChessBoardPro.setLegalTargets(e.target.checked);});
 document.addEventListener('studio:legal-targets',()=>{for(const box of document.querySelectorAll('[data-legal-targets]'))box.checked=window.ChessBoardPro.legalTargetsVisible;});
 document.addEventListener('studio:view',async e=>{if(e.detail.view==='home')refresh();if(e.detail.view==='arena'){$('page-title').textContent=t('اللعب المباشر','Live play');await refresh();stream();if(!A.game||A.game.status!=='active'){const value=await request('/table/current',{signal:new AbortController().signal}).catch(()=>null);if(value?.game?.status==='active')setGame(value.game);}}else{if(A.queue)cancel();if(A.game?.status!=='active')closeStream();}const banner=$('arena-active-banner');if(banner)banner.hidden=e.detail.view==='arena'||A.game?.status!=='active';});
 document.addEventListener('studio:session',e=>{if(A.owner!==e.detail.id){closeStream();clearTimeout(A.searchTimer);A.owner=e.detail.id;A.game=null;A.queue=null;A.profile=null;A.selected=null;A.dismissed=null;}if(e.detail.id){refresh();inviteFromUrl();}});
 document.addEventListener('visibilitychange',()=>{if(!document.hidden&&uid()&&(S.view==='arena'||A.game?.status==='active'))refresh();});
 document.addEventListener('languagechange',labels);
 setInterval(clocks,200);setInterval(()=>{if(uid()&&S.view==='arena'&&!A.stream&&(!window.EventSource||A.game?.mode==='online'&&A.game.status==='active'))refresh();},2500);
 labels();if(uid()){A.owner=uid();refresh();inviteFromUrl();}
})();
