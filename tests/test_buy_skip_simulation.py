"""No-network regression coverage for explicit live cache-only simulation opt-out."""
import base64
from dataclasses import replace
import json
import subprocess
import pytest
from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.signature import Signature
from solders.system_program import transfer, TransferParams
from solders.transaction import VersionedTransaction
from chain_common.rpc import Priority
from share_common.config import load
from trade_execution.builder import payload_for
from trade_execution.executor import Executor
from trade_execution.simulation import valid_skip
from tests.helpers import Notices
from tests.test_pump_buy import setup_order, RPC


def test_skip_configuration_and_dry_run_payload(config):
    assert config.buy_skip_simulation is True and config.buy_compute_units==1400000
    assert payload_for(config,{},'wallet')['buySkipSimulation'] is False
    assert payload_for(replace(config,dry_run=False),{},'wallet')['buySkipSimulation'] is True
    assert payload_for(replace(config,dry_run=False,buy_skip_simulation=False),{'buySkipSimulation':True},'wallet')['buySkipSimulation'] is False
    assert load(env={'DRY_RUN':'true','SOL_BUY_SKIP_SIMULATION':'false','SOL_BUY_COMPUTE_UNITS':'400000'}).buy_compute_units==400000
    for value in ['0','1400001','1.5','nan']:
        with pytest.raises(ValueError):load(env={'DRY_RUN':'true','SOL_BUY_COMPUTE_UNITS':value})


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation',[None,'disabled','dry','missing-cache','units','price','fee','signed','false','extra-budget'])
async def test_live_skip_sends_once_without_simulation_and_rejects_bad_plan(config,store,mutation):
    key=Keypair()
    cfg,route,oid,original=setup_order(replace(config,dry_run=False,wallet_keypair=key),store,key)
    result=await original()
    units=cfg.buy_compute_units;price=cfg.priority_fee_lamports*10**6//units
    ixs=[set_compute_unit_limit(units),set_compute_unit_price(price+(1 if mutation=='price' else 0)),
         transfer(TransferParams(from_pubkey=key.pubkey(),to_pubkey=Keypair().pubkey(),lamports=cfg.buy_amount))]
    if mutation=='extra-budget':ixs.append(set_compute_unit_limit(1))
    msg=MessageV0.try_compile(key.pubkey(),ixs,[],Hash.default())
    tx=VersionedTransaction(msg,[key]) if mutation=='signed' else VersionedTransaction.populate(msg,[Signature.default()])
    result.update(transaction=base64.b64encode(bytes(tx)).decode(),units=units,buyCacheOnly=True,simulationSkipped=True,
        priorityFee={'budgetLamports':str(cfg.priority_fee_lamports),'microLamports':str(price),
                     'chargedLamports':str((price*units+10**6-1)//10**6)})
    if mutation=='disabled':cfg=replace(cfg,buy_skip_simulation=False)
    elif mutation=='dry':
        cfg=replace(cfg,dry_run=True)
        with store.db('trading') as db:db.execute("UPDATE orders SET mode='dry' WHERE id=?",(oid,))
    elif mutation=='missing-cache':result.pop('buyCacheOnly')
    elif mutation=='units':result['units']=400000
    elif mutation=='fee':result['priorityFee']['budgetLamports']='999999'
    elif mutation=='false':result['simulationSkipped']=False
    async def build(*args):return result
    class Public(RPC):
        async def call(self,method,params):
            assert method=='sendTransaction'
            assert params[1]['skipPreflight'] is True
            assert params[1]['minContextSlot']==route.trade.slot
            return await super().call(method,params)
    rpc=Public(store,oid)
    engine=Executor(cfg,store,rpc,Notices(),Priority(),build)
    await engine.buy(oid,route)
    if mutation is None:
        assert rpc.calls==['sendTransaction'] and store.order(oid)['state']=='submitted'
        await engine.buy(oid,route)
        assert rpc.calls==['sendTransaction']
        detail=json.loads(store.rows('audit',"SELECT detail FROM decisions WHERE stage='execution'")[0]['detail'])
        assert detail['simulation_source']=='skipped-cache-only-buy'
        assert 'simulated_ms' not in detail['timing_ms'] and 'simulation_skipped_ms' in detail['timing_ms']
    else:
        assert not rpc.calls and store.order(oid)['state']=='failed'
        assert store.order(oid)['signature'] is None
        assert store.order(oid)['reason']=='invalid-simulation-skip'


def test_real_node_skip_packet_validated_by_python(config):
    program=r"""
const web3=require('@solana/web3.js');
const {finish}=require('./trade_execution/sdk/build.cjs');
(async()=>{
  const user=web3.Keypair.generate().publicKey;
  const conn={getLatestBlockhash:async()=>({blockhash:web3.PublicKey.default.toBase58(),lastValidBlockHeight:300}),
    simulateTransaction:async()=>{throw Error('unexpected simulation');}};
  const ix=web3.SystemProgram.transfer({fromPubkey:user,toPubkey:web3.Keypair.generate().publicKey,lamports:1000});
  process.stdout.write(JSON.stringify({...await finish(conn,{lookupTables:[],minSlot:100,buyCacheOnly:true,
    buySkipSimulation:true,buyComputeUnits:1400000,priorityFeeLamports:'200000'},user,[ix]),buyCacheOnly:true}));
})().catch(()=>{process.exitCode=1;});
"""
    output=subprocess.run(['node','-e',program],cwd=config.root,check=True,capture_output=True,text=True,timeout=30)
    result=json.loads(output.stdout)
    tx=VersionedTransaction.from_bytes(base64.b64decode(result['transaction']))
    assert valid_skip(result,tx,units=1400000,priority_fee_lamports=200000)
    assert result['simulationSkipped'] is True and 'simulation' not in result
