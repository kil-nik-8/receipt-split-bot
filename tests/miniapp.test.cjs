// Run with node --test tests/miniapp.test.cjs. No Telegram connection or live ledger.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {readFileSync} = require('node:fs');
const {webcrypto} = require('node:crypto');
const source = readFileSync(__dirname + '/../miniapp/app.js', 'utf8');
const flush = () => new Promise(resolve=>setImmediate(resolve));

const groupKey='opaque-first-key', otherKey='opaque-second-key';
const choices=[{key:groupKey,title:'& <friends>'},{key:otherKey,title:'Поездка'}];
const json=data=>({ok:true,json:async()=>structuredClone(data)});
const denied={ok:false,status:403,json:async()=>({error:'Недоступно'})};

async function open({signed=true,me=2,focus=8,search='',initial,groups=choices}={}) {
  const draft={
    id:8,revision:7,owner:me,title:'<i>Чек</i>',total:999,qr:999,photo:true,
    expense:false,canAssign:true,byItem:true,people:[me],shares:{[me]:999},
    items:[{title:'<img src=x>',amount:999,people:[me]},{title:'Вода',amount:0,people:[]}]
  };
  const state={
    groupCurrency:'RUB',currencies:{RUB:2,EUR:2,USD:2,JPY:0,KWD:3,THB:2},canSetCurrency:false,
    me,focus,groupKey,group:'& <friends>',people:[{id:1,name:'<b>Паша</b>'},{id:2,name:'Лена'}],
    version:3,debts:[{from:2,to:1,amount:500}],history:[],drafts:[draft]
  };
  const calls=[],events={},status={},revoked=[],error={scrollIntoView(){}};
  const preview={},split={},results={},subtotal={},match={},timers=new Map();
  const stage={
    innerHTML:'',addEventListener(key,fn){events[key]=fn},setAttribute(){},
    querySelector(s){
      if(s==='.err') return error;
      if(s==='#fx-preview'&&this.innerHTML.includes('id="fx-preview"')) return preview;
      if(s==='#fx-results') return results;
      if(s==='#split') return split;
      if(s==='#subtotal') return subtotal;
      if(s==='#match'&&this.innerHTML.includes('id="match"')) return match;
      return null;
    },
    querySelectorAll(){return []}
  };
  const file={click(){},addEventListener(key,fn){events[key]=fn}};
  const root={
    dataset:{},addEventListener(){},querySelectorAll(){return [file]},
    querySelector(s){return s==='#collector-screen'?stage:s==='#collector-status'?status:s==='#gallery'?file:{innerHTML:''}}
  };
  const app={
    calls,draft,state,stage,error,status,file,revoked,preview,split,results,subtotal,match,
    async tick(){
      for (const [fn,ms] of timers) {
        if (ms!==320) continue;
        timers.delete(fn);
        fn();
      }
      await flush();
    },
    press(act){events.click({target:{closest:()=>({dataset:{act}})}})},
    async click(act){
      assert.ok(stage.innerHTML.includes('data-act="'+act+'"'),act);
      app.press(act);
      await flush();
    },
    submit(){events.submit({preventDefault(){}});return flush()},
    input(name,value,dataset={}){events.input({target:{name,value,dataset}})},
    async upload(blob){await app.click('gallery');file.files=[blob];events.change();await flush()},
  };
  vm.runInNewContext(source,{
    window:{
      Telegram:signed?{WebApp:{initData:'user=signed',initDataUnsafe:{start_param:'native'},colorScheme:'dark'}}:undefined,
      scrollTo(){},scrollY:0
    },
    location:{search},matchMedia:()=>({matches:false}),
    document:{getElementById:()=>root,documentElement:{dataset:{}},addEventListener(){}},
    AbortController,URLSearchParams,crypto:webcrypto,
    URL:{createObjectURL:URL.createObjectURL,revokeObjectURL(url){revoked.push(url);URL.revokeObjectURL(url)}},
    Image:class { naturalWidth=960;naturalHeight=1280;async decode(){await app.decode?.()} },
    setTimeout(fn,ms){timers.set(fn,ms);return fn},clearTimeout(fn){timers.delete(fn)},setInterval(fn){app.sync=()=>fn(true)},
    async fetch(path,{headers,body,signal,referrerPolicy}){
      const data=path==='/scan'?body:JSON.parse(body);
      calls.push({path,headers,data,signal,referrerPolicy});
      if (initial&&calls.length===1) return initial;
      const result=await app.reply?.(data,headers);
      if(result) return result;
      if(data.action==='groups') return json({me,groups});
      return {ok:true,json:async()=>structuredClone(state),blob:async()=>new Blob(['receipt'],{type:'image/jpeg'})};
    }
  });
  await flush();
  return app;
}

test('outside Telegram no account data or network requests', async()=>{
  const a=await open({signed:false,search:'?launch=123'});
  assert.match(a.stage.innerHTML,/\/app/);
  assert.equal(a.calls.length,0);
});

test('open a private draft from Telegram, assign a share and escape labels',async()=>{
  const a=await open({me:1});
  const first=a.calls[0];
  assert.equal(first.headers['X-Telegram-Init-Data'],'user=signed');
  assert.equal(first.headers['X-Launch'],'native');
  assert.ok(!('X-Group' in first.headers));
  assert.equal(first.referrerPolicy,'same-origin');
  assert.equal(first.path,'/api');
  assert.match(a.stage.innerHTML,/&lt;img src=x&gt;/);
  assert.doesNotMatch(a.stage.innerHTML,/<img|<b>Паша|<i>Чек|claim:1|dish:0|голосован/i);
  await a.click('selectPerson:2');
  await a.click('claim:0');
  assert.equal(a.calls.at(-1).headers['X-Group'],groupKey);
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:7,index:0,people:[1,2]});
});

test('an unfinished chat upload shows progress only in the app until a draft is ready',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('tab:bills');
  a.state.scanning=true;
  a.state.drafts=[];
  await a.sync();
  assert.match(a.stage.innerHTML,/Распознаю чек из чата/);
  assert.doesNotMatch(a.stage.innerHTML,/Пока нет открытых/);
  a.state.scanning=false;
  a.state.drafts=[a.draft];
  await a.sync();
  assert.doesNotMatch(a.stage.innerHTML,/Распознаю чек из чата/);
  await a.click('bill:8');
  assert.match(a.stage.innerHTML,/&lt;img src=x&gt;/);
});

