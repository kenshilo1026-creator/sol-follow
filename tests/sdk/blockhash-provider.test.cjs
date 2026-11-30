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
    const count=calls.length;await assert.rejects(cache.refresh());assert.equal(calls.length,count);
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
});
