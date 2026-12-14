"""DHKE user interface states."""
from types import SimpleNamespace

from keri import kering
from keri.app import habbing
from keri.core import Salter
from PySide6.QtWidgets import QLabel, QWidget

from locksmith.core import auxiliary, credentialing, ipexing
from locksmith.ui.vault.credentials import presentation
from locksmith.ui.vault.credentials.issued.revoke import RevokeCredentialDialog
from locksmith.ui.vault.credentials.issued.view import ViewIssuedCredentialDialog
from locksmith.ui.vault.credentials.received import accept_grant
from locksmith.ui.vault.credentials.received.accept_grant import AcceptGrantDialog
from locksmith.ui.vault.credentials.received.list import ReceivedCredentialsListPage
from locksmith.db.basing import DhkeRound, LocksmithBaser
from dhke_harness import Network, issued_pair, prepared_grant
from test_credentialing import _issue
from test_dhke import _accept, _revoke_and_sync, _run, _send_grant, assert_no_secret, debug_capture, seed_raw_round
from test_keri_v2_compat import _deliver_ipex, ipex_vaults as ipex_vaults

NOTE = "This issuer doesn't support revocation visibility"
DETAIL = 'Revocation status unavailable: key exchange with the issuer was not completed'


def _labels(widget):
    return [label.text() for label in widget.findChildren(QLabel) if label.isVisible()]


def _all_labels(widget):
    """Label texts, including those inside a collapsed section."""
    return [label.text() for label in widget.findChildren(QLabel)]


def _answer_query(pair, grant):
    _deliver_ipex(pair.receiver.vault, auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant))


def test_accept_dialog_note_and_live_update(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-note')
    grant = prepared_grant(pair)                      # no DHKE on the file path
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=False)
    dialog.show()
    assert any(NOTE in text for text in _labels(dialog))
    assert dialog.admit_button.isEnabled()
    pair.receiver.vault.signals.emit_doer_event('Dhke', 'established', {'grant': grant.said, 'role': 'issuee'})
    assert not any(NOTE in text for text in _labels(dialog))
    dialog.close()
    saved = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=True)
    saved.show()
    assert not any(NOTE in text for text in _labels(saved))


def test_accept_dialog_note_absent_with_rounds_or_without_registry(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-rounds')
    grant = prepared_grant(pair)
    _answer_query(pair, grant)
    assert auxiliary.holder_dhke_state(pair.receiver.vault, grant) == 'established'
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=False)
    dialog.show()
    assert not any(NOTE in text for text in _labels(dialog))
    dialog.close()
    signed = _issue(pair.sender, pair.schema, pair.holder, authentication='signature')
    plain_grant = prepared_grant(pair, said=signed)
    assert auxiliary.holder_dhke_state(pair.receiver.vault, plain_grant) == 'not_applicable'
    other = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=plain_grant.said, save=False)
    other.show()
    assert not any(NOTE in text for text in _labels(other))


