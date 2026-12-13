"""keripy #1800 auxiliary-handler wiring and import order."""
import os
import subprocess
import sys
from datetime import timedelta

from keri.acdc import auxing

from locksmith.core.auxiliary import LocksmithAuxiliaryHandler
from test_keri_v2_compat import ipex_vaults as ipex_vaults


def test_vault_installs_auxiliary_handler_on_both_keverys(ipex_vaults):
    app = ipex_vaults('aux-wiring')
    aux = app.vault.auxiliary
    assert isinstance(aux, LocksmithAuxiliaryHandler)
    assert aux.vault is app.vault
    # Native admit reads hab.kvy (the Habery's); mailbox frames are parsed by the vault's own.
    assert app.hby.kvy.queryHandler == aux.processQuery
    assert app.vault.kvy.queryHandler == aux.processQuery
    assert app.hby.rvy.rtr._find(auxing.DHKE_ROUTE)[0].resource is aux
    assert app.vault.rvy.rtr._find(auxing.DHKE_ROUTE)[0].resource is aux
    assert aux.exc is app.vault.exc
    assert app.vault.exc.routes['/ipex/grant'].auxiliary is aux
    assert aux.grantProofTimeout == timedelta(seconds=300)
    # keripy's own loader must find ours instead of installing a second handler.
    assert auxing.loadAuxiliaryHandlers(app.hby) is aux


def test_kerifoundation_plugin_modules_import_cold():
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen')
    for module in ('locksmith.plugins.kerifoundation.db.basing',
                   'locksmith.plugins.kerifoundation.watchers.list'):
        result = subprocess.run([sys.executable, '-c', f'import {module}'],
                                capture_output=True, text=True, env=env)
        assert result.returncode == 0, result.stderr


from datetime import timedelta as _td

from keri import kering
from keri.help import helping

from locksmith.core import ipexing
from test_keri_v2_compat import _deliver_ipex, _ipex_fixture, _ipex_status, _retry_ipex


def _proofless_grant(ipex_vaults, prefix):
    from keri.acdc import ipexing as native
    sender, receiver = ipex_vaults(f'{prefix}-sender'), ipex_vaults(f'{prefix}-receiver')
    issuer, holder, reg, rip, issued, credential, proof = _ipex_fixture(sender, receiver)
    grant, atc = native.grant(issuer, holder.pre, 'Grant', proof)
    _deliver_ipex(receiver.vault, issuer.replay(gvrsn=kering.Vrsn_2_0))
    # The holder has no TEL yet, so the Grant cannot be verified on arrival.
    _deliver_ipex(receiver.vault, ipexing.prepare(sender.vault, issuer, grant, atc))
    return receiver, reg, rip, issued, grant


def test_grant_without_registry_proof_waits_then_completes(ipex_vaults):
    receiver, reg, rip, issued, grant = _proofless_grant(ipex_vaults, 'wait')
    assert _ipex_status(receiver.vault, grant.said) == 'pending_verification'
    assert grant.said in receiver.vault.auxiliary.grants
    receiver.vault.rgy.store.accept(reg.regk, 0, rip)
    receiver.vault.rgy.store.accept(reg.regk, 1, issued)
    _retry_ipex(receiver.vault)
    assert receiver.vault.exc.complete(grant.said)
    assert grant.said not in receiver.vault.auxiliary.grants


def test_grant_without_registry_proof_expires_after_300_seconds(ipex_vaults, monkeypatch):
    receiver, reg, rip, issued, grant = _proofless_grant(ipex_vaults, 'expire')
    assert receiver.hby.db.epse.get((grant.said,)) is not None
    assert grant.said in receiver.vault.auxiliary.grants
    start = helping.nowUTC()
    clock = [start]
    monkeypatch.setattr(helping, 'nowUTC', lambda: clock[0])
    clock[0] = start + _td(seconds=200)
    _retry_ipex(receiver.vault)
    assert receiver.hby.db.epse.get((grant.said,)) is not None
    clock[0] = start + _td(seconds=301)
    _retry_ipex(receiver.vault)
    assert receiver.hby.db.epse.get((grant.said,)) is None
    assert not receiver.vault.exc.complete(grant.said)
    assert grant.said not in receiver.vault.auxiliary.grants