test('payer assigns by person or by dish and confirms on the same screen',async()=>{
  const a=await open({me:1,search:'?launch=button'});
  assert.equal(a.calls[0].headers['X-Launch'],'button');
  a.reply=({action})=>{
    if(action==='claim') a.draft.shares={1:500,2:499};
    if(action==='save') a.state.drafts=[];
    a.draft.revision++;
  };
  await a.click('selectPerson:2');
  await a.click('claim:0');
  assert.deepEqual(a.calls.at(-1).data.people,[1,2]);
  await a.click('modeView:1');
  await a.click('dish:0');
  await a.click('allPeople');
  await a.click('saveDish');
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:8,index:0,people:[1,2]});
  assert.match(a.stage.innerHTML,/Подтвердить расчёт/);
  assert.match(a.stage.innerHTML,/По участникам/);
  assert.match(a.stage.innerHTML,/4,99\s₽/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="(review|reopen)"|голосован/i);
  await a.click('save');
  assert.deepEqual(a.calls.at(-1).data,{action:'save',id:8,revision:9});
  assert.deepEqual(a.calls.map(c=>c.data.action),['state','claim','claim','save']);
  assert.match(a.stage.innerHTML,/Мой баланс/);
});

test('expense creation goes directly to final amounts, edits stay private and save runs once',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('expense');
  assert.match(a.stage.innerHTML,/Создать расчёт/);
  assert.match(a.stage.innerHTML,/Черновик видите только вы/);
  assert.doesNotMatch(a.stage.innerHTML,/голосован/i);
  a.input('title','Такси');
  a.input('amount','420');
  await a.click('person:2');
  a.reply=({action,title,total,people})=>{
    if (action==='expense') {
      Object.assign(a.draft,{expense:true,byItem:false,canAssign:false,items:[],photo:false,
        title,total,people,qr:null,shares:{1:21000,2:21000}});
      a.state.focus=a.draft.id;
    } else if (action==='participants') {
      Object.assign(a.draft,{people,shares:{2:42000},revision:8});
    } else if(action==='save') a.state.drafts=[];
  };
  await a.submit();
  assert.match(a.stage.innerHTML,/Подтверждение расхода/);
  assert.match(a.stage.innerHTML,/210\s₽/);
  assert.match(a.stage.innerHTML,/Подтвердить расчёт/);
  assert.doesNotMatch(a.stage.innerHTML,/голосован|data-act="review"/i);
  assert.doesNotMatch(a.status.textContent,/групп|голосован/i);
  await a.click('participant:1');
  assert.deepEqual(a.calls.at(-1).data.people,[2]);
  assert.match(a.stage.innerHTML,/425\s₽/);
  a.press('save');
  a.press('save');
  await flush();
  assert.deepEqual(a.calls.map(c=>c.data.action),['state','expense','participants','save']);
  assert.deepEqual(a.calls.at(-1).data,{action:'save',id:8,revision:8});
});

test('the receipt cannot be confirmed until all paid dishes are assigned',async()=>{
  const a=await open({me:1});
  a.draft.items[0].people=[];
  a.draft.shares={};
  await a.sync();
  assert.match(a.stage.innerHTML,/Выберите участников для «&lt;img src=x&gt;»/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="save"/);
  a.reply=({action,people})=>{
    if (action==='claim') {
      a.draft.items[0].people=people;
      a.draft.shares={2:999};
      a.draft.revision++;
    }
  };
  await a.click('selectPerson:2');
  await a.click('claim:0');
  assert.match(a.stage.innerHTML,/Подтвердить расчёт/);
  assert.match(a.stage.innerHTML,/Всё готово/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="review"/);
  await a.click('save');
  assert.deepEqual(a.calls.at(-1).data,{action:'save',id:8,revision:8});
});

test('another payer’s draft is never shown, even if a stale server response sets focus',async()=>{
  const a=await open({me:1});
  for (const byItem of [false,true]) {
    const data={...a.state,me:2,drafts:[{...a.draft,byItem,title:'Скрытый расход'}]};
    const other=await open({initial:json(data),search:'?launch=receipt_origin'});
    assert.doesNotMatch(other.stage.innerHTML,/Скрытый расход|Позиции чека|data-act="(bill:|edit|photo|save|cancel|participant:|claim:)/);
    await other.click('tab:home');
    assert.doesNotMatch(other.stage.innerHTML,/Скрытый расход|data-act="bill:8"/);
    assert.equal(other.calls.length,1);
  }
});

test('editor pauses polling, pins QR total and preserves text on conflict',async()=>{
  const a=await open({me:1});
  await a.click('edit');
  assert.match(a.stage.innerHTML,/readonly/);
  a.input('', 'Отредактировано',{line:'0',part:'0'});
  a.input('checkTotal','99,99');
  await a.sync();
  assert.equal(a.calls.length,1);
  a.draft.revision++;
  a.reply=({action})=>action==='edit'?{ok:false,status:409,json:async()=>({error:'Изменено'})}:null;
  await a.click('saveLines');
  assert.equal(a.calls[1].data.total,999);
  assert.equal(a.calls.at(-1).data.action,'state');
  assert.match(a.stage.innerHTML,/Отредактировано/);
  await a.click('reloadEdit');
  assert.doesNotMatch(a.stage.innerHTML,/Отредактировано/);
});

test('a late poll cannot overwrite an assignment and simultaneous taps submit once',async()=>{
  const a=await open();
  let resolvePoll,resolveVote;
  a.reply=({action})=>new Promise(resolve=>{
    if(action==='state') resolvePoll=resolve;
    else resolveVote=resolve;
  });
  const poll=a.sync();
  const first=a.click('claim:0'),second=a.click('claim:0');
  await Promise.all([first,second]);
  assert.ok(a.calls[1].signal.aborted);
  assert.equal(a.calls.length,3);
  const old=structuredClone(a.state);
  a.draft.title='Новая версия';
  resolveVote();
  await flush();
  resolvePoll({ok:true,json:async()=>old});
  await poll;
  assert.match(a.stage.innerHTML,/Новая версия/);
});

test('enter expense with decimal comma and preserve nonce when retrying',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('expense');
  a.input('title','Такси');
  a.input('amount','1 200,50');
  await a.click('person:2');
  a.reply=()=>({ok:false,status:503,json:async()=>({error:'Повторите'})});
  await a.submit();
  const {nonce}=a.calls[1].data;
  assert.match(nonce,/^[a-f0-9-]{36}$/);
  assert.deepEqual(a.calls[1].data,{action:'expense',title:'Такси',total:120050,people:[1,2],nonce,
    currency:'RUB',groupCurrency:'RUB'});
  await a.submit();
  assert.equal(a.calls.at(-1).data.nonce,nonce);
});

