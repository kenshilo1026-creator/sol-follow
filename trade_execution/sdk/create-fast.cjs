'use strict';
// Create-derived addresses are hints, never synthetic mint/curve state.
const web3=require('@solana/web3.js'),pump=require('@pump-fun/pump-sdk');
const {PLATFORM,PROGRAM}=require('./stonk.cjs');
// Request-scoped address derivations only, never reserve/account state. Recheck
// every hint binding on each call, including when callers reuse/mutate input.
const derived=new WeakMap();
function poolAddress(input,launchpad){
  const key=[launchpad,input.mint,input.quoteMint].join(':');
  const previous=derived.get(input);
  if(previous?.key===key)return previous.pool;
  const mint=new web3.PublicKey(input.mint),quote=new web3.PublicKey(input.quoteMint);
  const pool=(launchpad==='pump.fun'?pump.bondingCurvePda(mint):
    web3.PublicKey.findProgramAddressSync([Buffer.from('pool'),mint.toBuffer(),quote.toBuffer()],PROGRAM)[0]).toBase58();
  derived.set(input,{key,pool});
  return pool;
}
function hint(input){
  const h=input.createHint;
  if(!h||h.version!==1||h.mint!==input.mint||h.quoteMint!==input.quoteMint||h.slot!==input.minSlot)return null;
  if(['pump_native_curve','sol_to_pump_curve'].includes(input.route)&&h.launchpad==='pump.fun'
    &&poolAddress(input,'pump.fun')===h.pool)return h;
  if(['stonk_native_curve','sol_to_stonk_curve'].includes(input.route)&&h.launchpad==='stonk'
    &&input.pool===h.pool&&poolAddress(input,'stonk')===h.pool){
    if(h.config)new web3.PublicKey(h.config);
    return h;
  }
  return null;
}
const common=[pump.GLOBAL_PDA,pump.PUMP_FEE_CONFIG_PDA,PLATFORM];
function shared(input){
  const h=hint(input);
  return [...common,...(h&&input.quoteMint!==require('@solana/spl-token').NATIVE_MINT.toBase58()?[new web3.PublicKey(input.quoteMint)]:[]),...(h?.launchpad==='stonk'&&h.config?[new web3.PublicKey(h.config)]:[])];
}
function settings(input){
  const h=hint(input);
  return [...common,...(h?.launchpad==='stonk'&&h.config?[new web3.PublicKey(h.config)]:[])];
}
module.exports={hint,shared,common,settings};
