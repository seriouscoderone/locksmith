"""DHKE user interface states."""
from PySide6.QtWidgets import QLabel, QWidget

from locksmith.core import auxiliary, credentialing, ipexing
from locksmith.ui.vault.credentials import presentation
from locksmith.ui.vault.credentials.issued.revoke import RevokeCredentialDialog
from locksmith.ui.vault.credentials.issued.view import ViewIssuedCredentialDialog
from locksmith.ui.vault.credentials.received.accept_grant import AcceptGrantDialog
from locksmith.ui.vault.credentials.received.list import ReceivedCredentialsListPage
from dhke_harness import Network, issued_pair, prepared_grant
from test_credentialing import _issue
from test_keri_v2_compat import _deliver_ipex, ipex_vaults as ipex_vaults

NOTE = "This issuer doesn't support revocation visibility"
DETAIL = 'Revocation status unavailable: the issuer did not complete key exchange'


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


def test_received_list_refreshes_on_dhke_event():
    assert ('Dhke', 'established') in ReceivedCredentialsListPage.inventory_events


def test_issuer_state_and_revoke_warning(ipex_vaults, monkeypatch, qapp):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'ui-revoke')
    assert auxiliary.issuer_dhke_state(pair.sender.vault, pair.regk) == 'not started'
    dialog = RevokeCredentialDialog(pair.sender, pair.said, 'Example credential')
    dialog.show()
    assert any('will not see this revocation' in text for text in _labels(dialog))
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
