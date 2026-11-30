"""Bounded receipt reuse and identical in-flight reads; never cache verdicts/pages."""
import asyncio
import copy
import json
import time
from collections import OrderedDict


class ReadReuse:
    def __init__(self, *, clock=time.monotonic, ttl=10, max_entries=64, max_bytes=4*1024*1024):
        self.clock, self.ttl = clock, ttl
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self.entries, self.flights = OrderedDict(), {}
        self.bytes = 0
        self.stats = {'joined': 0, 'receipt_hits': 0, 'started': 0}

    async def call(self, method, params, fetch):
        key = (method, json.dumps(params, sort_keys=True, separators=(',', ':')))
        now = self.clock()
        for old, (at, _, size) in list(self.entries.items()):
            if now < at or now-at >= self.ttl:
                del self.entries[old]
                self.bytes -= size
        if key in self.entries:
            self.stats['receipt_hits'] += 1
            return copy.deepcopy(self.entries[key][1])
        flight = self.flights.get(key)
        if flight is None:
            if len(self.flights) >= self.max_entries:
                return await fetch()
            async def run():
                result = await fetch()
                options = params[1] if len(params)>1 and isinstance(params[1], dict) else {}
                # fetch() validates the result before reuse. Different options,
                # commitments and minContextSlot never share an entry.
                if (method == 'getTransaction' and options.get('commitment') in ('confirmed', 'finalized')
                        and isinstance(result, dict) and result.get('_stream', {}).get('commitment') != 'processed'):
                    size = len(json.dumps(result).encode('utf-8'))
                    if size <= self.max_bytes:
                        while self.entries and (len(self.entries)>=self.max_entries or self.bytes+size>self.max_bytes):
                            _, (_, _, removed) = self.entries.popitem(last=False)
                            self.bytes -= removed
                        self.entries[key] = (self.clock(), copy.deepcopy(result), size)
                        self.bytes += size
                return result
            flight = [asyncio.create_task(run()), 0]
            self.flights[key] = flight
            self.stats['started'] += 1
        else:
            self.stats['joined'] += 1
        flight[1] += 1
        try:
            return copy.deepcopy(await asyncio.shield(flight[0]))
        finally:
            flight[1] -= 1
            if not flight[1]:
                self.flights.pop(key, None)
                if not flight[0].done():
                    flight[0].cancel()
                # Consume failures even when the final waiter was cancelled.
                await asyncio.gather(flight[0], return_exceptions=True)