test('manual receipt validates input and includes free rows',async()=>{
  const a=await open({focus:null});
  await a.click('tab:bills');
  await a.click('manual');
  a.input('', 'Чай',{line:'0',part:'0'});
  await a.click('saveLines');
  assert.equal(a.calls.length,1);
  a.input('', '45.55',{line:'0',part:'1'});
  a.input('', 'Вода',{line:'1',part:'0'});
  a.input('', '0',{line:'1',part:'1'});
  await a.click('saveLines');
  const data=a.calls.at(-1).data;
  assert.equal(data.action,'manual');
  assert.equal(data.total,4555);
  assert.deepEqual(data.items,[{title:'Чай',amount:4555},{title:'Вода',amount:0}]);
});

test('settlement requires creditor confirmation and uses viewed ledger version',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('tab:balance');
  await a.click('pair:2:1');
  await a.click('pay');
  assert.equal(a.calls.length,1);
  await a.click('settle');
  assert.deepEqual(a.calls.at(-1).data,{action:'settle',from:2,version:3});
});

test('photo flows require explicit upload consent and use same-origin endpoints',async()=>{
  const a=await open();
  await a.click('photo');
  assert.equal(a.calls.at(-1).path,'/photo');
  await a.click('back');
  await a.click('back');
  const image=new Blob(['receipt'],{type:'image/jpeg'});
  await a.upload(image);
  assert.equal(a.calls.length,2);
  assert.match(a.stage.innerHTML,/Фото и черновик видите только вы.*только итог после подтверждения/);
  assert.doesNotMatch(a.stage.innerHTML,/голосован/i);
  await a.click('scan');
  assert.equal(a.calls.at(-1).path,'/scan');
  assert.equal(a.calls.at(-1).data,image);
  assert.equal(a.calls.at(-1).headers['Content-Type'],'image/jpeg');
});

test('equal split lets the payer choose the whole group and hides a draft once closed',async()=>{
  const a=await open({me:1});
  Object.assign(a.draft,{byItem:false,canAssign:false,total:1500});
  await a.sync();
  assert.match(a.stage.innerHTML,/Позиции чека/);
  assert.match(a.stage.innerHTML,/participant:1/);
  assert.match(a.stage.innerHTML,/setAll/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="review"/);
  await a.click('participant:2');
  assert.deepEqual(a.calls.at(-1).data,{action:'participants',id:8,revision:7,people:[1,2]});
  a.state.drafts=[];
  await a.sync();
  assert.match(a.stage.innerHTML,/Пока нет открытых/);
});

test('a paid line in an equal split requests confirmation and opens the same dish with the latest selection',async()=>{
  const a=await open({me:1});
  a.draft.byItem=false;
  await a.sync();
  assert.match(a.stage.innerHTML,/Разделить по позициям/);
  assert.doesNotMatch(a.stage.innerHTML,/assign:1/);
  const count=a.calls.length;
  await a.click('assign:0');
  await a.click('back');
  await a.click('assign:0');
  assert.equal(a.calls.length,count);
  a.reply=({action})=>{
    if(action==='mode') Object.assign(a.draft,{byItem:true,revision:8});
  };
  await a.click('confirm');
  assert.deepEqual(a.calls.at(-1).data,{action:'mode',id:8,revision:7});
  assert.match(a.stage.innerHTML,/Кто делит\?/);
  await a.click('person:2');
  await a.click('saveDish');
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:8,index:0,people:[1,2]});
});

test('a pending receipt row resumes participant selection after the owner confirms currency',async()=>{
  const a=await open({me:1});
  Object.assign(a.draft,{currency:'RUB',occurredAt:when,pendingCurrency:true});
  await a.sync();
  assert.doesNotMatch(a.stage.innerHTML,/assign:1|data-act="claim/);
  const count=a.calls.length;
  await a.click('assign:0');
  assert.equal(a.calls.length,count);
  assert.match(a.stage.innerHTML,/&lt;img src=x&gt;/);
  a.reply=({action})=>{
    if(action==='currency') Object.assign(a.draft,{pendingCurrency:false,revision:8});
  };
  await a.click('applyCurrency');
  assert.deepEqual(a.calls.at(-1).data,{action:'currency',currency:'RUB',groupCurrency:'RUB',id:8,revision:7,occurredAt:when});
  await a.click('person:2');
  await a.click('saveDish');
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:8,index:0,people:[1,2]});
  assert.match(a.stage.innerHTML,/data-act="dish:0"/);
  await a.click('modeView:0');
  await a.click('selectPerson:2');
  await a.click('claim:0');
  assert.equal(a.calls.at(-1).data.action,'claim');
  const guest=await open({initial:json({...a.state,me:2,drafts:[{...a.draft,pendingCurrency:true}]})});
  assert.doesNotMatch(guest.stage.innerHTML,/data-act="(assign|edit|exchange|claim|dish)/);
});

test('an OCR shortfall requires an explicit correction before opening the selected dish',async()=>{
  const a=await open({me:1});
  Object.assign(a.draft,{currency:'RUB',byItem:false,canAssign:false,total:1500,qr:1500});
  await a.sync();
  assert.match(a.stage.innerHTML,/До итога не хватает 5,01\s₽/);
  assert.match(a.stage.innerHTML,/Сверить и распределить позиции/);
  const count=a.calls.length;
  await a.click('assign:0');
  assert.match(a.stage.innerHTML,/readonly/);
  assert.match(a.match.textContent,/5,01\s₽/);
  await a.click('saveLines');
  assert.match(a.error.textContent,/Сверьте итог/);
  await a.click('addLine');
  assert.equal(a.calls.length,count);
  a.input('','Кофе',{line:'2',part:'0'});
  a.input('','5,01',{line:'2',part:'1'});
  assert.equal(a.match.textContent,'Суммы совпадают');
  a.reply=({action,items})=>{
    if(action==='edit') Object.assign(a.draft,{byItem:true,canAssign:true,revision:8,
      items:items.map(item=>({...item,people:[]}))});
  };
  await a.click('saveLines');
  assert.deepEqual(a.calls.at(-1).data,{action:'edit',id:8,revision:7,total:1500,
    items:[{title:'<img src=x>',amount:999},{title:'Вода',amount:0},{title:'Кофе',amount:501}]});
  await a.click('person:2');
  await a.click('saveDish');
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:8,index:0,people:[2]});
});

