from dataclasses import replace
import pytest
from chain_common.rpc import RpcError
from features.funding.rpc import FundingRpc
from features.runtime.execution_policy import reserve_public_send
from tests.test_execution_rpc import Client


def receipt():
    return {'slot':1,'meta':{'err':None},'transaction':{'signatures':['source'],'message':{'accountKeys':['wallet']}}}


def test_only_reserve_when_two_send_endpoints_and_distinct_receipt_provider(config):
    cfg=replace(config,alchemy_key='fixture',rpc='https://public.example',
                execution_http='https://solana-mainnet.g.alchemy.com/v2/fixture',
                execution_fallback_http='https://public.example')
    assert reserve_public_send(cfg)
    assert not reserve_public_send(replace(cfg,alchemy_key=''))
    assert not reserve_public_send(replace(cfg,execution_fallback_http=cfg.execution_http))
    assert not reserve_public_send(replace(cfg,execution_fallback_http='https://dedicated.example'))


@pytest.mark.asyncio
@pytest.mark.parametrize('value',[receipt(),None,RpcError('HTTP-429')])
async def test_bulk_receipts_never_consume_reserved_public_send_endpoint(value):
    public,alchemy=Client(receipt()),Client(value)
    rpc=FundingRpc(public,alchemy,public_receipts=False)
    if isinstance(value,dict):assert await rpc.transaction('source')==receipt()
    else:
        with pytest.raises(RpcError,match='funding-rpc-unavailable'):await rpc.transaction('source')
    assert not public.calls
    assert rpc.snapshot()['public_receipts'] is False


@pytest.mark.asyncio
async def test_non_receipt_reads_and_public_only_installations_keep_fallback():
    public=Client([])
    rpc=FundingRpc(public,Client(RpcError('HTTP-429')),public_receipts=False)
    assert await rpc.call('getSignaturesForAddress',['wallet',{}])==[]
    assert len(public.calls)==1
    public=Client(receipt())
    rpc=FundingRpc(public,public_receipts=False)
    assert await rpc.transaction('source')==receipt()
    assert rpc.snapshot()['public_receipts'] is True
