"""Bounded receipt enrichment after a buy has already failed on chain."""
import asyncio
from chain_common.simulation_diagnostics import from_response, sanitize

PUMP = '6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P'


def buy_slippage(detail):
    evidence = sanitize(detail)
    return (evidence.get('reason') == 'transaction-error'
            and evidence.get('failed_program') == PUMP
            and evidence.get('custom_code') == 6042
            and evidence.get('anchor_number') == 6042
            and evidence.get('anchor_code') == 'BuySlippageBelowMinTokensOut')


async def finalized_failure(rpc, signature, status):
    evidence = from_response({'context': {'slot': status.get('slot')},
                              'value': {'err': status['err']}})
    receipt_state = 'unavailable'
    ordering = {}
    try:
        raw = await asyncio.wait_for(rpc.transaction(signature, commitment='finalized'), timeout=2)
        if (isinstance(raw, dict)
                and raw['transaction']['signatures'][0] == signature
                and raw['meta']['err'] == status['err']
                and (status.get('slot') is None or raw['slot'] == status['slot'])):
            meta = raw['meta']
            evidence = from_response({'context': {'slot': raw.get('slot')}, 'value': {
                'err': meta['err'], 'logs': meta.get('logMessages'),
                'unitsConsumed': meta.get('computeUnitsConsumed')}})
            receipt_state = 'verified'
            index=raw.get('transactionIndex')
            if type(index) is int and 0<=index<=2**31-1:ordering['transaction_index']=index
    except Exception:
        # Keep the proven failure and safe status fields even if receipt lookup fails.
        # CancelledError propagates; raw provider exceptions must never enter alerts.
        pass
    return {'reason': 'buy-slippage-exceeded' if buy_slippage(evidence) else 'finalized-transaction-error',
            'chain_details': evidence, 'receipt_state': receipt_state, **ordering}
