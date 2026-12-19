const test = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {runInNewContext} = require('node:vm');
const {webcrypto} = require('node:crypto');
const html = readFileSync(join(__dirname,'index.html'),'utf8');
const code = html.split('<script>')[1].split('</script>')[0];

// Exercise the actual page script. Browser rendering and the OCR transport are stubbed.
function demo(scan, offline=false) {
  const listeners = {}, revoked = [], alerts = {textContent:''};
  const stage = {
    addEventListener(name,fn){listeners[name]=fn},
    querySelector(selector){return selector === '.err' ? alerts : null},
  };
  const root = {
    dataset:{},addEventListener(){},querySelectorAll(){return []},
    querySelector(selector){return selector === '#collector-screen' ? stage : {innerHTML:''}},
    getBoundingClientRect(){return {top:0}},
  };
  const context = {
    crypto:webcrypto,AbortController,document:{getElementById:()=>root},
    Image:class {async decode(){}},URL:{createObjectURL:()=> 'blob:demo',revokeObjectURL:url=>revoked.push(url)},
    matchMedia:()=>({addEventListener(){}}),setTimeout(){},clearTimeout(){},
    fetch:async (url,options)=>{
      assert.equal(url,'/api/scan');
      assert.equal(options.headers['X-Collector'],'prototype');
      return {ok:true,json:async()=>scan()};
    }
  };
  const source = offline ? code : code.replace('const localScanner = false;', 'const localScanner = true;');
  runInNewContext(source.replace(/\}\)\(\);\s*$/, 'globalThis.app={get state(){return s},route,importPhoto,scanData};})();'), context);
  const click = act=>listeners.click({target:{closest:()=>({dataset:{act}})}});
  const upload = (group=false)=>context.app.importPhoto(new Blob(['receipt'],{type:'image/jpeg'}),group);
  return {app:context.app,click,upload,revoked,alerts,stage};
}

const receipt = {
  items:[{name:'Тост',amount:128000,quantity:2,unit_price:64000},{name:'Вода',amount:0}],
  total:128000,qr_total:128000
};

test('direct capture splits verified portions, checks QR on edits and reuses the same photo across routes',async()=>{
  let calls=0;
  const {app,click,upload,alerts,stage}=demo(()=>{calls++;return receipt});
  await upload();
  const edit=app.route();
  assert.equal(edit.lines.length,2);
  assert.equal(edit.lines[1][0],'Тост · 2/2');
  assert.equal(edit.omitted,1);
  assert.match(stage.innerHTML,/Итог из QR/);
  edit.lines[0][1]='700';
  click('saveLines');
  assert.match(alerts.textContent,/Сверьте итог/);
  assert.equal(app.route(),edit);
  edit.lines[0][1]='640';
  click('saveLines');
  const id=app.route().id;
  assert.equal(app.route().view,'bill');
  click('editLines');
  app.route().lines[1][1]='1';
  click('saveLines');
  assert.equal(app.route().view,'edit');
  click('back');click('back');click('chat');
  await upload(true);
  assert.equal(app.route().id,id);
  assert.equal(calls,1);
  assert.equal(app.state.bills.filter(b=>b.fileKey).length,1);
});

test('an uploaded /check appears once and opens the same split from chat and the receipts page',async()=>{
  const {app,click,upload,stage,revoked}=demo(()=>receipt);
  click('chat');
  await upload(true);
  const id=app.route().selected;
  assert.equal(app.route().view,'chat');
  assert.equal(app.state.bills[0].id,id);
  assert.match(stage.innerHTML,/Открыть и разделить чек/);
  click('bill:'+id);click('saveLines');click('selectPerson:1');click('claim:0');click('back');
  assert.match(stage.innerHTML,/Распределено 1 из 2/);
  click('back');click('bill:'+id);
  assert.equal(app.route().view,'bill');
  assert.equal(app.state.bills[0].items[0].people[0],1);
  click('claim:1');click('reviewBill');click('save');
  assert.equal(app.state.events.at(-1).amount,128000);
  assert.equal(app.state.events.at(-1).shares[1],64000);
  assert.ok(revoked.includes('blob:demo'));
  assert.doesNotMatch(JSON.stringify(app.state),/blob:demo/);
  click('tab:bills');await upload();
  assert.equal(app.route().view,'detail');
  assert.equal(app.state.events.filter(e=>e.id===id).length,1);
});

test('only the author can check an incoming receipt before others mark their portions',()=>{
  const {app,click}=demo();
  const id=app.state.bills.find(b=>b.channel==='group').id;
  click('user:1');click('bill:'+id);
  assert.equal(app.route().view,'waiting');
  click('back');click('user:0');click('bill:'+id);click('saveLines');
  click('back');click('user:1');click('bill:'+id);click('claim:0');
  assert.equal(app.route().view,'bill');
  assert.equal(app.state.bills.find(b=>b.id===id).items[0].people[0],1);
});

test('offline file keeps the original for manual entry, no network or invented positions',async()=>{
  let scans=0;
  const {app,upload,revoked,click}=demo(()=>{scans++;return receipt},true);
  await upload();
  assert.equal(scans,0);
  assert.equal(app.route().tmp,'blob:demo');
  assert.ok(app.route().lines.every(l=>!l[0]&&!l[1]));
  click('back');
  assert.deepEqual(revoked,['blob:demo']);
});

test('abandoning an in-flight scan cannot create a late receipt',async()=>{
  let resolve,start;
  const pending=new Promise(done=>{resolve=done});
  const started=new Promise(done=>{start=done});
  const {app,upload,click}=demo(()=>{start();return pending});
  const count=app.state.bills.length;
  click('chat');
  const task=upload(true);
  await started;
  click('back');resolve(receipt);await task;
  assert.equal(app.route().view,'chat');
  assert.equal(app.state.bills.length,count);
});
