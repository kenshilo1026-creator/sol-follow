'use strict';
// One budget for the entire cache, not one resettable budget per subscription.
// Latched until service restart; Python preserves state across child restarts.
const REASONS=new Set(['websocket-close','websocket-error','subscription-failed',
  'repair-failed','warm-failed','blockhash-failed']);
class CacheRecovery {
  constructor({limit=5,state={},event=()=>{},stop=()=>{}}={}){
    this.limit=Number.isInteger(limit)&&limit>=1&&limit<=100?limit:5;
    this.failures=Number.isInteger(state.failures)?Math.max(0,Math.min(100,state.failures)):0;
    this.paused=state.paused===true||this.failures>=this.limit;
    this.reason=REASONS.has(state.reason)?state.reason:'repair-failed';
    this.event=event;this.stop=stop;this.lastFailure=null;this.healthySince=null;
  }
  snapshot(){return {failures:this.failures,limit:this.limit,paused:this.paused,reason:this.reason};}
  emit(){this.event({event:'cache-recovery',...this.snapshot()});}
  require(){if(this.paused)throw Error('cache-recovery-paused');}
  failure(reason){
    if(this.paused)return;
    this.healthySince=null;
    const now=Date.now();
    // A disconnected socket can reject hundreds of subscriptions at once.
    if(this.lastFailure!==null&&now-this.lastFailure<1000)return;
    this.lastFailure=now;this.reason=REASONS.has(reason)?reason:'repair-failed';this.failures++;
    if(this.failures>=this.limit){this.paused=true;this.stop();}
    this.emit();
  }
  observe(healthy){
    if(this.paused)return;
    if(!healthy){this.healthySince=null;return;}
    if(this.healthySince===null)this.healthySince=Date.now();
    if(this.failures&&Date.now()-this.healthySince>=60000){
      this.failures=0;this.lastFailure=null;this.emit();
    }
  }
}
module.exports={CacheRecovery};
