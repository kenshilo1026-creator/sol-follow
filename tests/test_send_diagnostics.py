import asyncio
import json
import time
import pytest
from chain_common.rpc import Rpc, RpcError, Priority
from chain_common.send_diagnostics import failure
from trade_execution.rpc import ExecutionRpc
from tests.test_execution_rpc import Client, signed_request


@pytest.mark.parametrize('exc,expected',[
    (RpcError('HTTP-429'), {'reason':'execution-rate-limited','http_status':429}),
    (RpcError('HTTP-403'), {'reason':'execution-http-unavailable','http_status':403}),
    (RpcError('sendTransaction:RPC--32016',details={'context_slot':10}),
     {'reason':'execution-context-behind','rpc_code':-32016,'context_slot':10}),
    (RpcError('endpoint-cooling',details={'cooldown_remaining_ms':900}),
     {'reason':'execution-endpoint-cooling','cooldown_remaining_ms':900}),
    (RpcError('sendTransaction:TimeoutError'), {'reason':'execution-timeout'}),
    (RpcError('https://rpc.example/SECRET token body'), {'reason':'execution-rpc-unavailable'}),
])
def test_safe_failure_fields(exc,expected):
    assert failure(exc)==expected
    assert 'SECRET' not in json.dumps(failure(exc))


def test_send_failures_survive_bounded_audit():
    from features.audit.detail import encode
    attempts=[dict(provider='fallback',outcome='unavailable',reason='execution-endpoint-cooling',
                   cooldown_remaining_ms=1000,cooldown_scope='endpoint'),
              dict(provider='primary',outcome='accepted')]
    detail=json.loads(encode({'order':'id','send_diagnostics':{'winner':'primary','mode':'parallel','attempts':attempts},
                              'build_diagnostics':{'reads':['x'*1000]*100}}))
    assert detail['send_diagnostics']['attempts']==attempts


@pytest.mark.asyncio
async def test_cooling_prevents_io_and_exposes_remaining_time():
    rpc=Rpc(None,'private-url',Priority({'private-url':time.monotonic()+5}))
    with pytest.raises(RpcError) as caught:await rpc.call('sendTransaction',[])
    detail=failure(caught.value)
    assert 0<detail['cooldown_remaining_ms']<=5000
    assert rpc.calls==0


@pytest.mark.asyncio
async def test_parallel_fallback_failure_and_recovery(config,store):
    raw,sig,*_=await signed_request(config,store)
    class Primary(Client):
        async def call(self,method,params):
            if method=='sendTransaction':await asyncio.sleep(.01)
            return await super().call(method,params)
    fallback=Client(RpcError('endpoint-cooling',details={'cooldown_remaining_ms':100}))
    rpc=ExecutionRpc(Primary(sig),fallback,send_parallel=True)
    evidence={};params=[raw,{'encoding':'base64','minContextSlot':99}]
    assert await rpc.send_transaction(params,evidence)==sig
    second=evidence['attempts'][1]
    assert second['reason']=='execution-endpoint-cooling' and second['required_slot']==99
    fallback.result=sig
    recovered={}
    assert await rpc.send_transaction(params,recovered)==sig
    assert recovered['winner']=='fallback'
    assert rpc.snapshot()['send_health']['fallback']['outcome']=='accepted'
    assert all(p[1][0]==raw for p in fallback.calls if p[0]=='sendTransaction')


@pytest.mark.asyncio
async def test_winner_is_first_completion_when_both_ready(config,store,monkeypatch):
    raw,sig,*_=await signed_request(config,store)
    class Primary(Client):
        async def call(self,method,params):
            if method=='sendTransaction':await asyncio.sleep(.005)
            return await super().call(method,params)
    original=asyncio.wait
    async def wait_all(tasks,**kw):return await original(tasks,return_when=asyncio.ALL_COMPLETED)
    monkeypatch.setattr(asyncio,'wait',wait_all)
    evidence={}
    await ExecutionRpc(Primary(sig),Client(sig),send_parallel=True).send_transaction([raw,{'encoding':'base64'}],evidence)
    assert evidence['winner']=='fallback'
    assert {r['outcome'] for r in evidence['attempts']}=={'accepted'}