test('reconciliation follows the tapped dish through deletions and ignores blank rows',async()=>{
  const a=await open({me:1});
  a.draft.items.unshift({title:'Дубль',amount:999,people:[]},{title:'Ошибка',amount:50,people:[]});
  Object.assign(a.draft,{byItem:false,canAssign:false,currency:'RUB'});
  await a.sync();
  assert.match(a.stage.innerHTML,/Сверх итога/);
  await a.click('assign:2');
  assert.match(a.match.textContent,/Лишние/);
  await a.click('removeLine:0');
  a.input('','',{line:'0',part:'0'});
  a.input('','',{line:'0',part:'1'});
  a.reply=({action,items})=>{
    if(action==='edit') Object.assign(a.draft,{byItem:true,canAssign:true,revision:8,
      items:items.map(item=>({...item,people:[]}))});
  };
  await a.click('saveLines');
  assert.match(a.stage.innerHTML,/&lt;img src=x&gt;/);
  await a.click('person:2');
  await a.click('saveDish');
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:8,index:0,people:[2]});
});

test('a payer can enter a verified discount and edit gross prices without deducting it twice',async()=>{
  const a=await open({me:1});
  Object.assign(a.draft,{byItem:false,canAssign:false,currency:'RUB',total:888,qr:888});
  await a.sync();
  await a.click('assign');
  const count=a.calls.length;
  for (const value of ['-1,11','1,12','9,99','0,001']) {
    a.input('discount',value);
    await a.click('saveLines');
    assert.equal(a.calls.length,count);
  }
  a.input('discount','1,11');
  assert.match(a.subtotal.textContent,/8,88\s₽/);
  assert.equal(a.match.textContent,'Суммы совпадают');
  a.reply=({action,discount})=>{
    if(action==='edit'){
      Object.assign(a.draft,{byItem:true,canAssign:true,revision:8,discount});
      Object.assign(a.draft.items[0],{amount:888,gross:999,people:[]});
    }
  };
  await a.click('saveLines');
  assert.deepEqual(a.calls.at(-1).data,{action:'edit',id:8,revision:7,total:888,discount:111,
    items:[{title:'<img src=x>',amount:999},{title:'Вода',amount:0}]});
  assert.match(a.stage.innerHTML,/До скидки 9,99\s₽.*−1,11\s₽/);
  assert.match(a.stage.innerHTML,/data-act="claim:0"/);
  await a.click('edit');
  assert.match(a.stage.innerHTML,/name="discount" value="1,11"/);
  assert.equal(a.match.textContent,'Суммы совпадают');
  a.input('discount','');
  a.input('','8,88',{line:'0',part:'1'});
  await a.click('saveLines');
  assert.equal(a.calls.at(-1).data.discount,0);
});

test('manual foreign receipt uses the net amount for its quote and retains gross prices for edits',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('tab:bills');
  await a.click('manual');
  await a.click('choose');
  await a.click('chooseCurrency:EUR');
  a.input('','Суп',{line:'0',part:'0'});
  a.input('','65',{line:'0',part:'1'});
  a.input('discount','5');
  a.reply=data=>data.action==='quote'?quote(a):null;
  await a.tick();
  assert.equal(a.calls.at(-1).data.total,6000);
  await a.click('saveLines');
  const {discount,items,total}=a.calls.at(-1).data;
  assert.deepEqual({discount,items,total},{discount:500,items:[{title:'Суп',amount:6500}],total:6000});
});

test('owner confirms a split change, then can choose all and cancel the draft',async()=>{
  const a=await open({me:1});
  a.reply=({action})=>{
    if(action==='mode') a.draft.byItem=false;
    if(action==='cancel') a.state.drafts=[];
    a.draft.revision++;
  };
  await a.click('mode');
  assert.equal(a.calls.length,1);
  await a.click('confirm');
  assert.deepEqual(a.calls.at(-1).data,{action:'mode',id:8,revision:7});
  await a.click('setAll');
  assert.deepEqual(a.calls.at(-1).data,{action:'participants',id:8,revision:8,people:[1,2]});
  await a.click('cancel');
  assert.equal(a.calls.length,3);
  await a.click('confirm');
  assert.deepEqual(a.calls.at(-1).data,{action:'cancel',id:8,revision:9});
  assert.match(a.stage.innerHTML,/Пока нет открытых/);
});

test('payments in history show sender and recipient, not a new expense',async()=>{
  const a=await open({me:1,focus:null});
  a.state.version++;
  a.state.history=[{id:4,date:1729472172,payer:2,title:'Возврат долга',amount:500,shares:{1:500},payment:true}];
  await a.sync();
  await a.click('tab:history');
  await a.click('filter:1');
  assert.doesNotMatch(a.stage.innerHTML,/detail:4/);
  await a.click('filter:2');
  await a.click('detail:4');
  assert.match(a.stage.innerHTML,/Лена → Вы/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="settle"|Доля плательщика/);
});

const ownEvent={id:8,date:1729472172,payer:1,title:'<i>Такси</i>',groupCurrency:'RUB',
  amount:120050,shares:{1:60025,2:60025},payment:false,canDelete:true};
async function expenseDetail(overrides={}) {
  const a=await open({me:1,focus:null});
  // Event and draft IDs deliberately collide to catch accidental draft deletion.
  a.state.history=[{...ownEvent,...overrides}];
  a.state.version=9;
  await a.sync();
  await a.click('tab:history');
  await a.click('detail:8');
  return a;
}

test('delete requires payer, real expense, active currency and an explicit permission',async()=>{
  for (const change of [{payer:2},{payment:true,shares:{2:120050}},{canDelete:false},{canDelete:undefined},
                        {groupCurrency:'USD',canDelete:false}]) {
    const a=await expenseDetail(change);
    assert.doesNotMatch(a.stage.innerHTML,/Удалить расход|data-act="deleteExpense"/);
    if (change.groupCurrency) assert.match(a.stage.innerHTML,/верните валюту расчётов группы на USD/);
    const count=a.calls.length;
    a.press('deleteExpense');
    a.press('confirm');
    await flush();
    assert.equal(a.calls.length,count);
  }
});

