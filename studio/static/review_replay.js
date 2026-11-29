'use strict';
(()=>{
 const button=document.getElementById('review-autoplay');if(!button)return;
 const speed=document.getElementById('review-replay-speed'),seek=document.getElementById('review-replay-seek');
 let timer=null,running=false,internal=false,owner=null;
 const text=(ar,en)=>window.I18n?.lang==='en'?en:ar;
 function labels(){button.textContent=running?text('إيقاف مؤقت','Pause'):text('شاهد النقلات','Watch moves');button.disabled=!S.review?.moves.length;button.setAttribute('aria-pressed',String(running));seek.max=String(S.review?.moves.length||0);seek.value=String(S.ply||0);seek.setAttribute('aria-label',text('انتقل إلى نقلة','Seek to move'));speed.setAttribute('aria-label',text('سرعة عرض النقلات','Playback speed'));}
 function stop(){clearTimeout(timer);timer=null;running=false;labels();}
 function tick(){
  if(!running||!S.review||owner!==S.review.id||!document.getElementById('review-modal')?.open||document.hidden||S.scenario){stop();return;}
  if(S.ply>=S.review.moves.length){stop();return;}
  internal=true;goPly(S.ply+1);internal=false;labels();
  timer=setTimeout(tick,Number(speed.value)*1000);
 }
 button.addEventListener('click',()=>{if(running){stop();return;}if(!S.review?.moves.length)return;owner=S.review.id;if(S.ply>=S.review.moves.length){internal=true;goPly(0);internal=false;}running=true;labels();timer=setTimeout(tick,400);});
 seek.addEventListener('input',()=>{const requested=Number(seek.value);stop();goPly(requested);});
 speed.addEventListener('change',()=>{if(running){clearTimeout(timer);timer=setTimeout(tick,Number(speed.value)*1000);}});
 document.addEventListener('studio:position',()=>{if(!internal)stop();labels();});
 document.addEventListener('studio:session',stop);document.addEventListener('studio:view',stop);
 document.addEventListener('visibilitychange',()=>{if(document.hidden)stop();});
 document.getElementById('review-modal')?.addEventListener('close',stop);
 document.addEventListener('languagechange',labels);labels();
})();
