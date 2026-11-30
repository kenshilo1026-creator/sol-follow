"""Bounded read-only blockhash ageing probe; no signing or broadcasting."""
import argparse
import asyncio
import json
import time
from urllib.parse import urlsplit

import aiohttp

from chain_common.endpoint_cooldown import EndpointCooldowns


async def probe(config, max_age=120):
    endpoints = ([config.blockhash_rpc_http] if config.blockhash_rpc_http else
                 list(dict.fromkeys(filter(None, (
                     config.execution_rpc_url, config.execution_fallback_url)))))
    cooldowns = EndpointCooldowns(config.data / 'rpc-cooldowns')
    disabled = set()
    reports = []

    def emit(row):
        print(json.dumps(row, ensure_ascii=False), flush=True)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        async def call(url, method, params):
            if url in disabled:
                return None
            stamps = [int(p.stem) for p in cooldowns.folder(url).glob('*.limit') if p.stem.isdecimal()]
            if max(stamps, default=0) > time.time() * 1000:
                disabled.add(url)
                emit({'host': urlsplit(url).hostname, 'method': method, 'error': 'endpoint-cooling'})
                return None
            try:
                async with session.post(url, json={'jsonrpc': '2.0', 'id': 1,
                                                   'method': method, 'params': params}) as response:
                    if response.status != 200:
                        disabled.add(url)
                        emit({'host': urlsplit(url).hostname, 'method': method, 'http_status': response.status})
                        return None
                    body = await response.json()
                    if 'error' in body:
                        disabled.add(url)
                        emit({'host': urlsplit(url).hostname, 'method': method,
                              'rpc_code': body['error'].get('code')})
                        return None
                    return body.get('result')
            except Exception as exc:
                disabled.add(url)
                emit({'host': urlsplit(url).hostname, 'method': method, 'error_type': type(exc).__name__})
                return None

        # Each endpoint ages its own confirmed hash. Never print URLs or raw errors.
        for url in endpoints:
            genesis = await call(url, 'getGenesisHash', [])
            if genesis != '5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d':
                disabled.add(url)
                continue
            snapshot = await call(url, 'getLatestBlockhash', [{'commitment': 'confirmed'}])
            if snapshot:
                reports.append({'url': url, 'snapshot': snapshot, 'start': time.monotonic(),
                                'last_valid_s': None, 'first_invalid_s': None})
        emit({'event': 'started', 'providers': len(reports), 'max_age_s': max_age,
              'cache_ttl_ms': config.blockhash_cache_ttl_ms, 'refresh_ms': config.blockhash_refresh_ms,
              'note': 'Policy estimate uses confirmed RPC context; live processed head may be ahead. No send/landing test.'})
        for target in sorted(set([n for n in (1, 3, 5, 10, 20, 30, 45, 60, 90, 120) if n <= max_age] + [max_age])):
            for report in reports:
                url = report['url']
                if url in disabled or report['first_invalid_s'] is not None:
                    continue
                await asyncio.sleep(max(0, report['start'] + target - time.monotonic()))
                snapshot = report['snapshot']
                valid = await call(url, 'isBlockhashValid', [snapshot['value']['blockhash'], {'commitment': 'confirmed'}])
                height = await call(url, 'getBlockHeight', [{'commitment': 'confirmed'}])
                age = time.monotonic() - report['start']
                if not isinstance(valid, dict) or type(valid.get('value')) is not bool:
                    continue
                slot_gap = valid['context']['slot'] - snapshot['context']['slot']
                if valid['value']:
                    report['last_valid_s'] = round(age, 3)
                else:
                    report['first_invalid_s'] = round(age, 3)
                emit({'host': urlsplit(url).hostname, 'age_s': round(age, 3),
                      'chain_valid': valid['value'], 'context_slot_gap': slot_gap,
                      'remaining_blocks': snapshot['value']['lastValidBlockHeight'] - height if type(height) is int else None,
                      'current_cache_policy_allows': age * 1000 <= config.blockhash_cache_ttl_ms and slot_gap <= 32})
            if all(r['url'] in disabled or r['first_invalid_s'] is not None for r in reports):
                break
        for report in reports:
            emit({'event': 'summary', 'host': urlsplit(report['url']).hostname,
                  'last_valid_s': report['last_valid_s'], 'first_invalid_s': report['first_invalid_s'],
                  'interrupted': report['url'] in disabled})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-age', type=int, default=120, choices=range(1, 121), metavar='1..120')
    args = parser.parse_args()
    from share_common.config import load
    asyncio.run(probe(load(), args.max_age))


if __name__ == '__main__':
    main()
