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
    id:8,revision:7,owner:1,title:'<i>Чек</i>',total:999,qr:999,photo:true,
    reviewing:false,expense:false,canAssign:true,byItem:true,people:[1],shares:{1:999},
    items:[{title:'<img src=x>',amount:999,people:[1]},{title:'Вода',amount:0,people:[]}]
  };
  const state={
    me,focus,groupKey,group:'& <friends>',people:[{id:1,name:'<b>Паша</b>'},{id:2,name:'Лена'}],
    version:3,debts:[{from:2,to:1,amount:500}],history:[],drafts:[draft]
  };
  const calls=[],events={},status={},revoked=[],error={scrollIntoView(){}};
  const stage={
    innerHTML:'',addEventListener(key,fn){events[key]=fn},setAttribute(){},
    querySelector(s){
      if(s==='.err') return error;
      return ['#subtotal','#match','#split'].includes(s)?{}:null;
    },
    querySelectorAll(){return []}
  };
  const file={click(){},addEventListener(key,fn){events[key]=fn}};
  const root={
    dataset:{},addEventListener(){},querySelectorAll(){return [file]},
    querySelector(s){return s==='#collector-screen'?stage:s==='#collector-status'?status:s==='#gallery'?file:{innerHTML:''}}
  };
  const app={
    calls,draft,state,stage,error,status,file,revoked,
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
    setTimeout(){},clearTimeout(){},setInterval(fn){app.sync=()=>fn(true)},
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

test('open one draft from Telegram, claim only your own share and escape labels',async()=>{
  const a=await open();
  const first=a.calls[0];
  assert.equal(first.headers['X-Telegram-Init-Data'],'user=signed');
  assert.equal(first.headers['X-Launch'],'native');
  assert.ok(!('X-Group' in first.headers));
  assert.equal(first.referrerPolicy,'same-origin');
  assert.equal(first.path,'/api');
  assert.match(a.stage.innerHTML,/&lt;img src=x&gt;/);
  assert.doesNotMatch(a.stage.innerHTML,/<img|<b>Паша|<i>Чек|claim:1|dish:0|data-act="edit"/);
  await a.click('claim:0');
  assert.equal(a.calls.at(-1).headers['X-Group'],groupKey);
  assert.deepEqual(a.calls.at(-1).data,{action:'claim',id:8,revision:7,index:0,people:[1,2]});
});

test('payer can assign by person or by dish, review and save are separate requests',async()=>{
  const a=await open({me:1,search:'?launch=button'});
  assert.equal(a.calls[0].headers['X-Launch'],'button');
  a.reply=({action})=>{
    if(action==='review') a.draft.reviewing=true;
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
  await a.click('review');
  assert.equal(a.calls.at(-1).data.action,'review');
  await a.click('save');
  assert.deepEqual(a.calls.at(-1).data,{action:'save',id:8,revision:10});
  assert.match(a.stage.innerHTML,/Мой баланс/);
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

test('a late poll cannot overwrite a vote and simultaneous taps submit once',async()=>{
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
  assert.deepEqual(a.calls[1].data,{action:'expense',title:'Такси',total:120050,people:[1,2],nonce});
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
  assert.match(a.stage.innerHTML,/отправит голосование/);
  await a.click('scan');
  assert.equal(a.calls.at(-1).path,'/scan');
  assert.equal(a.calls.at(-1).data,image);
  assert.equal(a.calls.at(-1).headers['Content-Type'],'image/jpeg');
});

test('equal split shows the whole group, but only your own participation is editable',async()=>{
  const a=await open();
  Object.assign(a.draft,{byItem:false,canAssign:false,total:1500});
  await a.sync();
  assert.match(a.stage.innerHTML,/Позиции чека/);
  assert.doesNotMatch(a.stage.innerHTML,/participant:1|setAll|data-act="review"/);
  await a.click('participant:2');
  assert.deepEqual(a.calls.at(-1).data,{action:'participants',id:8,revision:7,people:[1,2]});
  a.state.drafts=[];
  await a.sync();
  assert.match(a.stage.innerHTML,/Пока нет открытых/);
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
    drafts:[{...a.draft,owner:3,title:'Ужин в горах',people:[3],shares:{3:999},
      items:[{title:'Чай',amount:999,people:[3]}]}]};
}

test('general launch with multiple groups shows only titles until a choice is made',async()=>{
  const a=await open({initial:json({me:2,groups:choices})});
  assert.deepEqual(a.calls[0].data,{action:'state'});
  assert.ok(!('X-Group' in a.calls[0].headers));
  assert.match(a.stage.innerHTML,/Выберите группу/);
  assert.match(a.stage.innerHTML,/&amp; &lt;friends&gt;/);
  assert.match(a.stage.innerHTML,/Поездка/);
  assert.doesNotMatch(a.stage.innerHTML,/opaque-|<friends>|Паша|Лена|Мой баланс|data-act="back"|data-act="tab:/);
  await a.sync();
  assert.equal(a.calls.length,1);
  a.reply=()=>json(secondGroup(a));
  await a.click('switch:1');
  assert.deepEqual(a.calls[1].data,{action:'state'});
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
