'use strict';
const publicRpc=require('./public-rpc.cjs');
const exceptions=require('./exception-diagnostics.cjs');
// Pinned SDKs build fresh unsigned instructions. No key loading or broadcast.
const BN = require('bn.js');
const risk=require('./risk.cjs');
const priorityFee=require('./priority-fee.cjs');
const assert = require('node:assert/strict');
const web3 = require('@solana/web3.js');
const spl = require('@solana/spl-token');
const pump = require('@pump-fun/pump-sdk');
const dlmmModule = require('@meteora-ag/dlmm');
const DLMM = dlmmModule.default || dlmmModule;
const DLMM_ID = new web3.PublicKey('LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo');
const MEMO = new web3.PublicKey('MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr');
const buyIdl = pump.pumpIdl.instructions.find(x => x.name === 'buy_v2');
const exactIdl = pump.pumpIdl.instructions.find(x => x.name === 'buy_exact_quote_in_v2');
const nativeBuyIdl = pump.pumpIdl.instructions.find(x => x.name === 'buy');
const nativeExactIdl = pump.pumpIdl.instructions.find(x => x.name === 'buy_exact_sol_in');
const REASONS = new Set(['invalid-buy-compute-units','buy-cache-miss','create-state-changed','invalid-priority-fee','execution-rpc-unavailable','execution-context-behind','execution-request-aborted',
  'spot-index-unavailable','sweep-quote-expired','sell-balance-unavailable','sell-fill-rejected','invalid-integer','invalid-u64','invalid-percent','dust-route',
  'unsupported-graduation','graduated-pool-unavailable','cpmm-pool-rejected','cpmm-quote-rejected','cpmm-pool-not-open',
  'pumpswap-pool-rejected','pumpswap-quote-rejected','pumpswap-sell-disabled',
  'unsupported-mint-extension','uninitialized-mint','unexpected-signer','transaction-too-large',
  'non-native-only','invalid-slot','invalid-tables','account-owner','token-program',
  'curve-graduated-or-quote-mismatch','dlmm-quote-mismatch','dlmm-token-program',
  'insufficient-sol-liquidity','partial-swap','rounding-exhausts-slippage','simulation-rejected','native-only','unknown-route',
  'jupiter-rate-limited','jupiter-build-failed','jupiter-route-rejected','stonk-pool-rejected',
  'stonk-curve-rejected','stonk-fill-rejected','invalid-risk-data','pool-fee-limit','total-fee-limit','token-tax-limit','quote-token-tax-limit',
  'cache-recovery-paused','price-impact-limit','cached-route-rejected','cache-slot-behind','cache-disconnected','price-cache-miss','blockhash-cache-miss','invalid-priority','pump-fill-rejected','market-cap-price-unavailable','market-cap-supply-unavailable','market-cap-route-unavailable']);