test('the payer confirms deletion separately, then sees the new history and recalculated debts',async()=>{
  const a=await expenseDetail(),count=a.calls.length;
  await a.click('deleteExpense');
  assert.match(a.stage.innerHTML,/Удалить расход «&lt;i&gt;Такси&lt;\/i&gt;» на 1\s?200,50\s₽/);
  assert.match(a.stage.innerHTML,/Подтверждённые возвраты сохранятся.*обратный долг/);
  assert.doesNotMatch(a.stage.innerHTML,/<i>Такси/);
  await a.click('back');
  await a.click('deleteExpense');
  await a.sync();
  assert.equal(a.calls.length,count);
  a.reply=data=>{
    if(data.action==='deleteExpense') {
      a.state.history=[];
      a.state.debts=[];
      a.state.version++;
    }
  };
  a.press('confirm');
  a.press('confirm');
  await flush();
  assert.equal(a.calls.length,count+1);
  assert.equal(a.calls.at(-1).headers['X-Group'],groupKey);
  assert.deepEqual(a.calls.at(-1).data,{action:'deleteExpense',id:8,version:9});
  assert.match(a.stage.innerHTML,/Событий пока нет/);
  assert.match(a.status.textContent,/Расход удалён/);
  await a.click('tab:balance');
  assert.match(a.stage.innerHTML,/У вас нет долгов/);
  await a.click('tab:bills');
  assert.match(a.stage.innerHTML,/data-act="bill:8"/);
});

test('409 invalidates the deletion confirmation, including when a refresh fails',async()=>{
  for (const failedRefresh of [false,true]) {
    const a=await expenseDetail();
    await a.click('deleteExpense');
    a.state.version++;
    a.reply=({action})=>{
      if(action==='deleteExpense') return {ok:false,status:409,json:async()=>({error:'Изменено'})};
      if(action==='state'&&failedRefresh) throw Error('Offline');
    };
    await a.click('confirm');
    assert.doesNotMatch(a.stage.innerHTML,/data-act="confirm"/);
    assert.equal(a.calls.at(-1).data.action,'state');
    assert.equal(a.calls.filter(c=>c.data.action==='deleteExpense').length,1);
    if(failedRefresh) assert.match(a.stage.innerHTML,/data-act="retry"/);
    else {
      assert.match(a.stage.innerHTML,/<h1>История/);
      await a.click('detail:8');
      await a.click('deleteExpense');
      await a.click('confirm');
      assert.deepEqual(a.calls.at(-2).data,{action:'deleteExpense',id:8,version:10});
    }
  }
});

test('closed deep link displays a notice instead of selecting another draft',async()=>{
  const a=await open({focus:null,search:'?launch=receipt_somerandompath12'});
  assert.match(a.status.textContent,/уже закрыт/);
  assert.match(a.stage.innerHTML,/В работе/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="claim:0"/);
});

test('reposting an already recorded receipt opens history',async()=>{
  const a=await open({focus:null});
  await a.click('tab:bills');
  await a.upload(new Blob(['receipt'],{type:'image/jpeg'}));
  a.reply=body=>body instanceof Blob?{ok:false,status:409,json:async()=>({error:'Уже учтено'})}:null;
  await a.click('scan');
  assert.match(a.stage.innerHTML,/<h1>История/);
  assert.match(a.status.textContent,/Уже учтено/);
  assert.equal(a.calls.at(-1).data.action,'state');
});

// Intentionally reuse a message id, revision and ledger version across chats.
function secondGroup(a) {
  return {...a.state,group:'Поездка',groupKey:otherKey,focus:null,
    people:[{id:2,name:'Лена'},{id:3,name:'Саша'}],
    debts:[{from:3,to:2,amount:12345}],
    drafts:[{...a.draft,owner:2,title:'Ужин в горах',people:[3],shares:{3:999},
      items:[{title:'Чай',amount:999,people:[3]}]}]};
}

test('silent command opens the right Mini App view once and preserves a server notice',async()=>{
  const a=await open({focus:null});
  for (const [entry,screen] of [['expense',/Новый расход/],['check',/Сфотографировать чек/],['balance',/Мои долги/]]) {
    const b=await open({initial:json({...a.state,entry,notice:'Проверьте ввод'})});
    assert.deepEqual(b.calls[0].data,{action:'state',open:true});
    assert.match(b.stage.innerHTML,screen);
    assert.equal(b.status.textContent,'Проверьте ввод');
    if(entry==='expense') await b.click('back');
    else await b.click('tab:home');
    b.reply=()=>json({...a.state,entry});
    await b.sync();
    assert.deepEqual(b.calls.at(-1).data,{action:'state'});
    assert.match(b.stage.innerHTML,/Мой баланс/);
    assert.doesNotMatch(b.stage.innerHTML,screen);
  }
});

test('a command with data focuses the private draft after explicit group choice',async()=>{
  const a=await open({initial:json({me:2,groups:choices})});
  const second=secondGroup(a);
  a.reply=()=>json({...second,focus:8,entry:'expense'});
  await a.click('switch:1');
  assert.deepEqual(a.calls.at(-1).data,{action:'state',open:true});
  assert.equal(a.calls.at(-1).headers['X-Group'],otherKey);
  assert.match(a.stage.innerHTML,/Ужин в горах/);
  assert.match(a.stage.innerHTML,/data-act="claim:0"/);
  assert.doesNotMatch(a.stage.innerHTML,/Новый расход|friends/);
});