def test_holder_state_counts_only_rounds_answered_for_the_grant_sender(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-peer')
    grant = prepared_grant(pair)
    _answer_query(pair, grant)
    keys = (pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUEE)
    record = pair.receiver.vault.db.dhke.get(keys)
    assert record.peer == pair.issuer.pre
    record.peer = pair.holder.pre                   # a round answered for someone else
    pair.receiver.vault.db.dhke.pin(keys, record)
    assert auxiliary.holder_dhke_state(pair.receiver.vault, grant) == 'none'


def test_accept_dialog_note_shows_for_group_holder(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-group')
    grant = prepared_grant(pair)
    # A real group needs multisig inception; treat the holder's own Hab class as the group class.
    monkeypatch.setattr(auxiliary, 'GroupHab', type(pair.holder))
    _answer_query(pair, grant)
    assert auxiliary.rounds(pair.receiver.vault, pair.regk, auxiliary.ISSUEE) == []
    assert auxiliary.holder_dhke_state(pair.receiver.vault, grant) == 'none'
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=False)
    dialog.show()
    assert any(NOTE in text for text in _labels(dialog))


def test_status_detail_and_short_label():
    status = {'et': 'unknown', 'dt': '', 'reason': 'no_shared_salt'}
    assert presentation.status_label(status) == 'Unknown state'
    assert presentation.status_detail(status) == DETAIL
    assert presentation.status_detail({'et': 'revoked'}) == 'Revoked'


def test_view_dialogs_show_status_detail_and_key_exchange(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-view')
    grant = prepared_grant(pair)

    # Keep each dialog referenced until teardown closes it. A discarded, never-shown dialog
    # is freed by the cyclic GC, which can crash in CollapsibleSection's destroyed slot.
    views = []

    def key_exchange():
        dialog = ViewIssuedCredentialDialog('', pair.sender, pair.said)
        views.append(dialog)
        return [text for text in _all_labels(dialog) if text.startswith('Key exchange:')]
    assert key_exchange() == ['Key exchange: not started']
    stream = auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)
    assert key_exchange() == ['Key exchange: pending']
    _deliver_ipex(pair.receiver.vault, stream)
    held = pair.receiver.vault.db.dhke.get((pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUEE))
    _deliver_ipex(pair.sender.vault, held.reply.encode())
    assert key_exchange() == ['Key exchange: complete']
    ipexing.admit(pair.receiver.vault, pair.holder, grant.said)
    real = credentialing.credential

    def without_salt(vault, said, received=False, *, grant_said=None):
        result = real(vault, said, received=received, grant_said=grant_said)
        if received:
            result['status'] = {'et': 'unknown', 'dt': '', 'reason': 'no_shared_salt'}
        return result
    monkeypatch.setattr(credentialing, 'credential', without_salt)
    received = ViewIssuedCredentialDialog('', pair.receiver, pair.said, received=True)
    assert received.status_field.text() == DETAIL
    assert not any(text.startswith('Key exchange:') for text in _all_labels(received))


def test_received_list_refreshes_only_on_holder_dhke_events(qapp):
    window = QWidget()
    window.app = SimpleNamespace()
    page = ReceivedCredentialsListPage(window)
    refreshed = []
    page._refresh_rows = lambda **kwa: refreshed.append(True)
    page._on_doer_event('Dhke', 'established', {'xid': 'Exid', 'role': 'issuer'})
    assert refreshed == []
    page._on_doer_event('Dhke', 'established', {'grant': 'Egrant', 'role': 'issuee'})
    assert refreshed == [True]


def test_view_shows_not_completed_once_cleanup_closes_an_unanswered_round(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-closed')
    grant = prepared_grant(pair)
    views = []  # kept referenced until teardown; see test_view_dialogs_show_status_detail_and_key_exchange

    def key_exchange():
        dialog = ViewIssuedCredentialDialog('', pair.sender, pair.said)
        views.append(dialog)
        return [text for text in _all_labels(dialog) if text.startswith('Key exchange:')]
    auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)    # the holder never replies
    assert key_exchange() == ['Key exchange: pending']
    monkeypatch.setattr(ipexing, 'expiry_error', lambda vault, exn: 'This exchange has expired.')
    pair.sender.vault.dhke.cleanup()
    record = pair.sender.vault.db.dhke.get((pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUER))
    assert record.sk_cipher == '' and record.salt == ''
    assert auxiliary.issuer_dhke_state(pair.sender.vault, pair.regk) == 'not completed'
    assert key_exchange() == ['Key exchange: not completed']


def test_regrant_after_spurn_without_key_exchange_warns(ipex_vaults, monkeypatch, qapp, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'ui-regrant')
    first = _send_grant(pair, network)
    _run(network, pair.receiver, pair.sender)           # reply delivered by DhkeDoer
    assert auxiliary.issuer_dhke_state(pair.sender.vault, pair.regk) == 'complete'
    ipexing.respond(pair.receiver.vault, first.said, 'Spurn')
    _run(network, pair.receiver, pair.sender)
    assert auxiliary.issuee_rounds(pair.receiver.vault, pair.regk, pair.issuer.pre) == []   # pruned
    # The holder answers no more key exchange, like a wallet without DHKE.
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, query, keys: None)
    second = _send_grant(pair, network)
    _accept(pair, second, network)
    assert auxiliary.issuer_salt(pair.sender.vault, pair.regk) is None   # not the spurned Grant's salt
    assert auxiliary.issuer_dhke_state(pair.sender.vault, pair.regk) == 'not completed'
    dialog = RevokeCredentialDialog(pair.sender, pair.said, 'Example credential')
    dialog.show()
    assert any('will not see this revocation' in text for text in _labels(dialog))
    assert dialog.revoke_button.isEnabled()


