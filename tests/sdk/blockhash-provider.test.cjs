'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict');
const {mkdtempSync,rmSync}=require('node:fs'),{tmpdir}=require('node:os'),{join}=require('node:path');
const {BlockhashCache,refreshConnection}=require('../../trade_execution/sdk/blockhash-cache.cjs');
const {connectionFor}=require('../../trade_execution/sdk/build.cjs');
const {sharedCooldown}=require('../../trade_execution/sdk/endpoint-cooldown.cjs');
const {MAINNET}=require('../../trade_execution/sdk/execution-rpc.cjs');
const {withReporter}=require('../../trade_execution/sdk/public-rpc.cjs');

test('blank preserves existing connection; dedicated never inherits fallback or websocket',()=>{
  const shared={};let options;
  const input={rpc:'https://alchemy.example/key',rpcFallback:'https://public.example',
    ws:'wss://accounts.example/key',minSlot:500,lookupTables:[],rpcHedgeMs:75};
  assert.equal(refreshConnection(input,shared,()=>assert.fail()),shared);
  const selected=refreshConnection({...input,blockhashRpc:'https://nodereal.example/key'},shared,c=>{options=c;return {};});
  assert.notEqual(selected,shared);assert.equal(options.rpc,'https://nodereal.example/key');
  assert.equal(options.rpcFallback,'');assert.equal(options.ws,undefined);
  assert.equal(options.minSlot,0);assert.equal(options.rpcHedgeMs,0);
  assert.equal(input.rpcFallback,'https://public.example');
});

test('dedicated refresh bypasses other endpoint cooldowns, verifies mainnet, and never falls back',async t=>{
  const directory=mkdtempSync(join(tmpdir(),'sol-blockhash-'));
  t.after(()=>rmSync(directory,{recursive:true,force:true}));
  const input={rpc:'https://alchemy.example/secret',rpcFallback:'https://public.example',
    blockhashRpc:'https://nodereal.example/private-key',rpcCooldownDir:directory,
    minSlot:999,lookupTables:[],commitment:'processed',rpcTimeoutMs:500};
  const cooldown=sharedCooldown(directory);
  for(const url of [input.rpc,input.rpcFallback])cooldown.set(url,Date.now()+60000);
  let limited=false;const calls=[],events=[];
  t.mock.method(globalThis,'fetch',async(url,options)=>{
    const body=JSON.parse(options.body);calls.push({url,body});
    assert.equal(url,input.blockhashRpc);
    if(limited)return new Response('private-key',{status:429,headers:{'Retry-After':'30'}});
    const result=body.method==='getGenesisHash'?MAINNET:
      {context:{slot:100},value:{blockhash:'11111111111111111111111111111111',lastValidBlockHeight:500}};
    return new Response(JSON.stringify({jsonrpc:'2.0',id:body.id,result}));
  });
  const rpc=refreshConnection(input,{},connectionFor);
  t.after(()=>rpc.stopCacheSubscriptions());
  const cache=new BlockhashCache(rpc,{refreshMs:999999,commitment:'processed'});
  t.after(()=>cache.close());
  await withReporter(e=>events.push(e),async()=>{
    await cache.refresh();assert.equal(cache.pick(100).lastValidBlockHeight,500);
    assert.deepEqual(calls.map(c=>c.body.method),['getGenesisHash','getLatestBlockhash']);
    assert.equal(calls[1].body.params[0].minContextSlot,0);
    limited=true;await assert.rejects(cache.refresh());
    assert.deepEqual(cache.snapshot().last_error,{reason:'execution-rate-limited',http_status:429});
    const count=calls.length;await assert.rejects(cache.refresh());assert.equal(calls.length,count);
    assert.equal(cache.snapshot().last_error.reason,'execution-endpoint-cooling');
  });
  assert(!JSON.stringify(events).includes('private-key'));
  cache.row.at-=5001;assert.throws(()=>cache.pick(100),/blockhash-cache-miss/);
});

test('dedicated provider on a different chain cannot populate hash cache',async t=>{
  t.mock.method(globalThis,'fetch',async(url,options)=>{
    const body=JSON.parse(options.body);assert.equal(body.method,'getGenesisHash');
    return new Response(JSON.stringify({jsonrpc:'2.0',id:body.id,result:'11111111111111111111111111111111'}));
  });
  const rpc=refreshConnection({blockhashRpc:'https://wrong.example/key',lookupTables:[]},{},connectionFor);
  t.after(()=>rpc.stopCacheSubscriptions());
  const cache=new BlockhashCache(rpc,{refreshMs:999999});t.after(()=>cache.close());
  await assert.rejects(cache.refresh());assert.equal(cache.row,null);
  assert.equal(cache.snapshot().successes,0);
  assert.equal(cache.snapshot().last_error.reason,'execution-wrong-chain');
});

test('refresh telemetry distinguishes timer success, pause, failed HTTP and discarded fork reply',{timeout:2000},async t=>{
  let busy=true,resolve,reply;
  const rpc={getLatestBlockhashAndContext(){return new Promise(done=>{resolve=done;reply?.();});}};
  const cache=new BlockhashCache(rpc,{refreshMs:20,isBusy:()=>busy});t.after(()=>cache.close());
  cache.timer.ref();
  await cache.refresh();assert.equal(cache.snapshot().attempts,0);assert.equal(cache.snapshot().skipped_busy,1);
  busy=false;
  await new Promise(done=>{reply=done;}); // interval, without an explicit refresh()
  const pending=cache.pending;
  assert.equal(cache.snapshot().attempts,1);assert.equal(cache.snapshot().in_flight,true);
  resolve({context:{slot:100},value:{blockhash:'hash',lastValidBlockHeight:500}});
  await pending;await Promise.resolve();clearInterval(cache.timer);
  assert.equal(cache.snapshot().successes,1);assert.equal(cache.snapshot().cache_slot,100);
  assert.equal(typeof cache.snapshot().last_success_at_ms,'number');
  rpc.getLatestBlockhashAndContext=async()=>{throw Object.assign(Error('https://secret/key'),{
    rpcDetails:{failures:[{reason:'execution-http-unavailable',http_status:404,message:'secret-key'}]}});};
  await assert.rejects(cache.refresh());
  assert.deepEqual(cache.snapshot().last_error,{reason:'execution-http-unavailable',http_status:404});
  assert(!JSON.stringify(cache.snapshot()).includes('secret'));
  rpc.getLatestBlockhashAndContext=()=>new Promise(done=>{resolve=done;});
  const stale=cache.refresh();cache.invalidate();resolve({context:{slot:101},value:{blockhash:'hash',lastValidBlockHeight:500}});
  await stale;assert.equal(cache.snapshot().discarded,1);assert.equal(cache.snapshot().successes,1);
  assert.equal(cache.snapshot().cache_age_ms,null);
});