test('general launch with multiple groups shows only titles until a choice is made',async()=>{
  const a=await open({initial:json({me:2,groups:choices})});
  assert.deepEqual(a.calls[0].data,{action:'state',open:true});
  assert.ok(!('X-Group' in a.calls[0].headers));
  assert.match(a.stage.innerHTML,/Выберите группу/);
  assert.match(a.stage.innerHTML,/&amp; &lt;friends&gt;/);
  assert.match(a.stage.innerHTML,/Поездка/);
  assert.doesNotMatch(a.stage.innerHTML,/opaque-|<friends>|Паша|Лена|Мой баланс|data-act="back"|data-act="tab:/);
  await a.sync();
  assert.equal(a.calls.length,1);
  a.reply=()=>json(secondGroup(a));
  await a.click('switch:1');
  assert.deepEqual(a.calls[1].data,{action:'state',open:true});
  assert.equal(a.calls[1].headers['X-Group'],otherKey);
  assert.match(a.stage.innerHTML,/Ужин в горах/);
  assert.doesNotMatch(a.stage.innerHTML,/opaque-|friends|Паша/);
});

test('identical group titles are distinguishable when choosing a group and publishing',async()=>{
  const groups=choices.map(g=>({...g,title:'Поездка'}));
  const a=await open({initial:json({me:2,groups})});
  assert.match(a.stage.innerHTML,/Поездка · №1/);
  assert.match(a.stage.innerHTML,/Поездка · №2/);
  a.reply=()=>json(secondGroup(a));
  await a.click('switch:1');
  await a.click('refresh');
  assert.match(a.stage.innerHTML,/Текущая группа — Поездка · №2/);
  await a.click('expense');
  assert.match(a.stage.innerHTML,/в группе «Поездка · №2»/);
  assert.doesNotMatch(a.stage.innerHTML,/opaque-|№1/);
});

test('one connected group still has a switcher, preserving the selected tab on return',async()=>{
  const a=await open({focus:null,groups:choices.slice(0,1)});
  for(const tab of ['home','balance','bills','history']) {
    await a.click('tab:'+tab);
    assert.match(a.stage.innerHTML,/data-act="groups"/);
  }
  await a.click('filter:2');
  const before=a.stage.innerHTML;
  await a.click('groups');
  assert.deepEqual(a.calls.at(-1).data,{action:'groups'});
  assert.equal(a.calls.at(-1).headers['X-Group'],groupKey);
  assert.match(a.stage.innerHTML,/Текущая группа/);
  assert.match(a.stage.innerHTML,/aria-current="true"/);
  assert.doesNotMatch(a.stage.innerHTML,/opaque-|switch:1/);
  await a.click('back');
  assert.equal(a.stage.innerHTML,before);
  await a.click('groups');
  await a.click('switch:0');
  assert.equal(a.stage.innerHTML,before);
});

test('a chat link focuses the receipt; switching discards old focus and pins new reads and writes',async()=>{
  const a=await open({search:'?launch=receipt_origin'});
  assert.match(a.stage.innerHTML,/claim:0/);
  await a.click('back');
  await a.click('groups');
  const second=secondGroup(a);
  a.reply=(body,headers)=>headers['X-Group']===otherKey&&body.action?json(second):undefined;
  await a.click('switch:1');
  assert.match(a.stage.innerHTML,/Мой баланс/);
  assert.doesNotMatch(a.stage.innerHTML,/claim:0|data-act="back"|friends|Паша/);
  assert.equal(a.status.textContent,'');
  await a.sync();
  await a.click('bill:8');
  assert.match(a.stage.innerHTML,/Саша/);
  await a.click('claim:0');
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:7,index:0,people:[3,2]});
  await a.click('photo');
  assert.equal(a.calls.at(-1).path,'/photo');
  await a.click('back');
  await a.click('back');
  await a.click('tab:bills');
  await a.upload(new Blob(['receipt'],{type:'image/jpeg'}));
  await a.click('scan');
  assert.equal(a.calls.at(-1).path,'/scan');
  for(const {headers} of a.calls.slice(2)){
    assert.equal(headers['X-Launch'],'receipt_origin');
    assert.equal(headers['X-Telegram-Init-Data'],'user=signed');
    assert.equal(headers['X-Group'],otherKey);
  }
  assert.equal(a.revoked.length,2);
});

test('selection clears old content before reply, ignores double taps and stale polls',async()=>{
  const a=await open({focus:null});
  await a.click('refresh');
  assert.match(a.status.textContent,/обновлены/);
  let oldPoll,select;
  a.reply=(data,headers)=>{
    if(data.action==='state') return new Promise(resolve=>{
      if(headers['X-Group']===groupKey) oldPoll=resolve;
      else select=resolve;
    });
  };
  const poll=a.sync();
  await a.click('groups');
  assert.equal(a.status.textContent,'');
  assert.ok(a.calls[2].signal.aborted);
  await a.click('switch:1');
  a.press('switch:0');
  a.press('groups');
  assert.doesNotMatch(a.stage.innerHTML,/friends|Поездка|баланс|Паша|opaque-|Лена|switch:/);
  assert.equal(a.calls.length,5);
  select(json(secondGroup(a)));
  await flush();
  oldPoll(json(a.state));
  await poll;
  assert.match(a.stage.innerHTML,/Ужин в горах/);
  assert.doesNotMatch(a.stage.innerHTML,/friends|Паша|opaque-/);
});

test('when membership disappears, no back button can reveal the previous group',async()=>{
  const a=await open({focus:null,groups:choices.slice(1)});
  await a.click('groups');
  assert.match(a.stage.innerHTML,/Поездка/);
  assert.doesNotMatch(a.stage.innerHTML,/Текущая группа|data-act="back"|friends/);
  await a.click('groups');
  assert.ok(!('X-Group' in a.calls.at(-1).headers));
});

test('denied photo upload revokes the preview and allows a fresh group selection without old key',async()=>{
  const a=await open({focus:null});
  await a.click('tab:bills');
  await a.upload(new Blob(['receipt'],{type:'image/jpeg'}));
  a.reply=()=>denied;
  await a.click('scan');
  assert.equal(a.revoked.length,1);
  assert.match(a.stage.innerHTML,/Выбрать другую группу/);
  assert.doesNotMatch(a.stage.innerHTML,/Паша|friends|blob:|data-act="back"|data-act="scan"/);
  a.reply=()=>undefined;
  await a.click('groups');
  assert.deepEqual(a.calls.at(-1).data,{action:'groups'});
  assert.ok(!('X-Group' in a.calls.at(-1).headers));
  await a.click('switch:0');
  assert.match(a.stage.innerHTML,/Мой баланс/);
});

test('expired launch, mismatched group and changed identity all clear private data',async()=>{
  const deniedLaunch=await open({initial:denied});
  assert.match(deniedLaunch.stage.innerHTML,/Выбрать другую группу/);
  await deniedLaunch.click('groups');
  assert.ok(!('X-Group' in deniedLaunch.calls.at(-1).headers));
  for (const mismatch of [{groupKey:otherKey},{me:3}]) {
    const a=await open({focus:null});
    a.reply=()=>json({...a.state,...mismatch});
    await a.sync();
    assert.match(a.stage.innerHTML,/Выбрать другую группу/);
    assert.doesNotMatch(a.stage.innerHTML,/friends|Лена|Чек|opaque-|data-act="back"/);
  }
});

test('late image decode cannot move a photo between groups',async()=>{
  const a=await open({focus:null});
  let decode;
  a.decode=()=>new Promise(resolve=>{decode=resolve});
  await a.click('tab:bills');
  await a.upload(new Blob(['receipt'],{type:'image/jpeg'}));
  await a.click('groups');
  assert.equal(a.revoked.length,1);
  a.reply=()=>json(secondGroup(a));
  await a.click('switch:1');
  decode();
  await flush();
  assert.match(a.stage.innerHTML,/Ужин в горах/);
  assert.doesNotMatch(a.stage.innerHTML,/blob:|data-act="scan"/);
  assert.ok(!a.calls.some(c=>c.path==='/scan'));
});