def test_issuer_state_follows_the_round_issuer_salt_uses(monkeypatch):
    with habbing.openHby(name='dhke-ui-state', temp=True, version=kering.Vrsn_2_0) as hby:
        db = LocksmithBaser(name='dhke-ui-state', temp=True)
        try:
            vault = SimpleNamespace(db=db, hby=hby)
            admitted = set()
            monkeypatch.setattr(auxiliary, 'admitted', lambda vault, said: said in admitted)
            old = Salter()

            def put(grant, dt, **kwa):
                db.dhke.pin(('Ereg', grant, 'issuer'), DhkeRound(role='issuer', grant=grant, peer='Eh', dt=dt, **kwa))
            put('Eold', '2026-12-12T10:00:00.000000+00:00', salt=old.qb64,
                established_at='2026-12-12T10:01:00.000000+00:00')
            assert auxiliary.issuer_dhke_state(vault, 'Ereg') == 'complete'
            put('Enew', '2026-12-12T11:00:00.000000+00:00', sk_cipher='Oopen')
            assert auxiliary.issuer_salt(vault, 'Ereg').qb64 == old.qb64
            assert auxiliary.issuer_dhke_state(vault, 'Ereg') == 'pending'   # a newer round may replace it
            admitted.add('Eold')
            put('Enew', '2026-12-12T11:00:00.000000+00:00')                 # closed without a salt
            assert auxiliary.issuer_dhke_state(vault, 'Ereg') == 'complete'
            admitted.clear()
            admitted.add('Enew')                                             # the old Grant was not admitted
            assert auxiliary.issuer_salt(vault, 'Ereg') is None
            assert auxiliary.issuer_dhke_state(vault, 'Ereg') == 'not completed'
        finally:
            db.close()


def test_accept_dialog_passes_its_parsed_nests(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-nests')
    grant = prepared_grant(pair)
    real, seen = auxiliary.holder_dhke_state, []

    def spy(vault, grant, **kwa):
        seen.append(kwa.get('nests'))
        return real(vault, grant, **kwa)
    monkeypatch.setattr(auxiliary, 'holder_dhke_state', spy)
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=False)
    assert seen == [dialog.nests]
    nests = dialog.nests

    def reparse(*args, **kwa):
        raise AssertionError('nests parsed again')
    monkeypatch.setattr(auxiliary.exchanging, 'loadParsedNestedSubstreams', reparse)
    assert real(pair.receiver.vault, grant, nests=nests) == 'none'


