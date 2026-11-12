"""Keep bulk receipt reads off a public endpoint also needed for sending."""


def reserve_public_send(config):
    send={config.execution_rpc_url,config.execution_fallback_url}-{''}
    return bool(len(send)==2 and config.rpc in send and config.alchemy_key
                and config.funding_history_url!=config.rpc)