const when=1700000013;
const eur={currency:'EUR',groupCurrency:'RUB',rate:'89.025',rateAt:when-999,occurredAt:when,
  source:'Часовой источник',convertedTotal:534150};
const quote=(a,q=eur)=>json({me:a.state.me,groupKey,...q});

test('search by name or ISO, keep amount and title, preview the server quote, pin its timestamp on submission',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('expense');
  a.input('amount','60');
  a.input('title','Ужин <тест>');
  await a.click('person:2');
  await a.click('choose');
  a.input('currencySearch','баТ');
  assert.match(a.results.innerHTML,/chooseCurrency:THB/);
  assert.doesNotMatch(a.results.innerHTML,/chooseCurrency:EUR/);
  a.input('currencySearch','EuR');
  assert.match(a.results.innerHTML,/chooseCurrency:EUR/);
  await a.click('chooseCurrency:EUR');
  assert.match(a.stage.innerHTML,/value="Ужин &lt;тест&gt;"/);
  assert.match(a.stage.innerHTML,/value="60"/);
  a.reply=body=>body.action==='quote'?quote(a):undefined;
  await a.tick();
  assert.deepEqual(a.calls.at(-1).data,{action:'quote',currency:'EUR',total:6000});
  assert.equal(a.calls.at(-1).headers['X-Group'],groupKey);
  assert.match(a.preview.innerHTML,/5\s?341,50\s₽/);
  assert.match(a.preview.innerHTML,/89,025/);
  assert.match(a.preview.innerHTML,/Часовой источник/);
  assert.match(a.split.textContent,/2\s?670,75\s₽/);
  await a.submit();
  const data=a.calls.at(-1).data;
  assert.deepEqual(data,{action:'expense',currency:'EUR',groupCurrency:'RUB',occurredAt:when,
    title:'Ужин <тест>',total:6000,people:[1,2],nonce:data.nonce});
});

test('manual foreign receipt uses the currency precision, user clock and actual local timezone',async()=>{
  const a=await open({focus:null});
  await a.click('tab:bills');
  await a.click('manual');
  await a.click('choose');
  await a.click('chooseCurrency:KWD');
  await a.click('customTime');
  a.input('paidAt','2024-12-01T04:03');
  a.input('', 'Чай',{line:'0',part:'0'});
  a.input('', '1,205',{line:'0',part:'1'});
  await a.click('saveLines');
  const data=a.calls.at(-1).data;
  assert.deepEqual(data,{action:'manual',groupCurrency:'RUB',currency:'KWD',
    occurredAt:new Date(2024,11,1,4,3).getTime()/1000,total:1205,items:[{title:'Чай',amount:1205}],nonce:data.nonce});
});

test('a group with no fractional unit rejects decimal expenses and future dates before sending',async()=>{
  const a=await open({me:1,focus:null});
  a.state.groupCurrency='JPY';
  await a.sync();
  assert.match(a.stage.innerHTML,/500\sJPY/);
  await a.click('expense');
  a.input('title','Поезд');
  a.input('amount','10,01');
  await a.click('person:2');
  await a.submit();
  assert.match(a.error.textContent,/целая/);
  a.input('amount','10');
  await a.click('customTime');
  a.input('paidAt','2099-12-01T12:15');
  await a.submit();
  assert.match(a.error.textContent,/в прошлом/);
  assert.equal(a.calls.length,2);
  await a.click('resetTime');
  await a.submit();
  assert.equal(a.calls.at(-1).data.total,10);
  assert.equal(a.calls.at(-1).data.currency,'JPY');
  assert.equal(a.calls.at(-1).data.groupCurrency,'JPY');
});

