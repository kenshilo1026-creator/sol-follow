"""Bounded off-chain social-link gate; never calls Solana RPC."""
import asyncio
import base64
from collections import OrderedDict
import ipaddress
import json
import time
from urllib.parse import urlsplit, urljoin, unquote_to_bytes

import aiohttp

MAX_BYTES = 131072
SOCIAL_HOSTS = {'x.com', 'twitter.com', 't.me', 'telegram.me', 'discord.gg',
                'discord.com', 'discordapp.com', 'instagram.com', 'facebook.com',
                'youtube.com', 'youtu.be', 'reddit.com', 'tiktok.com', 'warpcast.com'}
FIELDS = ('twitter','x','telegram','discord','instagram','facebook','youtube',
          'reddit','tiktok','warpcast','website','url')


def social_links(meta):
    """Inspect declared links, not arbitrary strings or the metadata URI itself."""
    if not isinstance(meta,dict):return []
    values=[]
    for block in (meta,meta.get('extensions'),meta.get('socials'),meta.get('links'),
                  (meta.get('properties') or {}).get('links') if isinstance(meta.get('properties'),dict) else None):
        if isinstance(block,dict):values.extend(block.get(k) for k in FIELDS)
        elif isinstance(block,list):
            values.extend(x.get('url') if isinstance(x,dict) else x for x in block[:32])
    found=set()
    for value in values:
        if not isinstance(value,str) or len(value)>2048:continue
        try:
            u=urlsplit(value.strip());host=(u.hostname or '').lower().removeprefix('www.')
            path=u.path.strip('/')
            if (u.scheme not in ('http','https') or u.username or u.password or u.port not in (None,80,443)
                    or host not in SOCIAL_HOSTS or not path or any(c.isspace() for c in value)):continue
            if path.split('/')[0].lower() in ('intent','share','search','home','login','signup','sharer.php'):continue
            if host in ('discord.com','discordapp.com') and not path.startswith('invite/'):continue
            found.add(host)
        except ValueError:continue
    return sorted(found)


def public_url(uri):
    if not isinstance(uri,str) or not uri or len(uri)>4096:raise ValueError('metadata-uri-invalid')
    if uri.startswith('ipfs://'):
        path=uri[7:].removeprefix('ipfs/')
        uri='https://ipfs.io/ipfs/'+path
    elif uri.startswith('ar://'):uri='https://arweave.net/'+uri[5:]
    u=urlsplit(uri)
    if (u.scheme not in ('https','http') or not u.hostname or u.username or u.password
            or u.port not in (None,80,443) or any(c.isspace() for c in uri)):
        raise ValueError('metadata-uri-invalid')
    try:address=ipaddress.ip_address(u.hostname)
    except ValueError:address=None
    if address and (not address.is_global or address.is_multicast):raise ValueError('metadata-uri-invalid')
    return uri


class PublicResolver(aiohttp.abc.AbstractResolver):
    def __init__(self):self.delegate=aiohttp.resolver.DefaultResolver()
    async def resolve(self,host,port=0,family=0):
        rows=await self.delegate.resolve(host,port,family)
        if not rows or any(not ipaddress.ip_address(r['host']).is_global
                           or ipaddress.ip_address(r['host']).is_multicast for r in rows):
            raise OSError('metadata-address-not-public')
        return rows
    async def close(self):await self.delegate.close()


def inline_metadata(uri):
    if uri.startswith('data:application/json'):
        header,body=uri.split(',',1)
        if header not in ('data:application/json','data:application/json;base64'):
            raise ValueError('metadata-invalid')
        raw=base64.b64decode(body,validate=True) if header.endswith(';base64') else unquote_to_bytes(body)
        if len(raw)>MAX_BYTES:raise ValueError('metadata-too-large')
        return json.loads(raw)


