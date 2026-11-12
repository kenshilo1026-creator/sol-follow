from dataclasses import replace
import json
import time
import pytest
from chain_common.endpoint_cooldown import EndpointCooldowns
from chain_common.rpc import RpcError
from features.audit.execution_probe import probe
from trade_execution.rpc import MAINNET


@pytest.mark.asyncio
async def test_probe_respects_shared_cooldown_and_never_sends(config,monkeypatch):
    cfg=replace(config,execution_http='https://one.example/SECRET',execution_fallback_http='https://two.example/SECRET')
    folder=EndpointCooldowns(cfg.data/'rpc-cooldowns').folder(cfg.execution_fallback_url)
    folder.mkdir(parents=True)
    marker=folder/(str(int(time.time()*1000+30000))+'.limit');marker.touch()
    calls=[]
    async def call(self,method,params):
        assert method in ('getGenesisHash','getSlot')
        calls.append((self.url,method))
        if self.priority.cooldown.get(self.url,0)>time.monotonic()+1:
            raise RpcError('endpoint-cooling',details={'cooldown_remaining_ms':29000})
        return MAINNET if method=='getGenesisHash' else 123
    monkeypatch.setattr('features.audit.execution_probe.Rpc.call',call)
    result=await probe(cfg)
    assert result['providers'][0]['outcome']=='read-probe-ok'
    assert result['providers'][1]['reason']=='execution-endpoint-cooling'
    assert marker.exists()
    assert 'SECRET' not in json.dumps(result)


@pytest.mark.asyncio
async def test_probe_wrong_chain_never_calls_slot(config,monkeypatch):
    cfg=replace(config,execution_http='https://one.example',execution_fallback_http='https://two.example')
    async def call(self,method,params):
        assert method=='getGenesisHash'
        return 'wrong-chain'
    monkeypatch.setattr('features.audit.execution_probe.Rpc.call',call)
    result=await probe(cfg)
    assert all(p['reason']=='execution-wrong-chain' for p in result['providers'])