function integer(v) {
  if (!/^[0-9]+$/.test(String(v))) throw Error('invalid-integer');
  const n = new BN(String(v));
  if (n.isZero() || n.bitLength() > 64) throw Error('invalid-u64');
  return n;
}
function fraction(percent) {
  if (!/^\d+(\.\d+)?$/.test(String(percent))) throw Error('invalid-percent');
  const [whole, decimals = ''] = String(percent).split('.');
  const denominator = new BN(10).pow(new BN(decimals.length)).muln(100);
  const numerator = new BN(whole + decimals);
  if (numerator.isZero() || numerator.muln(5).gt(denominator)) throw Error('invalid-percent');
  return {numerator, denominator};
}
function minimums(quoteOut, expectedTokens, percent) {
  const {numerator:n, denominator:d} = fraction(percent);
  // Reserve half the end-to-end tolerance for the first leg. The final Pump
  // bound uses the FULL quote's token output, so tolerances never compound.
  const quoteIn = quoteOut.mul(d.muln(2).sub(n)).div(d.muln(2));
  const minOut = expectedTokens.mul(d.sub(n)).add(d.subn(1)).div(d);
  if (quoteIn.lten(0) || minOut.lten(0)) throw Error('dust-route');
  return {quoteIn, minOut};
}
function exactQuoteInstruction(ix, quoteIn, minOut) {
  assert.deepEqual(buyIdl.accounts, exactIdl.accounts);
  assert(ix.programId.equals(pump.PUMP_PROGRAM_ID));
  assert(ix.data.subarray(0,8).equals(Buffer.from(buyIdl.discriminator)));
  return new web3.TransactionInstruction({programId:ix.programId, keys:ix.keys,
    data:Buffer.concat([Buffer.from(exactIdl.discriminator),
                       quoteIn.toArrayLike(Buffer,'le',8),minOut.toArrayLike(Buffer,'le',8)])});
}
function exactNativeInstruction(ix, amount, minOut) {
  assert.deepEqual(nativeBuyIdl.accounts,nativeExactIdl.accounts);
  assert(ix.programId.equals(pump.PUMP_PROGRAM_ID));
  assert(ix.data.length===25 && ix.data.subarray(0,8).equals(Buffer.from(nativeBuyIdl.discriminator)));
  return new web3.TransactionInstruction({programId:ix.programId,keys:ix.keys,
    data:Buffer.concat([Buffer.from(nativeExactIdl.discriminator),
      amount.toArrayLike(Buffer,'le',8),minOut.toArrayLike(Buffer,'le',8),ix.data.subarray(24)])});
}
function safeMint(mint, allowTransferFee=false) {
  // SPCX has dormant hook, pausable, default-state and confidential-capability
  // extensions. Public transfers are supported while initialized/unpaused and
  // with no active hook. Confidential balances themselves are never used.
  const allowed = new Set([0,3,4,6,10,12,14,16,18,19,20,21,22,23,25,26]);
  if (allowTransferFee) allowed.add(1);
  if (spl.getExtensionTypes(mint.tlvData).some(t => !allowed.has(t)))
    throw Error('unsupported-mint-extension');
  const hook=spl.getTransferHook(mint);
  const state=spl.getDefaultAccountState(mint);
  if ((hook && !hook.programId.equals(web3.PublicKey.default))
      || spl.getPausableConfig(mint)?.paused
      || (state && state.state!==spl.AccountState.Initialized))
    throw Error('unsupported-mint-extension');
  if (!mint.isInitialized) throw Error('uninitialized-mint');
}
function compile(user, blockhash, instructions, tables) {
  const msg = exceptions.at('compile-message',()=>new web3.TransactionMessage({payerKey:user, recentBlockhash:blockhash,
    instructions}).compileToV0Message(tables));
  if (msg.header.numRequiredSignatures !== 1) throw Error('unexpected-signer');
  const tx = new web3.VersionedTransaction(msg);
  const bytes=exceptions.at('serialize-transaction',()=>tx.serialize().length);
  if (bytes > 1232) {const e=Error('transaction-too-large');e.bytes=bytes;throw exceptions.mark(e,'serialize-transaction');}
  return tx;
}

