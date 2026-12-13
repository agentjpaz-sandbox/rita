"""Wire protocol v1 for channel plugins, through the Python SDK: the only file here that knows the wire.

`serve(Provider)` registers the two actions with `rita_sdk` and runs its stdio loop. While it
answers, the plugin calls back into the core for its profile section (`config.get`), its token
(`secrets.handle`, then `secrets.reveal` at the point of use) and its own documents (`store.get`,
`store.put`). It reads nothing else: no environment, no files.
"""
from .contract import ChannelError
from .service import Service

ACTIONS = ("channel.send", "channel.poll")


class _Secrets:
    def __init__(self, rita):
        self.rita = rita

    def resolve(self, name):
        try:
            return self.rita.api.reveal(self.rita.api.secret(name))
        except self.rita.ApiError:
            return None  # not declared, or not set: the service reports `no_token`


class _Store:
    def __init__(self, rita):
        self.rita = rita

    def get(self, key):
        return self.rita.api.store_get(key)

    def put(self, key, value):
        self.rita.api.store_put(key, value)


def invoke(service, action, args):
    """Run one action against a Service. Returns the reply body: {"result": ...} or {"error": ...}."""
    if action not in ACTIONS:
        return {"error": {"code": "unknown_action", "message": f"a channel has {' and '.join(ACTIONS)}"}}
    try:
        fn = service.send if action == "channel.send" else service.poll
        return {"result": fn(args if args is not None else {})}
    except ChannelError as e:
        return {"error": e.as_dict()}


def serve(provider_cls, transport=None):
    """Register `channel.send` and `channel.poll` for this provider and serve until stdin closes."""
    import rita_sdk as rita

    from .transport import UrllibTransport

    def run(action, args):
        service = Service(provider_cls, rita.api.config() or {}, _Secrets(rita), _Store(rita),
                          transport or UrllibTransport(provider_cls.hosts))
        out = invoke(service, action, args)
        if "error" in out:
            raise rita.ActionError(out["error"]["code"], out["error"]["message"])
        return out["result"]

    for name in ACTIONS:
        rita.action(name)(lambda args, name=name: run(name, args))
    rita.run()
