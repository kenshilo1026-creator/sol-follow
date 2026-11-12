import json
from dataclasses import replace
from copy import deepcopy
import pytest
from solders.keypair import Keypair
from chain_common.rpc import Priority
from features.notifications.chain_failures import PUMP, finalized_failure
from share_common.notify import telegram_message
from tests.helpers import Notices, address
from tests.test_pump_buy import setup_order, RPC
from trade_execution.executor import Executor


def receipt(signature):
    return {'slot': 468479199, 'transaction': {'signatures': [signature]}, 'meta': {
        'err': {'InstructionError': [3, {'Custom': 6042}]}, 'computeUnitsConsumed': 72480,
        'logMessages': [
            'Program log: https://rpc.invalid/secret',
            'Program log: AnchorError thrown in programs/pump/src/buy.rs:143. Error Code: BuySlippageBelowMinTokensOut. Error Number: 6042. Error Message: hidden.',
            f'Program {PUMP} failed: custom program error: 0x179a']}}


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['slippage', 'other-program', 'other-code', 'missing', 'exception', 'wrong-signature', 'wrong-slot', 'wrong-error', 'no-logs'])
async def test_receipt_classification_is_specific_and_safe(variant):
    raw = receipt('signature')
    status = {'slot': raw['slot'], 'err': deepcopy(raw['meta']['err'])}
    if variant == 'other-program': raw['meta']['logMessages'][-1] = f'Program {address()} failed: custom program error: 0x179a'
    if variant == 'other-code':
        raw['meta']['err'] = status['err'] = {'InstructionError': [3, {'Custom': 6005}]}
    if variant == 'wrong-signature': raw['transaction']['signatures'][0] = 'different'
    if variant == 'wrong-slot': raw['slot'] += 1
    if variant == 'wrong-error': raw['meta']['err'] = None
    if variant == 'no-logs': raw['meta']['logMessages'] = None
    class Reader:
        async def transaction(self, signature, commitment):
            assert signature == 'signature' and commitment == 'finalized'
            if variant == 'exception': raise TimeoutError('https://rpc.invalid/secret')
            return None if variant == 'missing' else raw
    failure = await finalized_failure(Reader(), 'signature', status)
    assert (failure['reason'] == 'buy-slippage-exceeded') == (variant == 'slippage')
    assert failure['chain_details']['custom_code'] == (6005 if variant == 'other-code' else 6042)
    assert 'secret' not in json.dumps(failure)
    text = telegram_message('buy failed on chain', dict(failure, mode='live', mint=address(), signature='signature', order='order'))
    assert ('超過滑點，買入失敗' in text) == (variant == 'slippage')
    if variant == 'slippage': assert '6042' in text and '網路交易費' in text


@pytest.mark.asyncio
async def test_finalized_slippage_fails_once_without_retry_or_position(config, store):
    key = Keypair()
    cfg, route, oid, builder = setup_order(replace(config, dry_run=False, wallet_keypair=key), store, key)
    notices = Notices()
    engine = Executor(cfg, store, RPC(store, oid), notices, Priority(), builder)
    await engine.buy(oid, route)
    signature = store.order(oid)['signature']
    raw = receipt(signature)
    class Reader:
        reads = 0
        async def call(self, method, params):
            assert method == 'getSignatureStatuses'
            return {'value': [{'confirmationStatus': 'finalized', 'slot': raw['slot'], 'err': raw['meta']['err']}]}
        async def transaction(self, sig, commitment):
            self.reads += 1
            assert sig == signature
            return raw
    reader = Reader()
    engine.reconcile_rpc = reader
    await engine.reconcile_once()
    await engine.reconcile_once()
    await engine.buy(oid, route)
    assert reader.reads == 1
    assert store.order(oid)['state'] == 'failed'
    assert store.order(oid)['reason'] == 'buy-slippage-exceeded'
    assert store.order(oid)['signature'] == signature
    assert not store.rows('trading', 'SELECT * FROM positions')
    alerts = [args[1] for args, _ in notices.items if args[0] == 'buy failed on chain']
    assert len(alerts) == 1
    assert alerts[0]['chain_details']['custom_code'] == 6042
    assert alerts[0]['chain_details']['instruction_index'] == 3
