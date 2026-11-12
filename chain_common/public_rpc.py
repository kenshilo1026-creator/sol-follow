"""One credential-free 429 notification entry point for Python and SDK RPCs."""
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re
import time
from chain_common.rpc_diagnostics import rpc_details

_sink=ContextVar('public_rpc_notice_sink',default=None)
_defer_429=ContextVar('defer_rpc_429_alerts',default=False)


@contextmanager
def rpc_notices(notices):
    token=_sink.set(notices)
    try:
        yield
    finally:
        _sink.reset(token)


@contextmanager
def defer_429_alerts(enabled=True):
    """Keep per-provider evidence local while this task tries RPC recovery."""
    if not enabled:
        yield
        return
    token=_defer_429.set(True)
    try:
        yield
    finally:
        _defer_429.reset(token)


def report_429(source,method,transport):
    # Accept only labels, never endpoint URLs, request parameters or error text.
    source=source if source in ('python','background','node-sdk','public-websocket','alchemy-history','alchemy-websocket',
                               'execution','alchemy-execution','confirmation','alchemy-confirmation') else 'public-rpc'
    method=method if isinstance(method,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}',method) else 'unknown'
    transport=transport if transport in ('HTTP','JSON-RPC','WS-handshake','WS-RPC') else 'unknown'
    detail={'source':source,'method':method,'transport':transport,'status':429}
    kind='Alchemy RPC 429' if source in ('alchemy-history','alchemy-websocket','alchemy-execution','alchemy-confirmation') else 'public RPC 429'
    sink=_sink.get()
    if sink is None:
        logging.getLogger('sol-follow').warning('[SOL] %s %s',kind,detail)
        return
    # Record each actual 429, but RPC recovery decides whether to alert.
    sink.emit(kind,detail,alert=not _defer_429.get())


def report_funding_unavailable(method, *, alert=True, receipt_only=False):
    _report_unavailable('funding RPC unavailable','funding-rpc-unavailable',method,alert=alert,
                        reason='receipt-provider-unavailable' if receipt_only else 'public-and-alchemy-unavailable')


def report_confirmation_unavailable(method, *, alert=True):
    _report_unavailable('confirmation RPC unavailable','confirmation-rpc-unavailable',method,alert=alert)


def _report_unavailable(kind,key,method,*,alert=True,reason='public-and-alchemy-unavailable'):
    method=method if isinstance(method,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}',method) else 'unknown'
    detail={'method':method,'reason':reason}
    sink=_sink.get()
    if sink is None:
        logging.getLogger('sol-follow').log(logging.WARNING if alert else logging.INFO,'[SOL] %s %s',kind,detail)
        return
    # Cooling providers can fail many queued jobs without another network call.
    # A local-only report must not suppress the later sustained-outage alert.
    sink.emit(kind,detail,alert=alert,key=key+(':' if alert else ':local:')+method,interval=60)


def sdk_event(row):
    if isinstance(row,dict) and row.get('event')=='subscription-retry':
        method=row.get('method')
        method=method if isinstance(method,str) and re.fullmatch(r'[A-Za-z]{1,48}',method) else 'unknown'
        detail={'method':method}
        for name,maximum in (('retry_ms',30000),('rpc_code',2**31-1)):
            value=row.get(name)
            if type(value) is int and (-2**31 if name=='rpc_code' else 0)<=value<=maximum:
                detail[name]=value
        sink=_sink.get()
        if sink is not None:
            sink.emit('SDK subscription retry',detail,alert=False,key='sdk-subscription-'+method,interval=60)
        return True
    if isinstance(row,dict) and row.get('event')=='public-rpc-429':
        with defer_429_alerts(row.get('fallbackManaged') is True):
            source=row.get('source') if row.get('source') in ('execution','alchemy-execution') else 'node-sdk'
            report_429(source,row.get('method'),row.get('transport'))
        return True
    if isinstance(row,dict) and row.get('event') in ('execution-rpc-unavailable','execution-rpc-recovered'):
        method=row.get('method')
        method=method if isinstance(method,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}',method) else 'unknown'
        sink=_sink.get()
        if sink is not None:
            if not hasattr(sink,'sdk_outages'):sink.sdk_outages={}
            if row['event']=='execution-rpc-recovered':
                sink.sdk_outages.pop(method,None)
            else:
                since,notified=sink.sdk_outages.setdefault(method,(time.monotonic(),False))
                alert=time.monotonic()-since>60 and not notified
                if alert:sink.sdk_outages[method]=(since,True)
                sink.emit('trading RPC unavailable',{'lane':'node-sdk','method':method,**rpc_details(row)},alert=alert,
                          key='sdk-rpc-'+method+('-alert' if alert else '-local'),interval=60)
        return True
    return False