test('a pending receipt link opens the original draft with seconds preserved, not a second expense',async()=>{
  const a=await open({me:1,focus:null});
  const draft={...a.draft,total:6000,qr:null,pendingCurrency:true,currency:'RUB',groupCurrency:'RUB',
    occurredAt:when,title:'Ужин',items:[],photo:false,expense:true,byItem:false,canAssign:false};
  const initial={...a.state,drafts:[draft],focus:8};
  const b=await open({me:1,initial:json(initial),search:'?launch=receipt_origin'});
  assert.match(b.stage.innerHTML,/Ужин/);
  assert.match(b.stage.innerHTML,/Выберите валюту покупки/);
  assert.doesNotMatch(b.stage.innerHTML,/data-act="participant:/);
  await b.click('choose');
  await b.click('chooseCurrency:EUR');
  b.reply=data=>data.action==='quote'?quote(b):json({...initial,drafts:[{...draft,...eur,pendingCurrency:false,
    convertedShares:{1:267075,2:267075},people:[1,2],revision:8}]});
  await b.tick();
  assert.deepEqual(b.calls.at(-1).data,{action:'quote',currency:'EUR',total:6000,occurredAt:when,id:8});
  await b.click('applyCurrency');
  assert.deepEqual(b.calls.at(-1).data,{action:'currency',currency:'EUR',groupCurrency:'RUB',id:8,revision:7,occurredAt:when});
  assert.match(b.stage.innerHTML,/5\s?341,50\s₽/);
  assert.match(b.stage.innerHTML,/60\sEUR/);
  assert.match(b.stage.innerHTML,/2\s?670,75\s₽/);
  assert.match(b.stage.innerHTML,/data-act="participant:2"/);
  assert.ok(!b.calls.some(c=>c.data.action==='expense'));
  const other=await open({initial:json({...initial,me:2})});
  assert.doesNotMatch(other.stage.innerHTML,/Ужин|Плательщик выбирает валюту|data-act="bill:8"/);
  assert.doesNotMatch(other.stage.innerHTML,/data-act="(exchange|choose|review|claim|participant)/);
});

test('photo sign-off uses a rescaled preview for JPY and does not invent a fractional amount', async()=>{
  const a=await open({me:1,focus:null});
  await a.click('tab:bills');
  await a.upload(new Blob(['receipt'],{type:'image/jpeg'}));
  Object.assign(a.draft,{currency:'RUB',pendingCurrency:true,total:150000,qr:150000,occurredAt:when});
  a.state.focus=8;
  await a.click('scan');
  assert.match(a.stage.innerHTML,/Выберите валюту покупки/);
  await a.click('choose');
  await a.click('chooseCurrency:JPY');
  a.reply=()=>quote(a,{...eur,currency:'JPY',rate:'0.500',convertedTotal:75000});
  await a.tick();
  assert.equal(a.calls.at(-1).data.total,1500);
  assert.match(a.preview.innerHTML,/750\s₽/);
  await a.click('back');
  assert.match(a.stage.innerHTML,/Выбрать валюту/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="claim/);
});

test('confirmation, balances and item preview use the right distinct units, including a foreign editor',async()=>{
  const a=await open({me:1});
  Object.assign(a.draft,eur,{total:6000,qr:6000,shares:{1:3000,2:3000},convertedShares:{1:267075,2:267075},
    items:[{title:'Паста',amount:6000,people:[1,2]}]});
  await a.sync();
  assert.match(a.stage.innerHTML,/2\s?670,75\s₽/);
  assert.match(a.stage.innerHTML,/60\sEUR/);
  await a.click('edit');
  assert.match(a.stage.innerHTML,/Итог из QR, EUR/);
  await a.click('back');
  assert.match(a.stage.innerHTML,/2\s?675,75\s₽/); // Previous balance was 5 RUB.
  assert.match(a.stage.innerHTML,/5\s?341,50\s₽/);
  assert.match(a.stage.innerHTML,/60\sEUR/);
  assert.doesNotMatch(a.stage.innerHTML,/data-act="review"/);
  await a.click('save');
  assert.deepEqual(a.calls.at(-1).data,{action:'save',id:8,revision:7});
});

test('group setting requires admin, zero debt and no drafts, confirmation keeps the historical currency',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('tab:balance');
  assert.doesNotMatch(a.stage.innerHTML,/data-act="groupCurrency"/);
  a.state.canSetCurrency=true;
  await a.sync();
  assert.match(a.stage.innerHTML,/закройте долги и черновики/);
  a.state.drafts=[];
  await a.sync();
  assert.doesNotMatch(a.stage.innerHTML,/data-act="groupCurrency"/);
  a.state.debts=[];a.state.version++;
  a.state.history=[
    {...eur,id:10,amount:534150,originalTotal:6000,payer:1,payment:false,title:'Ужин',date:when,shares:{1:267075,2:267075}},
    {id:11,amount:267075,currency:'RUB',groupCurrency:'RUB',payer:2,payment:true,date:when,shares:{1:267075}},
  ];
  a.state.currencyLocked=true;
  await a.sync();
  assert.doesNotMatch(a.stage.innerHTML,/data-act="groupCurrency"/);
  a.state.currencyLocked=false;
  await a.sync();
  await a.click('groupCurrency');
  await a.click('chooseCurrency:JPY');
  assert.match(a.stage.innerHTML,/Валюта прошлых операций сохранится/);
  assert.ok(!a.calls.some(c=>c.data.action==='setCurrency'));
  a.reply=body=>{if (body.action==='setCurrency') a.state.groupCurrency=body.currency};
  await a.click('confirm');
  assert.deepEqual(a.calls.at(-1).data,{action:'setCurrency',currency:'JPY'});
  assert.match(a.stage.innerHTML,/0\sJPY/);
  await a.click('tab:history');
  assert.match(a.stage.innerHTML,/2\s?670,75\s₽/);
  await a.click('detail:10');
  assert.match(a.stage.innerHTML,/5\s?341,50\s₽/);
  assert.match(a.stage.innerHTML,/60\sEUR/);
  assert.match(a.stage.innerHTML,/Часовой источник/);
  await a.click('back');
  await a.click('detail:11');
  assert.match(a.stage.innerHTML,/2\s?670,75\s₽/);
});

test('stale preview responses cannot overwrite a different amount, currency or group', async()=>{
  const a=await open({me:1,focus:null});
  await a.click('expense');
  a.input('amount','10');
  await a.click('choose');
  await a.click('chooseCurrency:EUR');
  let release;
  a.reply=()=>new Promise(resolve=>{release=resolve});
  await a.tick();
  const signal=a.calls.at(-1).signal;
  a.input('amount','60');
  assert.ok(signal.aborted);
  a.reply=()=>quote(a);
  await a.tick();
  release(quote(a,{...eur,convertedTotal:89025}));
  await flush();
  assert.match(a.preview.innerHTML,/5\s?341,50\s₽/);
  await a.click('choose');
  await a.click('chooseCurrency:USD');
  a.reply=()=>json({me:1,groupKey:otherKey,...eur,currency:'USD'});
  await a.tick();
  assert.doesNotMatch(a.stage.innerHTML,/Ужин|Паша|friends|data-act="back"/);
  assert.match(a.stage.innerHTML,/подтвердить доступ/);
});

test('a concurrent group currency change keeps the original entry and asks the payer to verify it',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('expense');
  a.input('amount','10,50');
  a.input('title','Театр');
  await a.click('person:2');
  a.state.groupCurrency='EUR';
  a.reply=body=>body.action==='expense'?{ok:false,status:409,json:async()=>({error:'Изменено'})}:undefined;
  await a.submit();
  assert.match(a.stage.innerHTML,/value="Театр"/);
  assert.match(a.stage.innerHTML,/value="10,50"/);
  assert.match(a.status.textContent,/Валюта расчётов теперь EUR/);
  assert.equal(a.calls.filter(c=>c.data.action==='expense').length,1);
  a.reply=()=>undefined;
  await a.submit();
  assert.equal(a.calls.at(-1).data.currency,'RUB');
  assert.equal(a.calls.at(-1).data.groupCurrency,'EUR');
  assert.equal(a.calls.at(-1).data.total,1050);
});

test('a missing rate never previews a refund in the wrong currency and reopens the existing draft',async()=>{
  const a=await open({me:1,focus:null});
  await a.click('expense');
  a.input('amount','60');
  a.input('title','Ужин');
  await a.click('person:2');
  await a.click('choose');
  await a.click('chooseCurrency:EUR');
  a.reply=body=>body.action==='quote'?{ok:false,status:400,json:async()=>({error:'Нет курса'})}:undefined;
  await a.tick();
  assert.match(a.preview.textContent,/Нет курса/);
  assert.doesNotMatch(a.split.textContent,/Вам вернут/);
  Object.assign(a.draft,{currency:'EUR',groupCurrency:'RUB',total:6000,pendingCurrency:true,requestedCurrency:'EUR',
    occurredAt:when,title:'Ужин',expense:true,items:[],photo:false});
  a.state.focus=8;
  await a.submit();
  assert.match(a.stage.innerHTML,/Валюта операции · EUR/);
  await a.click('back');
  assert.doesNotMatch(a.stage.innerHTML,/data-act="review"/);
  await a.click('exchange');
  a.reply=()=>quote(a);
  await a.tick();
  assert.deepEqual(a.calls.at(-1).data,{action:'quote',currency:'EUR',id:8,total:6000,occurredAt:when});
});
