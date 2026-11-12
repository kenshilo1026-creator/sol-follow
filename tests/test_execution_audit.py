import json
import time
from dataclasses import replace
import pytest
from chain_common.rpc import RpcError
from features.audit.execution_audit import report,resolve,summarize
from features.audit.writer import record
from tests.helpers import address


def test_receipt_and_source_ordering_preserved_without_rpc(config,store):
    from tests.test_pump_buy import setup_order,sample
    from features.notifications.buy_success import context
    from chain_common.transaction import Tx
    _,route,oid,_=setup_order(config,store)
    with store.db('trading') as c:
        c.execute('INSERT INTO order_routes VALUES (?,?)',(oid,json.dumps({'createHint':{'transactionIndex':7}})))
    raw=sample();raw['transactionIndex']=9
    row=store.order(oid);row['signature']='buy'
    detail=context(store,row,Tx(raw),route.trade.wallet,1)
    assert detail['transaction_index']==9 and detail['source_transaction_index']==7


def test_readonly_report_retains_attempts_and_unknowns(config,store):
    cfg=replace(config,dry_run=False)
    oid=store.reserve(cfg,address(),address(),1,sources=[{'wallet':address(),'signature':'source','slot':10}])
    store.update_order(oid,signature='buy',state='submitted',raw='SECRET_SIGNED_BYTES')
    now=time.time()
    record(store,'feed','observed','received',signature='source',detail={'phase':'received','received_at':now})
    record(store,'execution','submitted','submitted',event=oid,detail={'order':oid,'submit_started_at':now+.073,
        'submit_ack_at':now+.17,'send_diagnostics':{'mode':'parallel','winner':'primary',
        'attempts':[{'provider':'fallback','reason':'execution-endpoint-cooling','cooldown_remaining_ms':1000}]}})
    result=report(config.data)
    assert len(result['orders'])==1
    row=result['orders'][0]
    assert row['receive_to_send_ms']==73 and row['winner']=='primary'
    assert row['slot_delta'] is None and row['buy_index'] is None
    assert row['attempts'][0]['cooldown_remaining_ms']==1000
    assert 'SECRET' not in json.dumps(result)
    assert store.order(oid)['state']=='submitted'


@pytest.mark.asyncio
async def test_resolve_deduplicates_blocks_and_reports_same_slot_order():
    items=[dict(signature='buy1',source_signature='src',source_slot=10,buy_slot=10),
           dict(signature='buy2',source_signature='src',source_slot=10,buy_slot=None)]
    class Rpc:
        def __init__(self):self.blocks=[]
        async def call(self,method,params):
            if method=='getSignatureStatuses':return {'value':[{'slot':11,'confirmationStatus':'finalized','err':None}]}
            self.blocks.append(params[0])
            return {'signatures':['src','other','buy1'] if params[0]==10 else ['buy2']}
    rpc=Rpc();result=await resolve(summarize(items),rpc)
    assert rpc.blocks==[10,11]
    assert items[0]['same_slot_index_delta']==2
    assert items[1]['slot_delta']==1 and items[1]['same_slot_index_delta'] is None
    assert result['summary']['slot_delta']['samples']==2


@pytest.mark.asyncio
async def test_resolve_does_not_invent_order_when_rpc_fails():
    class Rpc:
        async def call(self,*args):raise RpcError('HTTP-429')
    result=await resolve(summarize([dict(signature='buy',source_signature='src',source_slot=10,buy_slot=None)]),Rpc())
    assert result['orders'][0]['slot_delta'] is None
    assert all(r['reason']=='execution-rate-limited' for r in result['lookup_failures'])
