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
