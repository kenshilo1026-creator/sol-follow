'use strict';
// One background read shared by all builds. No cache-miss HTTP in pick().
function refreshConnection(input,shared,connect){
  if(!input.blockhashRpc)return shared;
  // Use a separate verified HTTP transport. Never inherit execution fallback,
  // account websocket or the signal's minContextSlot for this background hash.
  return connect({...input,rpc:input.blockhashRpc,rpcFallback:'',ws:undefined,
    rpcTimeoutMs:input.rpcTimeoutMs||4000,rpcHedgeMs:0,minSlot:0,
    onSubscriptionFailure:undefined});
}
function refreshError(error){
  const allowed=new Set(['execution-endpoint-cooling','execution-http-unavailable','execution-rate-limited',
    'execution-timeout','execution-network-failed','execution-wrong-chain','execution-genesis-unavailable',
    'execution-invalid-json','execution-result-unavailable','execution-rpc-unavailable',
    'execution-context-behind','execution-request-aborted','blockhash-cache-miss']);
  const failure=error?.rpcDetails?.failures?.[0]||error?.rpcFailure||{};
  const reason=allowed.has(failure.reason)?failure.reason:
    allowed.has(error?.message)?error.message:'blockhash-refresh-failed';
  return {reason,...(Number.isInteger(failure.http_status)?{http_status:failure.http_status}:{}),
    ...(Number.isInteger(failure.rpc_code)?{rpc_code:failure.rpc_code}:{})};
}
class BlockhashCache {
  constructor(rpc,{commitment='confirmed',ttlMs=5000,refreshMs=3000,isBusy=()=>false,head=()=>0,onFailure=()=>{}}={}){
    this.rpc=rpc;this.commitment=commitment;this.ttlMs=ttlMs;this.isBusy=isBusy;this.head=head;
    this.row=null;this.pending=null;this.generation=0;this.closed=false;this.hits=0;this.misses=0;
    this.refreshMs=refreshMs;this.attempts=0;this.successes=0;this.failures=0;this.skippedBusy=0;
    this.discarded=0;this.lastAttemptAt=null;this.lastSuccessAt=null;this.lastFailureAt=null;this.lastError=null;
    this.timer=setInterval(()=>{void this.refresh().catch(()=>onFailure());},refreshMs);this.timer.unref();
  }
  invalidate({reason='generation-invalidated'}={}){
    // Account websocket continuity is unrelated to this HTTP snapshot. Keep
    // its original TTL/slot-age checks; explicit forks still discard it.
    if(['websocket-close','websocket-error'].includes(reason))return;
    this.generation++;this.row=null;
  }
  async refresh(){
    if(this.closed)return;
    if(this.isBusy()){this.skippedBusy++;return;}
    if(this.pending)return this.pending;
    const generation=this.generation;
    this.attempts++;this.lastAttemptAt=Date.now();
    this.pending=(async()=>{
      const r=await this.rpc.getLatestBlockhashAndContext({commitment:this.commitment});
      if(this.closed||generation!==this.generation){this.discarded++;return;}
      if(!Number.isSafeInteger(r.context?.slot)||r.context.slot<0||typeof r.value?.blockhash!=='string'
        ||!Number.isSafeInteger(r.value.lastValidBlockHeight)||r.value.lastValidBlockHeight<=0)throw Error('blockhash-cache-miss');
      if(this.row&&r.context.slot<this.row.slot){this.discarded++;return;}
      this.row={slot:r.context.slot,value:r.value,at:Date.now()};
      this.successes++;this.lastSuccessAt=this.row.at;this.lastError=null;
    })();
    try{return await this.pending;}catch(error){
      this.failures++;this.lastFailureAt=Date.now();this.lastError=refreshError(error);throw error;
    }finally{this.pending=null;}
  }
  snapshot(){
    return {refresh_ms:this.refreshMs,attempts:this.attempts,successes:this.successes,failures:this.failures,
      skipped_busy:this.skippedBusy,discarded:this.discarded,in_flight:!!this.pending,
      last_attempt_at_ms:this.lastAttemptAt,last_success_at_ms:this.lastSuccessAt,last_failure_at_ms:this.lastFailureAt,
      cache_age_ms:this.row?Math.max(0,Date.now()-this.row.at):null,cache_slot:this.row?.slot??null,
      last_error:this.lastError?{...this.lastError}:null};
  }
  pick(minSlot=0){
    const r=this.row,age=r?Date.now()-r.at:-1;
    // A recent hash can precede the trigger slot. Do not confuse this with the
    // minContextSlot barrier on pool reads / simulation / submission.
    if(!r||age<0||age>this.ttlMs||Math.max(minSlot,this.head())-r.slot>32){
      this.misses++;throw Error('blockhash-cache-miss');
    }
    this.hits++;return {...r.value};
  }
  close(){this.closed=true;clearInterval(this.timer);this.invalidate();}
}
module.exports={BlockhashCache,refreshConnection};