def test_issuer_state_and_revoke_warning(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-revoke')
    assert auxiliary.issuer_dhke_state(pair.sender.vault, pair.regk) == 'not started'
    dialog = RevokeCredentialDialog(pair.sender, pair.said, 'Example credential')
    dialog.show()
    # Verifiers have no shared salt either: after the revocation they see "Unknown state".
    assert ('The holder has not completed key exchange, so they will not see this revocation. '
            'Verifiers will no longer see it as active.') in _labels(dialog)
    assert dialog.revoke_button.isEnabled()


def test_revoke_warning_absent_with_salt_and_shown_when_salt_is_unreadable(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-revoke-salt')
    grant = prepared_grant(pair)
    stream = auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)
    _deliver_ipex(pair.receiver.vault, stream)
    held = pair.receiver.vault.db.dhke.get((pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUEE))
    _deliver_ipex(pair.sender.vault, held.reply.encode())
    assert auxiliary.issuer_salt(pair.sender.vault, pair.regk) is not None
    dialog = RevokeCredentialDialog(pair.sender, pair.said, 'Example credential')
    dialog.show()
    assert not any('will not see this revocation' in text for text in _labels(dialog))
    dialog.close()

    def unreadable(vault, regk):
        raise ValueError('salt cannot be decrypted')
    monkeypatch.setattr(auxiliary, 'issuer_salt', unreadable)
    # RevokeCredentialDoer revokes without a salt in this case, so the holder misses it.
    warned = RevokeCredentialDialog(pair.sender, pair.said, 'Example credential')
    warned.show()
    assert any('will not see this revocation' in text for text in _labels(warned))
    assert warned.revoke_button.isEnabled()


def test_accept_dialog_stops_listening_when_closed(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-close')
    grant = prepared_grant(pair)
    parent = QWidget()
    dialog = AcceptGrantDialog(app=pair.receiver, parent=parent, grant_said=grant.said, save=False)
    dialog.show()
    hidden = []
    monkeypatch.setattr(dialog.dhke_notice, 'hide', lambda: hidden.append(True))
    dialog.close()
    pair.receiver.vault.signals.emit_doer_event('Dhke', 'established', {'grant': grant.said, 'role': 'issuee'})
    assert hidden == []


def test_accept_dialog_opens_over_an_undecodable_round(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-undecodable')
    grant = prepared_grant(pair)
    seed_raw_round(pair.receiver.vault, (pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUEE),
                   [Salter().qb64])
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=False)
    dialog.show()
    assert any(NOTE in text for text in _labels(dialog))      # no usable round for this Grant
    assert dialog.admit_button.isEnabled()


def test_failing_dhke_reads_degrade_the_views(ipex_vaults, monkeypatch, qapp, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'ui-readfail')
    grant = prepared_grant(pair)                      # no key exchange, so the holder gets a reason
    regrant = prepared_grant(pair)
    ipexing.admit(pair.receiver.vault, pair.holder, grant.said)
    _revoke_and_sync(pair)
    assert credentialing.credential(pair.receiver.vault, pair.said)['status']['reason'] == 'no_shared_salt'
    secret = Salter().qb64

    def broken(*args, **kwa):
        raise ValueError(f'Invalid schema type=<list> of value=[{secret!r}]')
    for name in ('holder_dhke_state', 'issuer_dhke_state', 'issuee_rounds'):
        monkeypatch.setattr(auxiliary, name, broken)
    views = []  # kept referenced until teardown; see test_view_dialogs_show_status_detail_and_key_exchange
    with debug_capture(caplog):
        dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=regrant.said, save=False)
        dialog.show()
        assert not any(NOTE in text for text in _labels(dialog))
        views.append(ViewIssuedCredentialDialog('', pair.sender, pair.said))
        assert [text for text in _all_labels(views[0]) if text.startswith('Key exchange:')] \
            == ['Key exchange: not applicable']
        listed = credentialing.credentials(pair.receiver.vault, received=True)
    assert [entry['status'] for entry in listed] == [{'et': 'unknown', 'dt': ''}]
    assert_no_secret([secret], caplog.text)


def test_accept_dialog_shows_no_unexpected_error_text(ipex_vaults, monkeypatch, qapp, caplog):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-errortext')
    grant = prepared_grant(pair)
    secret = Salter().qb64
    shown = []

    def leaky(*args, **kwa):
        raise kering.ConversionError(f'Invalid Base64 material = {secret}.')
    monkeypatch.setattr(accept_grant.ipexing, 'admit', leaky)
    with debug_capture(caplog):
        for save in (True, False):
            dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=save)
            monkeypatch.setattr(dialog, 'show_error', shown.append)
            dialog._save_admit_sync() if save else dialog._send_admit_async()
    assert shown == ['Failed to accept credential.', 'Failed to submit acknowledgment.']
    assert_no_secret([secret], caplog.text)

    def refused(*args, **kwa):
        raise kering.ValidationError('Grant is not addressed to the selected identifier')
    monkeypatch.setattr(accept_grant.ipexing, 'admit', refused)
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=True)
    monkeypatch.setattr(dialog, 'show_error', shown.append)
    dialog._save_admit_sync()
    assert shown[-1] == 'Failed to accept credential: Grant is not addressed to the selected identifier'