function connectionFor(input) {
  if (!Number.isSafeInteger(input.minSlot) || input.minSlot < 0) throw Error('invalid-slot');
  if (!Array.isArray(input.lookupTables) || input.lookupTables.length > 8) throw Error('invalid-tables');
  const report=publicRpc.reporter();
  const managed=input.rpcTimeoutMs!==undefined||!!input.rpcFallback;
  const connection=new web3.Connection(input.rpc, {
    commitment:input.commitment||'confirmed', disableRetryOnRateLimit:true,
    ...(input.ws?{wsEndpoint:input.ws}:{}),
    fetch:managed?require('./execution-rpc.cjs').executionFetch({primary:input.rpc,fallback:input.rpcFallback,
      timeoutMs:input.rpcTimeoutMs||4000,hedgeMs:input.rpcHedgeMs||0,cooldownDir:input.rpcCooldownDir,report,event:publicRpc.executionReporter()}):publicRpc.rpcFetch(report),
    // Apply the signal slot to SDK account reads as well as our own reads.
    fetchMiddleware: (url, options, next) => {
      const body = JSON.parse(options.body);
      const index = {getAccountInfo:1,getMultipleAccounts:1,getProgramAccounts:1,
                     getLatestBlockhash:0,getEpochInfo:0,simulateTransaction:1}[body.method];
      if (index !== undefined) {
        body.params[index] = {...body.params[index], commitment:input.commitment||'confirmed', minContextSlot:Math.max(input.minSlot,body.params[index]?.minContextSlot||0)};
        options.body = JSON.stringify(body);
      }
      next(url, options);
    }
  });
  const subscriptions=require('./subscription-scheduler.cjs').scheduleSubscriptions(connection,
    {event:publicRpc.executionReporter()});
  publicRpc.watchWebsocket(connection._rpcWebSocket,(method,transport)=>report(method,transport,managed),(method,error)=>{
    subscriptions.failed(method,error);input.onSubscriptionFailure?.();
  });
  connection.stopCacheSubscriptions=()=>{subscriptions.close();connection._rpcWebSocket.close();};
  return connection;
}

async function finish(connection,input,user,ixs,check) {
  check=require('./local-create.cjs').simulationCheck(input,check,safeMint);
  // Adjacent route adapters may request the same idempotent ATA setup. Avoid
  // spending packet space and compute on identical create instructions.
  const created=new Set();
  ixs=ixs.filter(ix=>{
    if(!ix.programId.equals(spl.ASSOCIATED_TOKEN_PROGRAM_ID)||ix.data.length!==1||ix.data[0]!==1)return true;
    const key=ix.keys.map(k=>k.pubkey.toBase58()+':'+k.isSigner+':'+k.isWritable).join(',');
    if(created.has(key))return false;created.add(key);return true;
  });
  const tables = (await exceptions.at('lookup-tables',()=>Promise.all(input.lookupTables.map(async key =>
    (await connection.getAddressLookupTable(new web3.PublicKey(key))).value)))).filter(Boolean);
  if(input.prewarm)return {warmed:true};
  const feeBudget=priorityFee.budget(input);
  const block=await connection.getLatestBlockhash(input.commitment||'confirmed');
  if(input.buySkipSimulation===true&&input.buyCacheOnly===true&&!input.side){
    const units=input.buyComputeUnits;
    if(!Number.isSafeInteger(units)||units<1||units>priorityFee.MAX_UNITS)throw Error('invalid-buy-compute-units');
    const tx=compile(user,block.blockhash,[...priorityFee.prefix(feeBudget,units),...ixs],tables);
    // This is explicitly NOT a simulation attestation. Python validates the
    // configured CU/fee prefix before accepting the live buy-only opt-out.
    return {transaction:exceptions.at('serialize-transaction',()=>Buffer.from(tx.serialize()).toString('base64')),
      lastHeight:block.lastValidBlockHeight,units,...priorityFee.detail(feeBudget,units),simulationSkipped:true};
  }
  let tx=compile(user,block.blockhash,[...priorityFee.prefix(feeBudget,1400000,true),...ixs],tables);
  const simulatedTransaction=exceptions.at('serialize-transaction',()=>Buffer.from(tx.serialize()).toString('base64'));
  const simulated=await exceptions.at('simulateTransaction',()=>connection.simulateTransaction(tx,{sigVerify:false,commitment:input.commitment||'confirmed',minContextSlot:input.minSlot,
    ...(check?.addresses?{accounts:{encoding:'base64',addresses:check.addresses}}:{}),
    ...(check?.innerInstructions?{innerInstructions:true}:{})}));
  if (simulated.value.err || !Number.isSafeInteger(simulated.value.unitsConsumed)
      || simulated.value.unitsConsumed<=0 || simulated.value.unitsConsumed>1400000)
    throw Object.assign(Error('simulation-rejected'),{simulationDetails:require('./simulation-diagnostics.cjs').details(simulated)});
  if(check)exceptions.at('verify-simulation',()=>check.verify(simulated.value.accounts,simulated.value,tx));
  const units=Math.min(1400000,Math.ceil(simulated.value.unitsConsumed*6/5));
  tx=compile(user,block.blockhash,[...priorityFee.prefix(feeBudget,units),...ixs],tables);
  return {transaction:exceptions.at('serialize-transaction',()=>Buffer.from(tx.serialize()).toString('base64')),lastHeight:block.lastValidBlockHeight,units,
    // Python verifies the simulated message against the final unsigned message.
    ...priorityFee.detail(feeBudget,units),
    // Only the validated CU limit/price may differ; all swap/minOut/accounts
    // and the blockhash must match. Missing RPC context uses Python fallback.
    simulation:{version:feeBudget===null?1:2,transaction:simulatedTransaction,slot:simulated.context?.slot,
      commitment:input.commitment||'confirmed',unitsConsumed:simulated.value.unitsConsumed,err:null}};
}