class MetadataClient:
    """One bounded, cookie-free pool per service; no image/social HTTP requests."""
    def __init__(self):self.session=self.resolver=None

    async def fetch(self,uri):
        if uri.startswith('data:application/json'):return inline_metadata(uri)
        url=public_url(uri)
        if self.session is None:
            self.resolver=PublicResolver()
            self.session=aiohttp.ClientSession(connector=aiohttp.TCPConnector(
                resolver=self.resolver,limit=16,limit_per_host=4,ttl_dns_cache=60,keepalive_timeout=60),
                cookie_jar=aiohttp.DummyCookieJar(),trust_env=False,headers={'Accept':'application/json'})
        for _ in range(3):
            async with self.session.get(url,allow_redirects=False) as response:
                if response.status in (301,302,303,307,308):
                    url=public_url(urljoin(url,response.headers.get('Location','')))
                    continue
                if response.status!=200:raise ValueError('metadata-http-failed')
                body=bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    body.extend(chunk)
                    if len(body)>MAX_BYTES:raise ValueError('metadata-too-large')
                return json.loads(body)
        raise ValueError('metadata-redirect-limit')

    async def close(self):
        if self.session is not None:await self.session.close()
        if self.resolver is not None:await self.resolver.close()
        self.session=self.resolver=None


async def fetch_metadata(uri):
    client=MetadataClient()
    try:return await client.fetch(uri)
    finally:await client.close()


def image_present(meta):
    """Recognize declared image URLs only; never assert remote availability."""
    values=[meta.get('image'),meta.get('image_url')]
    props=meta.get('properties')
    files=props.get('files') if isinstance(props,dict) else None
    if isinstance(files,list):
        values.extend(f.get('uri') for f in files[:32] if isinstance(f,dict)
                      and isinstance(f.get('type'),str) and f['type'].startswith('image/'))
    for value in values:
        if not isinstance(value,str):continue
        try:
            public_url(value)
            if value.startswith('ipfs://') and not value[7:].removeprefix('ipfs/'):continue
            if value.startswith('ar://') and not value[5:]:continue
            return True
        except ValueError:continue
    return False


class TokenQuality:
    def __init__(self,timeout_ms=400,fetch=None):
        self.client=MetadataClient() if fetch is None else None
        self.timeout_ms,self.fetch=timeout_ms,fetch or self.client.fetch
        self.cache=OrderedDict()
        self.prefetched=OrderedDict()
        self.tasks=set()

    def prefetch(self,key,uri,deadline):
        existing=self.prefetched.get(key)
        if existing and existing[0]==uri:return existing[1]
        if existing:existing[1].cancel()
        task=asyncio.create_task(self.check(uri,deadline))
        self.tasks.add(task)
        def finished(done):
            self.tasks.discard(done)
            if not done.cancelled():done.exception()
        task.add_done_callback(finished)
        self.prefetched[key]=(uri,task)
        while len(self.prefetched)>32:
            _,(_,old)=self.prefetched.popitem(last=False)
            if not old.done():old.cancel()
        return task

    def take(self,key,uri,deadline):
        existing=self.prefetched.pop(key,None)
        if existing and existing[0]==uri and not existing[1].cancelled():return existing[1]
        if existing:existing[1].cancel()
        task=self.prefetch(key,uri,deadline)
        self.prefetched.pop(key,None)
        return task

    async def close(self):
        tasks=list(self.tasks)
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        self.prefetched.clear()
        if self.client is not None:await self.client.close()

    async def check(self,uri,deadline):
        began=time.monotonic()
        def result(allowed,reason,links=(),cached=False,image=None):
            return dict(allowed=allowed,reason=reason,social_hosts=list(links),cache_hit=cached,
                        social_present=bool(links) if image is not None else None,image_present=image,
                        elapsed_ms=round((time.monotonic()-began)*1000,3))
        if not isinstance(uri,str) or not uri or len(uri)>4096:
            return result(False,'token-metadata-unavailable')
        cached=self.cache.get(uri)
        if cached and time.monotonic()-cached[0]<60:
            self.cache.move_to_end(uri)
            return result(bool(cached[1]),'token-social-link-found' if cached[1] else 'token-social-link-missing',cached[1],True,cached[2])
        budget=min(self.timeout_ms/1000,deadline-time.time())
        if budget<=0:return result(False,'token-metadata-timeout')
        try:
            async with asyncio.timeout(budget):meta=await self.fetch(uri)
            if not isinstance(meta,dict):return result(False,'token-metadata-unavailable')
            links=social_links(meta)
            image=image_present(meta)
        except TimeoutError:return result(False,'token-metadata-timeout')
        except (ValueError,OSError,aiohttp.ClientError,RecursionError):
            return result(False,'token-metadata-unavailable')
        self.cache[uri]=(time.monotonic(),links,image);self.cache.move_to_end(uri)
        while len(self.cache)>256:self.cache.popitem(last=False)
        return result(bool(links),'token-social-link-found' if links else 'token-social-link-missing',links,image=image)
