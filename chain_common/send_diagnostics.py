"""Allowlisted send failures; never expose provider text, request bytes or URLs."""
import asyncio
import re


def failure(exc):
    value = str(exc)
    result = {'reason': 'execution-rpc-unavailable'}
    names = {'endpoint-cooling': 'execution-endpoint-cooling',
             'execution-provider-wrong-chain': 'execution-wrong-chain',
             'execution-genesis-unavailable': 'execution-genesis-unavailable',
             'RPC-missing-result': 'execution-result-unavailable'}
    if value in names: result['reason'] = names[value]
    http = re.fullmatch(r'HTTP-([1-5][0-9]{2})', value)
    rpc = re.fullmatch(r'[A-Za-z]+:RPC-(-?[0-9]{1,10})', value)
    if http:
        code = int(http[1]); result['http_status'] = code
        result['reason'] = 'execution-rate-limited' if code == 429 else 'execution-http-unavailable'
    if rpc:
        code = int(rpc[1])
        if -2**31 <= code < 2**31: result['rpc_code'] = code
        result['reason'] = {-32016: 'execution-context-behind', 429: 'execution-rate-limited',
                            -32005: 'execution-node-unhealthy'}.get(code, 'execution-rpc-unavailable')
    if isinstance(exc, asyncio.TimeoutError) or re.fullmatch(r'[A-Za-z]+:(TimeoutError|ConnectionTimeoutError|SocketTimeoutError)', value):
        result['reason'] = 'execution-timeout'
    elif re.fullmatch(r'[A-Za-z]+:(ClientConnectorError|ClientConnectionError|ServerDisconnectedError|ClientOSError|ClientPayloadError)', value):
        result['reason'] = 'execution-network-failed'
    details = getattr(exc, 'details', {})
    if isinstance(details, dict):
        if details.get('rate_limited') is True:result['reason']='execution-rate-limited'
        if details.get('cooldown_scope') in ('endpoint','client','router'):
            result['cooldown_scope']=details['cooldown_scope']
        for key in ('context_slot', 'cooldown_remaining_ms'):
            n = details.get(key)
            if type(n) is int and 0 <= n <= 2**53-1: result[key] = n
    return result
