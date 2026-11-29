const {test,expect}=require('@playwright/test');
const projects=['phone320','phone390','tablet','desktop'];
const password='browser-fixture-only-password';
async function login(page,index){const response=await page.request.post('/api/auth/login',{data:{email:`browser${index}@example.test`,password}});expect(response.ok()).toBeTruthy();await page.goto('/');await expect(page.locator('#workspace')).toBeVisible();}
async function go(page,view){await expect(page.locator('#workspace')).toBeVisible();await page.evaluate(view=>switchView(view),view);await expect(page.locator('#view-'+view)).toBeVisible();}
async function fits(page){expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();}
async function move(page,uci){const board=page.locator('#arena-board');const before=await board.getAttribute('data-rendered-fen');await board.locator(`[data-square="${uci.slice(0,2)}"]`).click();await board.locator(`[data-square="${uci.slice(2,4)}"]`).click();await expect(board).not.toHaveAttribute('data-rendered-fen',before);}
test.beforeEach(async({page},info)=>{page.browserErrors=[];page.on('pageerror',e=>page.browserErrors.push(e.message));await login(page,4+2*projects.indexOf(info.project.name));});
test.afterEach(async({page})=>{expect(page.browserErrors).toEqual([]);});

test('local account opens home, assessment resumes and board markers can be hidden',async({page})=>{
 await expect(page.locator('#view-home')).toBeVisible();expect((await (await page.request.get('/api/me')).json()).chess_username).toBeNull();
 await page.locator('#native-assessment-link').click();await page.locator('#assessment-start').click();await expect(page.locator('#assessment-options button')).toHaveCount(3);
 await page.locator('#assessment-skip').click();await expect(page.locator('#assessment-board')).toBeVisible();await expect(page.locator('#assessment-counter')).toHaveText('1 / 32');
 const state=(await (await page.request.get('/api/assessment')).json()).latest;const source=state.task.legal_moves[0].slice(0,2);
 await page.locator(`#assessment-board [data-square="${source}"]`).click();await expect(page.locator('#assessment-board .target').first()).toBeVisible();
 await go(page,'settings');await page.locator('#view-settings [data-legal-targets]').uncheck();await go(page,'assessment');
 await page.locator(`#assessment-board [data-square="${source}"]`).click();await expect(page.locator('#assessment-board .target')).toHaveCount(0);
 await go(page,'settings');await page.locator('#view-settings [data-legal-targets]').check();await go(page,'assessment');await fits(page);
 await page.locator('.topbar .language-select').selectOption('en');await expect(page.locator('#assessment-heading')).toHaveText('Assess my skills');
 await expect(page.locator('#assessment-board [aria-label*="king"]')).toHaveCount(2);
});

test('same-device game records every move and replays in the review modal',async({page},info)=>{
 await go(page,'arena');await page.locator('#arena-table').click();await expect(page.locator('#arena-board')).toBeVisible();
 await page.locator('#arena-game [data-legal-targets]').uncheck();
 for(const uci of ['f2f3','e7e5','g2g4','d8h4'])await move(page,uci);
 await expect(page.locator('#arena-result')).toHaveText('0-1');await fits(page);
 await page.screenshot({path:`test-results/arena-table-${info.project.name}.png`,fullPage:true});
 await page.locator('#arena-review').click();await expect(page.locator('#review-modal')).toBeVisible();
 await page.locator('#review-replay-speed').selectOption('0.7');await page.locator('#review-autoplay').click();
 await expect.poll(()=>page.evaluate(()=>S.ply)).toBeGreaterThanOrEqual(2);
 await page.locator('#review-autoplay').click();await page.locator('#review-replay-seek').evaluate(el=>{el.value='1';el.dispatchEvent(new Event('input',{bubbles:true}));});
 await expect.poll(()=>page.evaluate(()=>S.ply)).toBe(1);await page.locator('#close-review').click();await expect(page.locator('#review-modal')).not.toBeVisible();
});

test('two real sessions receive live moves, reconnect and archive the result',async({page,browser},info)=>{
 const secondContext=await browser.newContext({viewport:page.viewportSize()});const second=await secondContext.newPage();const errors=[];second.on('pageerror',e=>errors.push(e.message));
 try{
  await login(second,5+2*projects.indexOf(info.project.name));await go(page,'arena');await page.locator('#arena-invite').click();
  await expect(page.locator('#arena-invite-link')).toBeVisible();const url=await page.locator('#arena-invite-link').inputValue();await second.goto(url);await expect(second.locator('#view-arena')).toBeVisible();await second.locator('#arena-join').click();
  await expect(page.locator('#arena-game')).toBeVisible();await expect(second.locator('#arena-game')).toBeVisible();
  const a=(await (await page.request.get('/api/arena/state')).json()).game;
  const white=a.side==='white'?page:second,black=white===page?second:page;
  const started=Date.now();await move(white,'e2e4');await expect(black.locator('#arena-board [data-square="e4"] img')).toBeVisible();expect(Date.now()-started).toBeLessThan(2500);
  await black.reload();await go(black,'arena');await expect(black.locator('#arena-board [data-square="e4"] img')).toBeVisible();
  await move(black,'e7e5');await expect(white.locator('#arena-board [data-square="e5"] img')).toBeVisible();
  await white.locator('#arena-chat').evaluate(el=>el.open=true);await white.locator('#arena-chat-input').fill('<img src=x onerror=alert(1)> hello');await white.locator('#arena-chat-send').click();
  await black.locator('#arena-chat').evaluate(el=>el.open=true);await expect(black.locator('#arena-chat-log')).toContainText('<img src=x onerror=alert(1)> hello');await expect(black.locator('#arena-chat-log img')).toHaveCount(0);
  await fits(page);await fits(second);expect((await page.locator('#arena-south').boundingBox()).y+(await page.locator('#arena-south').boundingBox()).height).toBeLessThan(page.viewportSize().height);await page.screenshot({path:`test-results/arena-online-${info.project.name}.png`,fullPage:true});
  black.once('dialog',dialog=>dialog.accept());await black.locator('#arena-resign').click();await expect(white.locator('#arena-result')).toHaveText('1-0');
  await white.locator('#arena-review').click();await expect(white.locator('#review-modal')).toBeVisible();await expect(white.locator('#moves button')).toHaveCount(2);
  await white.locator('#close-review').click();expect(errors).toEqual([]);
 }finally{await secondContext.close();}
});

test('skill queue pairs live accounts without an external username',async({page,browser},info)=>{
 const context=await browser.newContext({viewport:page.viewportSize()});const other=await context.newPage();
 try{await login(other,5+2*projects.indexOf(info.project.name));await go(page,'arena');await go(other,'arena');
  for(const p of [page,other]){if(await p.locator('#arena-again').isVisible())await p.locator('#arena-again').click();await p.locator('#arena-control').selectOption('5+3');await p.locator('#arena-rated').check();}
  await page.locator('#arena-search').click();await expect(page.locator('#arena-cancel')).toBeVisible();await other.locator('#arena-search').click();
  await expect(page.locator('#arena-game')).toBeVisible();await expect(other.locator('#arena-game')).toBeVisible();
  const a=(await (await page.request.get('/api/arena/state')).json()).game;expect(a.match.mode).toBe('skill');expect(a.match.rating_gap).toBe(0);
  await page.locator('#arena-abort').click();await expect(other.locator('#arena-result')).toHaveText('*');
 }finally{await context.close();}
});