async function buildNative(input,injectedConnection) {
  const user=new web3.PublicKey(input.wallet),mint=new web3.PublicKey(input.mint);
  const tokenProgram=new web3.PublicKey(input.tokenProgram),amount=integer(input.amount);
  if (!new web3.PublicKey(input.quoteMint).equals(spl.NATIVE_MINT)) throw Error('native-only');
  if (![spl.TOKEN_PROGRAM_ID,spl.TOKEN_2022_PROGRAM_ID].some(p=>p.equals(tokenProgram))) throw Error('token-program');
  fraction(input.slippagePercent);
  const connection=injectedConnection || connectionFor(input);
  const targetAta=spl.getAssociatedTokenAddressSync(mint,user,false,tokenProgram);
  const create=require('./create-fast.cjs').hint(input);
  // The SDK emits idempotent ATA creation when accountInfo is null. This is
  // safe even if somebody already created our ATA; no absence is assumed.
  const accounts=await connection.getMultipleAccountsInfo([
    mint,create?new web3.PublicKey(create.pool):pump.bondingCurvePda(mint),pump.GLOBAL_PDA,pump.PUMP_FEE_CONFIG_PDA,...(create?[]:[targetAta])]);
  [tokenProgram,pump.PUMP_PROGRAM_ID,pump.PUMP_PROGRAM_ID,pump.PUMP_FEE_PROGRAM_ID].forEach((owner,i)=>{
    if (!accounts[i] || accounts[i].executable || !accounts[i].owner.equals(owner)) throw Error('account-owner');
  });
  const baseMint=spl.unpackMint(mint,accounts[0],tokenProgram);safeMint(baseMint);
  const curve=pump.PUMP_SDK.decodeBondingCurve(accounts[1]);
  if (curve.complete || !pump.normalizeQuoteMint(curve.quoteMint).equals(spl.NATIVE_MINT))
    throw Error('curve-graduated-or-quote-mismatch');
  const global=pump.PUMP_SDK.decodeGlobal(accounts[2]);
  const feeConfig=pump.PUMP_SDK.decodeFeeConfig(accounts[3]);
  const expected=pump.getBuyTokenAmountFromSolAmount({global,feeConfig,
    mintSupply:new BN(baseMint.supply.toString()),bondingCurve:curve,amount});
  const metrics=require('./pump-risk.cjs').checkFees(input,{global,feeConfig,
    mintSupply:new BN(baseMint.supply.toString()),curve,amount,expected});
  const {minOut}=minimums(amount,expected,input.slippagePercent);
  require('./build-diagnostics.cjs').quote(input,{amount,expected,minOut,curve,supply:baseMint.supply});
  const ixs=await pump.PUMP_SDK.buyInstructions({global,bondingCurveAccountInfo:accounts[1],bondingCurve:curve,
    associatedUserAccountInfo:accounts[4],mint,user,amount:minOut,solAmount:amount,slippage:0,tokenProgram});
  const exactIxs=ixs.map(ix=>ix.programId.equals(pump.PUMP_PROGRAM_ID)?exactNativeInstruction(ix,amount,minOut):ix);
  return {...await finish(connection,input,user,exactIxs),wallet:user.toBase58(),mint:mint.toBase58(),
    targetAta:targetAta.toBase58(),amount:amount.toString(),quotedOut:expected.toString(),minOut:minOut.toString(),
    quoteIn:amount.toString(),quoteOut:amount.toString(),risk:metrics};
}

