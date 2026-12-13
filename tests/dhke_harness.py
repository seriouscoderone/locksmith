"""Two real vaults that deliver IPEX and DHKE streams to each other in-process."""
from types import SimpleNamespace

from hio.base import doing
from keri import kering

from locksmith.core import credentialing, ipexing
from test_credentialing import _issue, _load_schema
from test_keri_v2_compat import _deliver_ipex


def _open(app):
    """True while an app's vault is open; close_vault() sets vault, hby and qtask to None."""
    return app.vault is not None and not getattr(app.vault, 'closed', False) and app.qtask is not None


class Network:
    """Route StreamPoster deliveries to the open vault that controls the recipient.

    Deliveries to a closed vault wait in ``held`` like a mailbox until ``flush``.
    Every delivery is also recorded in ``sent`` as (recipient, bytes).
    """

    def __init__(self, monkeypatch):
        from keri.app import forwarding
        self.apps, self.held, self.sent = [], {}, []
        monkeypatch.setattr(forwarding, 'streamMessengerFrom', self._receive)
        monkeypatch.setattr(ipexing, 'delivery_route', self._route)

    def add(self, app):
        self.apps.append(app)
        return app

    @staticmethod
    def _route(hab, pre):
        # A controller route sends the whole stream as one frame.
        return kering.Roles.controller, {pre: {kering.Schemes.http: 'http://127.0.0.1:1'}}

    def owner(self, pre):
        return next((app for app in reversed(self.apps)
                     if _open(app) and pre in app.hby.prefixes), None)

    def _receive(self, hab, pre, urls, msg, **kwa):
        self.sent.append((pre, bytes(msg)))
        app = self.owner(pre)
        if app is None:
            self.held.setdefault(pre, []).append(bytes(msg))
        else:
            _deliver_ipex(app.vault, msg)
        return doing.DoDoer(doers=[])

    def flush(self, pre):
        app = self.owner(pre)
        assert app is not None, f'no open vault controls {pre}; reopen it before flushing'
        for msg in self.held.pop(pre, []):
            _deliver_ipex(app.vault, msg)

    def run(self, *apps, turns=64):
        for _ in range(turns):
            for app in apps:
                if _open(app):
                    app.qtask.run()


def issued_pair(ipex_vaults, network, prefix):
    """S issues a Registry-mode credential to R; each knows the other's KEL, R has the TEL and schema."""
    sender = network.add(ipex_vaults(f'{prefix}-issuer'))
    receiver = network.add(ipex_vaults(f'{prefix}-holder'))
    issuer = sender.hby.makeHab(name='issuer')
    holder = receiver.hby.makeHab(name='holder')
    schema = _load_schema(sender, issuer)
    said = _issue(sender, schema, holder)
    _deliver_ipex(receiver.vault, issuer.replay(gvrsn=kering.Vrsn_2_0))
    _deliver_ipex(sender.vault, holder.replay(gvrsn=kering.Vrsn_2_0))
    regk = credentialing.credential(sender.vault, said)['sad']['rd']
    for sn in (0, 1):
        receiver.vault.rgy.store.accept(regk, sn, sender.vault.rgy.store.seqEvent(regk, sn))
    receiver.hby.db.schema.pin((schema.said,), schema)
    return SimpleNamespace(sender=sender, receiver=receiver, issuer=issuer, holder=holder,
                           said=said, regk=regk, schema=schema)


def prepared_grant(pair, said=None):
    """Build an issuance Grant and retain it locally (no outbox, no network)."""
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, said or pair.said, pair.holder.pre)
    stream = ipexing.prepare(pair.sender.vault, pair.issuer, grant, atc)
    _deliver_ipex(pair.receiver.vault, stream)
    assert pair.receiver.vault.exc.complete(grant.said)
    return grant
