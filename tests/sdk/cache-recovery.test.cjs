'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict');
const {EventEmitter}=require('node:events'),web3=require('@solana/web3.js');
const {CacheRecovery}=require('../../trade_execution/sdk/cache-recovery.cjs');
const {AccountCache}=require('../../trade_execution/sdk/account-cache.cjs');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

test('failure budget coalesces disconnect storms and remains latched across child restart',t=>{
  let now=1000,stops=0;const events=[];t.mock.method(Date,'now',()=>now);
  const guard=new CacheRecovery({limit:3,event:e=>events.push(e),stop:()=>stops++});
  for(let i=0;i<512;i++)guard.failure('subscription-failed');
  assert.equal(guard.failures,1);assert.equal(events.length,1);
  for(let i=0;i<2;i++){now+=1100;guard.failure('websocket-close');}
  assert.equal(stops,1);assert(guard.paused);
  now+=3600000;guard.observe(true);guard.failure('repair-failed');
  assert.equal(events.length,3);assert.throws(()=>guard.require(),/cache-recovery-paused/);
  const replacement=new CacheRecovery({limit:3,state:guard.snapshot()});
  assert.throws(()=>replacement.require(),/cache-recovery-paused/);
});

test('only 60 seconds continuously healthy resets the failure budget',t=>{
  let now=0;t.mock.method(Date,'now',()=>now);const events=[];
  const guard=new CacheRecovery({event:e=>events.push(e)});guard.failure('repair-failed');
  guard.observe(true);now=59000;guard.observe(true);assert.equal(guard.failures,1);
  guard.observe(false);now=60000;guard.observe(true);now=119999;guard.observe(true);
  assert.equal(guard.failures,1);now=120000;guard.observe(true);
  assert.equal(guard.failures,0);assert.equal(events.at(-1).failures,0);
});

test('failed repairs stop at limit even after invalidations; foreground exits still read HTTP',async t=>{
  let now=10000,reads=0,stops=0,next=0,fail=true;const states=new Map();
  t.mock.method(Date,'now',()=>now);
  const rpc={_rpcWebSocket:new EventEmitter(),_rpcWebSocketConnected:true,
    onAccountChange:()=>next++,_onSubscriptionStateChange:(id,fn)=>{states.set(id,fn);return ()=>states.delete(id);},
    removeAccountChangeListener:async()=>{},stopCacheSubscriptions:()=>stops++,
    getMultipleAccountsInfoAndContext:async keys=>{reads++;if(fail)throw Error('offline');
      return {context:{slot:10},value:keys.map(()=>({data:Buffer.from('exit-state')}))};}};
  let cache;const guard=new CacheRecovery({limit:3,stop:()=>cache.suspend()});
  cache=new AccountCache(rpc,{recovery:guard});t.after(()=>cache.close());
  const key=web3.Keypair.generate().publicKey;cache.keepShared([key]);states.get(0)('subscribed');await tick();
  assert.equal(reads,1);
  for(let i=0;i<2;i++){
    now+=10000;cache.invalidate({subscriptionsLost:false,reason:'websocket-error'});await tick();
  }
  assert(guard.paused);assert.equal(reads,3);assert.equal(stops,1);
  for(let i=0;i<30;i++){now+=10000;cache.recoverShared();cache.keepShared([key]);await tick();}
  assert.equal(reads,3);assert.equal(cache.subscriptions.size,0);assert.equal(cache.repairTimer,null);
  fail=false;const value=await cache.view(10).getAccountInfo(key);
  assert.equal(value.data.toString(),'exit-state');assert.equal(reads,4);assert.equal(cache.subscriptions.size,0);
});

test('replacement worker keeps a paused budget: no background HTTP, WSS or blockhash refresh', {timeout:10000},async t=>{
  const http=require('node:http'),{spawn}=require('node:child_process'),readline=require('node:readline'),path=require('node:path');
  let calls=0,sockets=0;
  const server=http.createServer((req,res)=>{
    calls++;let body='';req.on('data',c=>body+=c);req.on('end',()=>{
      const r=JSON.parse(body);res.setHeader('content-type','application/json');
      res.end(JSON.stringify({jsonrpc:'2.0',id:r.id,result:{context:{slot:100},value:r.params[0].map(()=>null)}}));
    });
  });
  const wss=new (require('ws').Server)({server});wss.on('connection',socket=>{sockets++;socket.close();});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const child=spawn(process.execPath,[path.resolve(__dirname,'../../trade_execution/sdk/worker.cjs')],{stdio:['pipe','pipe','ignore']});
  const exited=new Promise(resolve=>child.once('exit',resolve));
  t.after(async()=>{child.kill();await exited;for(const socket of wss.clients)socket.terminate();
    wss.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));});
  const lines=readline.createInterface({input:child.stdout}),pending=new Map();let id=0;
  lines.on('line',line=>{const r=JSON.parse(line);if(r.result||r.error)pending.get(r.id)?.(r);});
  const input={rpc:`http://127.0.0.1:${server.address().port}`,ws:`ws://127.0.0.1:${server.address().port}`,
    route:'prime',minSlot:0,lookupTables:[],primeAccounts:[web3.Keypair.generate().publicKey.toBase58()],
    cacheMaxFailures:5,cacheRecoveryState:{failures:5,paused:true,reason:'websocket-close'},
    blockhashCache:{refreshMs:20}};
  const request=extra=>new Promise(resolve=>{const n=++id;pending.set(n,resolve);
    child.stdin.write(JSON.stringify({id:n,input:{...input,...extra}})+'\n');});
  for(let i=0;i<3;i++)assert.equal((await request({operation:'bootstrap'})).error,'cache-recovery-paused');
  await new Promise(resolve=>setTimeout(resolve,100));assert.equal(calls,0);assert.equal(sockets,0);
  assert.equal((await request({operation:'build'})).error,'buy-cache-miss');assert.equal(calls,0);
  // The foreground HTTP view used by exits still works on the replacement.
  assert((await request({operation:'prime'})).result.warmed);assert.equal(calls,1);
  await new Promise(resolve=>setTimeout(resolve,100));assert.equal(calls,1);assert.equal(sockets,0);
});