async function build(input, injectedConnection) {
  const diagnostics=require('./build-diagnostics.cjs');
  diagnostics.init(input);
  try{
    if(input.buyCacheOnly&&injectedConnection?.buyCacheOnly!==true)throw Error('buy-cache-miss');
    const base=injectedConnection||connectionFor(input);
    const connection=require('./local-create.cjs').connection(input,base);
    const result=await buildRoute(input,require('./create-preparation.cjs').prepare(input,connection));
    if(input.buyCacheOnly)result.buyCacheOnly=true;
    if(input.localCreate)result.localCreate=input.localCreate;
    result.buildDiagnostics=diagnostics.snapshot(input);
    return result;
  }catch(error){
    if(input.buyCacheOnly&&['price-cache-miss','blockhash-cache-miss'].includes(error.message))error.message='buy-cache-miss';
    exceptions.capture(input,error);error.buildDiagnostics=diagnostics.snapshot(input);throw error;}
}

async function buildRoute(input, injectedConnection) {
  if(input.side==='sweep')return require('./sweep.cjs').buildSweep(input,
    {connection:injectedConnection||connectionFor(input),safeMint,finish,integer,fraction});
  if(input.side==='sell')return require('./sell.cjs').buildSell(input,
    {connection:injectedConnection||connectionFor(input),safeMint,finish,minimums,integer,fraction});
  if (input.route==='sol_to_pump_curve') return require('./pump-quote.cjs').buildPumpQuote(input,
    {connection:injectedConnection || connectionFor(input),safeMint,finish,minimums,integer,fraction,exactQuoteInstruction});
  if (['sol_to_stonk_curve','stonk_native_curve'].includes(input.route)) return require('./stonk.cjs').buildStonk(input,
    {connection:injectedConnection || connectionFor(input),safeMint,finish,minimums,integer,fraction});
  if (input.route==='pump_native_curve') return buildNative(input,injectedConnection);
  if (input.route && input.route!=='meteora_dlmm_to_pump_curve') throw Error('unknown-route');
  const user = new web3.PublicKey(input.wallet), mint = new web3.PublicKey(input.mint);
  const quoteMint = new web3.PublicKey(input.quoteMint), poolKey = new web3.PublicKey(input.pool);
  const tokenProgram = new web3.PublicKey(input.tokenProgram), quoteProgram = new web3.PublicKey(input.quoteProgram);
  if (quoteMint.equals(spl.NATIVE_MINT) || quoteMint.equals(web3.PublicKey.default)) throw Error('non-native-only');
  const amount = integer(input.amount);
  fraction(input.slippagePercent);
  const connection=injectedConnection || connectionFor(input);
  const accounts = await connection.getMultipleAccountsInfo([
    mint,quoteMint,poolKey,pump.bondingCurvePda(mint),pump.GLOBAL_PDA,pump.PUMP_FEE_CONFIG_PDA]);
  const owners=[tokenProgram,quoteProgram,DLMM_ID,pump.PUMP_PROGRAM_ID,pump.PUMP_PROGRAM_ID,pump.PUMP_FEE_PROGRAM_ID];
  accounts.forEach((a,i) => {
    if (!a || a.executable || !a.owner.equals(owners[i])) throw Error('account-owner');
  });
  for (const program of [tokenProgram,quoteProgram])
    if (![spl.TOKEN_PROGRAM_ID,spl.TOKEN_2022_PROGRAM_ID].some(p=>p.equals(program))) throw Error('token-program');
  const baseMint = spl.unpackMint(mint,accounts[0],tokenProgram);
  const quoteMintInfo = spl.unpackMint(quoteMint,accounts[1],quoteProgram);
  safeMint(baseMint); safeMint(quoteMintInfo);
  const curve = pump.PUMP_SDK.decodeBondingCurve(accounts[3]);
  if (curve.complete || !curve.quoteMint.equals(quoteMint)) throw Error('curve-graduated-or-quote-mismatch');
  const global = pump.PUMP_SDK.decodeGlobal(accounts[4]);
  const feeConfig = pump.PUMP_SDK.decodeFeeConfig(accounts[5]);
  const pair = await DLMM.create(connection,poolKey);
  const swapForY = pair.lbPair.tokenXMint.equals(spl.NATIVE_MINT);
  if (!(swapForY ? pair.lbPair.tokenYMint : pair.lbPair.tokenXMint).equals(quoteMint)
      || !(swapForY ? pair.lbPair.tokenXMint : pair.lbPair.tokenYMint).equals(spl.NATIVE_MINT))
    throw Error('dlmm-quote-mismatch');
  const nativeReserve = swapForY ? pair.tokenX : pair.tokenY;
  const quoteReserve = swapForY ? pair.tokenY : pair.tokenX;
  if (!nativeReserve.owner.equals(spl.TOKEN_PROGRAM_ID) || !quoteReserve.owner.equals(quoteProgram)) throw Error('dlmm-token-program');
  if (nativeReserve.amount < BigInt(input.minLiquidity)) throw Error('insufficient-sol-liquidity');
  const bins = await pair.getBinArrayForSwap(swapForY);
  const quote = pair.swapQuote(amount,swapForY,new BN(0),bins,false);
  if (!quote.consumedInAmount.eq(amount)) throw Error('partial-swap');
  const pumpQuote = q => pump.getBuyTokenAmountFromSolAmount({global,feeConfig,
    mintSupply:new BN(baseMint.supply.toString()),bondingCurve:curve,amount:q});
  const expected = pumpQuote(quote.outAmount);
  const df=require('./local-routes.cjs').dlmmRisk(quote);
  const pf=pump.computeFeesBps({global,feeConfig,mintSupply:new BN(baseMint.supply.toString()),
    virtualQuoteReserves:curve.virtualQuoteReserves,virtualTokenReserves:curve.virtualTokenReserves,
    quoteMint:curve.quoteMint,creatorFeeBps:curve.creatorFeeBps});
  const bps=BigInt(pf.protocolFeeBps.add(curve.creator.equals(web3.PublicKey.default)?new BN(0):pf.creatorFeeBps).toString());
  const quoteAmount=BigInt(quote.outAmount.toString()),effective=(quoteAmount-1n)*10000n/(10000n+bps);
  const ideal=effective*BigInt(curve.virtualTokenReserves.toString())/BigInt(curve.virtualQuoteReserves.toString());
  const metrics=risk.check(input,[df.fee,risk.ppm(quoteAmount-effective,quoteAmount)],
    [df.impact,risk.impact(expected.toString(),ideal)],[df.fee,bps*100n]);
  const {quoteIn,minOut} = minimums(quote.outAmount,expected,input.slippagePercent);
  if (pumpQuote(quoteIn).lt(minOut)) throw Error('rounding-exhausts-slippage');
  const nativeAta = spl.getAssociatedTokenAddressSync(spl.NATIVE_MINT,user);
  const quoteAta = spl.getAssociatedTokenAddressSync(quoteMint,user,false,quoteProgram);
  const targetAta = spl.getAssociatedTokenAddressSync(mint,user,false,tokenProgram);
  const [nativeExisting,targetExisting] = await connection.getMultipleAccountsInfo([nativeAta,targetAta]);
  const ixs = [
    spl.createAssociatedTokenAccountIdempotentInstruction(user,nativeAta,user,spl.NATIVE_MINT),
    spl.createAssociatedTokenAccountIdempotentInstruction(user,quoteAta,user,quoteMint,quoteProgram),
    web3.SystemProgram.transfer({fromPubkey:user,toPubkey:nativeAta,lamports:BigInt(amount.toString())}),
    spl.createSyncNativeInstruction(nativeAta),
  ];
  // Direct SDK instruction construction avoids a separate simulation of the
  // first hop and lets us simulate the actual atomic transaction once.
  ixs.push(await pair.program.methods.swap2(amount,quoteIn,{slices:[]}).accountsPartial({
    lbPair:poolKey,reserveX:pair.lbPair.reserveX,reserveY:pair.lbPair.reserveY,
    tokenXMint:pair.lbPair.tokenXMint,tokenYMint:pair.lbPair.tokenYMint,
    tokenXProgram:pair.tokenX.owner,tokenYProgram:pair.tokenY.owner,
    user,userTokenIn:nativeAta,userTokenOut:quoteAta,
    binArrayBitmapExtension:pair.binArrayBitmapExtension?.publicKey || null,
    oracle:pair.lbPair.oracle,hostFeeIn:null,memoProgram:MEMO,
  }).remainingAccounts(quote.binArraysPubkey.map(pubkey=>({pubkey,isSigner:false,isWritable:true}))).instruction());
  const pumpIxs = await pump.PUMP_SDK.buyV2Instructions({global,
    bondingCurveAccountInfo:accounts[3],bondingCurve:curve,associatedUserAccountInfo:targetExisting,
    mint,user,amount:minOut,quoteAmount:quoteIn,slippage:0,tokenProgram,quoteTokenProgram:quoteProgram});
  ixs.push(...pumpIxs.map(ix=>ix.programId.equals(pump.PUMP_PROGRAM_ID)
    ? exactQuoteInstruction(ix,quoteIn,minOut) : ix));
  // Preserve a pre-existing wrapped SOL account and its balance.
  if (!nativeExisting) ixs.push(spl.createCloseAccountInstruction(nativeAta,user,user));
  return {...await finish(connection,input,user,ixs),
    wallet:user.toBase58(),mint:mint.toBase58(),targetAta:targetAta.toBase58(),
    amount:amount.toString(),quotedOut:expected.toString(),minOut:minOut.toString(),
    quoteIn:quoteIn.toString(),quoteOut:quote.outAmount.toString(),risk:metrics};
}
module.exports = {build,finish,integer,fraction,minimums,exactQuoteInstruction,exactNativeInstruction,safeMint,compile,connectionFor,REASONS};
if (require.main === module) {
  let input='';
  process.stdin.setEncoding('utf8');
  process.stdin.on('data',chunk=>{input+=chunk;if(input.length>100000)process.exit(1);});
  process.stdin.on('end',async()=>{
    try {const request=JSON.parse(input);
      process.stdout.write(JSON.stringify(await publicRpc.withReporter(
      event=>process.stderr.write(JSON.stringify(event)+'\n'),
      ()=>require('./catchup-budget.cjs').withCatchupBudget(request,()=>build(request)))));}
    catch (error) {process.stdout.write(JSON.stringify({error:REASONS.has(error.message)
      ? error.message : 'sdk-or-rpc-failed',
      ...(error.rpcDetails?{rpcDetails:error.rpcDetails}:{}),
      ...(error.simulationDetails?{simulationDetails:error.simulationDetails}:{}),
      ...(error.buildDiagnostics?{buildDiagnostics:error.buildDiagnostics}:{}),
      ...risk.feeDetails(error),
      ...(error.message==='jupiter-rate-limited'?{retryAfter:error.retryAfter}:{})}));process.exitCode=1;}
  });
}