def test_accept_dialog_hides_every_extraction_error(ipex_vaults, monkeypatch, qapp, caplog):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-extraction')
    grant = prepared_grant(pair)
    secret = Salter().qb64
    shown = []
    for kind in (kering.ExtractionError, kering.ConversionError, kering.DeserializeError, kering.VersionError):
        def leaky(*args, **kwa):
            raise kind(f'Invalid Base64 material = {secret}.')
        monkeypatch.setattr(accept_grant.ipexing, 'admit', leaky)
        with debug_capture(caplog):
            for save in (True, False):
                dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=save)
                monkeypatch.setattr(dialog, 'show_error', shown.append)
                dialog._save_admit_sync() if save else dialog._send_admit_async()
    assert shown == ['Failed to accept credential.', 'Failed to submit acknowledgment.'] * 4
    assert_no_secret([secret], caplog.text)


def test_accept_dialog_keeps_the_route_repair_text(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-noroute')
    grant = prepared_grant(pair)
    monkeypatch.setattr(ipexing, 'delivery_route', lambda *args, **kwa: None)
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=False)
    shown = []
    monkeypatch.setattr(dialog, 'show_error', shown.append)
    dialog._send_admit_async()
    assert shown == ['Failed to submit acknowledgment: No explicit delivery route is available. Import an '
                     'introduction with an HTTP or HTTPS mailbox, agent, or controller address.']
    assert dialog.admit_button.isEnabled()

    def unready(*args, **kwa):
        raise kering.ConfigurationError('This identifier cannot receive replies.')
    monkeypatch.setattr(accept_grant.ipexing, 'admit', unready)
    dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=True)
    monkeypatch.setattr(dialog, 'show_error', shown.append)
    dialog._save_admit_sync()
    assert shown[-1] == 'Failed to accept credential: This identifier cannot receive replies.'


def test_key_exchange_not_applicable_without_dhke(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-notapplicable')
    views = []  # kept referenced until teardown; see test_view_dialogs_show_status_detail_and_key_exchange

    def key_exchange(said):
        dialog = ViewIssuedCredentialDialog('', pair.sender, said)
        views.append(dialog)
        return [text for text in _all_labels(dialog) if text.startswith('Key exchange:')]
    assert key_exchange(pair.said) == ['Key exchange: not started']           # positive control
    local = pair.sender.hby.makeHab(name='local-holder')
    local_said = _issue(pair.sender, pair.schema, local)
    assert key_exchange(local_said) == ['Key exchange: not applicable']       # a local recipient
    regk = credentialing.credential(pair.sender.vault, local_said)['sad']['rd']
    assert auxiliary.issuer_dhke_state(pair.sender.vault, regk, issuer=pair.issuer.pre,
                                       recipient=local.pre) == 'not applicable'
    # A real group needs multisig inception; treat the issuer's own Hab class as the group class.
    monkeypatch.setattr(auxiliary, 'GroupHab', type(pair.issuer))
    assert key_exchange(pair.said) == ['Key exchange: not applicable']        # a group issuer
