"""Locksmith /ipex/dhke: store, key agreement, hooks, doer and end-to-end revocation."""
import json
import logging
from contextlib import closing, contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pysodium
import pytest
from hio.base import doing
from keri import kering
from keri.acdc import Regery, acdcmap, blindate, dhkeQuery, grant as ipexGrant, loadHandlers, regcept
from keri.app import habbing
from keri.core import Blinder, Diger, Encrypter, Number, Salter, SerderKERI
from keri.core.signing import Matter, MtrDex
from keri.help import helping
from keri.peer import exchanging

from locksmith.core import auxiliary, credentialing, dhke, ipexing, signals
from locksmith.db.basing import DhkeRound, LocksmithBaser
from dhke_harness import Network, issued_pair, prepared_grant
from test_credentialing import _issue
from test_keri_v2_compat import _deliver_ipex, _retry_ipex, ipex_vaults as ipex_vaults


def _debug_loggers():
    return {logger for name, logger in list(logging.root.manager.loggerDict.items())
            if isinstance(logger, logging.Logger) and name.startswith(('keri', 'locksmith', 'hio'))}


@contextmanager
def debug_capture(caplog):
    """Capture every keri, locksmith and hio logger at DEBUG in caplog; yields the loggers.

    keripy calls hio's ogler.getLogger() with no name, so every keripy logger (parsing,
    exchanging, routing, eventing, ...) is the one hio logger 'hio.help.ogling'; so is
    locksmith.core.indirecting's. Named Locksmith modules get 'locksmith.*' ogler loggers.
    Ogler loggers have propagate=False and level CRITICAL. Lower each one to DEBUG (the
    level is what lets DEBUG records reach a handler at all) and attach caplog's handler
    (pytest only attaches it to non-propagating loggers that exist when the test starts).
    Do not call ogler.getLogger() here: it strips handlers. The DHKE modules use std
    logging; they and the shared ogler logger are named so the capture provably covers them.
    """
    required = {logging.getLogger(module.__name__) for module in (auxiliary, dhke)}
    required.add(logging.getLogger('hio.help.ogling'))
    loggers = _debug_loggers()
    assert required <= loggers
    saved = [(logger, logger.level) for logger in loggers]
    for logger in loggers:
        logger.addHandler(caplog.handler)
        logger.setLevel(logging.DEBUG)
    try:
        yield loggers
    finally:
        for logger, level in saved:
            logger.removeHandler(caplog.handler)
            logger.setLevel(level)


def record_payloads(monkeypatch):
    """Every signal payload emitted from now on, as text."""
    payloads = []
    real_emit = signals.DoerSignalBridge.emit_doer_event

    def record_emit(self, doer_name, event_type, data=None):
        payloads.append(repr((doer_name, event_type, data)))
        return real_emit(self, doer_name, event_type, data)
    monkeypatch.setattr(signals.DoerSignalBridge, 'emit_doer_event', record_emit)
    return payloads


def secret_forms(secret):
    """How a secret could appear in text: its qb64, and its raw bytes in hex and repr.

    A Blinder's secret part is its blinding nonce ``u``, so a Blinder gives its qb64 and the
    nonce's forms; its BLID and state are public.
    """
    if isinstance(secret, Blinder):
        return [secret.qb64, *secret_forms(secret.crew.u)]
    raw = Matter(qb64=secret).raw
    return [secret, raw.hex(), repr(raw)]


def assert_no_secret(secrets, *texts):
    forms = [form for secret in secrets for form in secret_forms(secret)]
    for text in texts:
        for form in forms:
            assert form not in text


def test_kdf_matches_keripy_reference_vector():
    issuer_pk, issuer_sk = pysodium.crypto_box_seed_keypair(bytes([1]) * 32)
    holder_pk, holder_sk = pysodium.crypto_box_seed_keypair(bytes([2]) * 32)
    from keri.core import Encrypter
    issuer_side = auxiliary.derive_salt(Encrypter(raw=holder_pk).qb64, issuer_sk)
    holder_side = auxiliary.derive_salt(Encrypter(raw=issuer_pk).qb64, holder_sk)
    assert issuer_side.qb64 == holder_side.qb64 == '0AATJY3PsFwQuhaiAFk2stTK'


@pytest.mark.parametrize('bran', [None, 'MyPasscodeARealSecret'])
def test_secrets_round_trip_with_and_without_passcode(bran):
    with habbing.openHby(name=f'dhke-seal-{bool(bran)}', temp=True, bran=bran,
                         version=kering.Vrsn_2_0) as hby:
        vault = type('V', (), {'hby': hby})()
        salt = Salter()
        _, sk = pysodium.crypto_box_keypair()
        sealed_salt, sealed_key = auxiliary.seal_salt(vault, salt), auxiliary.seal_key(vault, sk)
        assert auxiliary.plain(vault) is (bran is None)
        assert sealed_salt.startswith('0A' if bran is None else '1AAH')
        assert sealed_key.startswith('O' if bran is None else '5D')
        assert auxiliary.open_salt(vault, sealed_salt).qb64 == salt.qb64
        assert auxiliary.open_key(vault, sealed_key) == sk
        blinder = Blinder.blind(salt=salt.qb64, sn=1, acdc='', state='issued')
        sealed_blinder = auxiliary.seal_blinder(vault, blinder)
        assert (sealed_blinder == blinder.qb64) is (bran is None)
        assert auxiliary.open_blinder(vault, sealed_blinder).qb64 == blinder.qb64


def test_round_store_keys_by_registry_exchange_and_role():
    db = LocksmithBaser(name='dhke-store', temp=True)
    try:
        vault = type('V', (), {'db': db})()
        db.dhke.put(('Ereg', 'Exid', auxiliary.ISSUER), DhkeRound(role='issuer', grant='Exid', peer='Eh'))
        db.dhke.put(('Ereg', 'Exid', auxiliary.ISSUEE), DhkeRound(role='issuee', grant='Exid', peer='Ei'))
        db.dhke.put(('Eother', 'Exid', auxiliary.ISSUEE), DhkeRound(role='issuee', grant='Exid', peer='Ei'))
        assert [keys for keys, _ in auxiliary.rounds(vault, 'Ereg', auxiliary.ISSUER)] == [('Ereg', 'Exid', 'issuer')]
        assert [keys for keys, _ in auxiliary.rounds(vault, 'Ereg', auxiliary.ISSUEE)] == [('Ereg', 'Exid', 'issuee')]
        record = db.dhke.get(('Ereg', 'Exid', auxiliary.ISSUEE))
        record.derived['Eblid'] = 'blinder-qb64'
        db.dhke.pin(('Ereg', 'Exid', auxiliary.ISSUEE), record)
        assert db.dhke.get(('Ereg', 'Exid', auxiliary.ISSUEE)).derived == {'Eblid': 'blinder-qb64'}
    finally:
        db.close()


def test_issuer_salt_uses_newest_established_round():
    with habbing.openHby(name='dhke-newest', temp=True, version=kering.Vrsn_2_0) as hby:
        db = LocksmithBaser(name='dhke-newest', temp=True)
        try:
            vault = type('V', (), {'db': db, 'hby': hby})()
            old, new = Salter(), Salter()
            db.dhke.put(('Ereg', 'Exid1', 'issuer'), DhkeRound(
                role='issuer', grant='Exid1', peer='Eh', salt=old.qb64, established_at='2026-12-12T10:00:00.000000+00:00'))
            db.dhke.put(('Ereg', 'Exid2', 'issuer'), DhkeRound(
                role='issuer', grant='Exid2', peer='Eh', salt=new.qb64, established_at='2026-12-12T11:00:00.000000+00:00'))
            db.dhke.put(('Ereg', 'Exid3', 'issuer'), DhkeRound(role='issuer', grant='Exid3', peer='Eh', sk_cipher='Opending'))
            assert auxiliary.issuer_salt(vault, 'Ereg').qb64 == new.qb64
            assert auxiliary.issuer_salt(vault, 'Enone') is None
        finally:
            db.close()


def _query_to_holder(pair, grant):
    stream = auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)
    _deliver_ipex(pair.receiver.vault, stream)
    return stream


def _holder_round(pair, grant):
    return pair.receiver.vault.db.dhke.get((pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUEE))


def _issuer_round(pair, grant):
    return pair.sender.vault.db.dhke.get((pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUER))


def test_holder_hook_derives_salt_and_saves_reply(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-holder')
    grant = prepared_grant(pair)
    events = []
    pair.receiver.vault.signals.doer_event.connect(lambda n, e, d: events.append((n, e, d)))
    _query_to_holder(pair, grant)
    held = _holder_round(pair, grant)
    issuer = _issuer_round(pair, grant)
    assert held.salt and held.reply and not held.reply_sent and held.peer == pair.issuer.pre
    expected = auxiliary.derive_salt(held.pk, auxiliary.open_key(pair.sender.vault, issuer.sk_cipher))
    assert auxiliary.open_salt(pair.receiver.vault, held.salt).qb64 == expected.qb64
    assert ('Dhke', 'established', {'grant': grant.said, 'role': 'issuee'}) in events


def test_issuer_hook_establishes_salt_and_deletes_private_key(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-issuer')
    grant = prepared_grant(pair)
    _query_to_holder(pair, grant)
    _deliver_ipex(pair.sender.vault, _holder_round(pair, grant).reply.encode())
    issuer, held = _issuer_round(pair, grant), _holder_round(pair, grant)
    assert issuer.salt and not issuer.sk_cipher and issuer.established_at
    assert (auxiliary.open_salt(pair.sender.vault, issuer.salt).qb64
            == auxiliary.open_salt(pair.receiver.vault, held.salt).qb64)


@pytest.mark.parametrize('legacy', [False, True], ids=['peer_pk', 'stored-before-peer_pk'])
def test_repeated_query_resends_saved_reply_without_new_keys(ipex_vaults, monkeypatch, legacy):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, f'hook-repeat-{legacy}')
    grant = prepared_grant(pair)
    stream = _query_to_holder(pair, grant)
    first = _holder_round(pair, grant)
    first.reply_sent, first.attempts, first.query_sent_at = True, 2, 1_000_000.0
    if legacy:
        first.peer_pk = ''          # a round stored before peer_pk existed keeps the old resend
    pair.receiver.vault.db.dhke.pin((pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUEE), first)
    pair.receiver.close_vault()
    pair.receiver = network.add(ipex_vaults(f'hook-repeat-{legacy}-holder'))
    _deliver_ipex(pair.receiver.vault, stream)
    again = _holder_round(pair, grant)
    assert (again.pk, again.salt, again.reply) == (first.pk, first.salt, first.reply)
    assert not again.reply_sent and again.attempts == 0 and again.query_sent_at == 0.0


def test_group_holder_gets_no_round(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-group')
    grant = prepared_grant(pair)
    from keri.app.habbing import GroupHab
    replies = []
    real_reply = auxiliary.auxing.dhkeReply

    def spy(*args, **kwa):
        replies.append(args)
        return real_reply(*args, **kwa)
    monkeypatch.setattr(auxiliary.auxing, 'dhkeReply', spy)
    with monkeypatch.context() as patch:
        patch.setattr(pair.receiver.hby, 'habByPre',
                      lambda pre: GroupHab.__new__(GroupHab) if pre == pair.holder.pre else None)
        stream = _query_to_holder(pair, grant)
    assert replies == []                      # the group check returned before any reply was built
    assert _holder_round(pair, grant) is None
    # Positive control: the same query, delivered again once the holder is not a group, is answered.
    _deliver_ipex(pair.receiver.vault, stream)
    assert len(replies) == 1 and _holder_round(pair, grant).reply


def test_ed25519_dh_keys_get_no_round(ipex_vaults, monkeypatch, caplog):
    from keri.acdc import auxing
    from keri.core import Signer
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-ed25519')
    grant = prepared_grant(pair)
    # keripy's builder accepts Ed25519 ('D') DH keys (auxing._publicKeys); Locksmith has no KDF for them.
    query, atc = auxing.dhkeQuery(pair.issuer, grant, {pair.regk: Signer().verfer.qb64})
    with caplog.at_level(logging.WARNING, logger='locksmith.core.auxiliary'):
        _deliver_ipex(pair.receiver.vault, bytes(query.raw) + bytes(atc))
    assert _holder_round(pair, grant) is None
    assert f'Unsupported DHKE key type D from {pair.issuer.pre}' in caplog.text


def test_rebuilt_query_is_byte_identical(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-rebuild')
    grant = prepared_grant(pair)
    first = auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)
    assert auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant) == first
    pair.sender.vault.auxiliary.clear(grant)
    assert auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant) == first
    assert (auxiliary.exchange_id(grant), '/ipex/dhke') in pair.sender.vault.auxiliary.requests


def test_undecodable_row_on_the_round_key_is_replaced(ipex_vaults, monkeypatch, caplog):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-replace')
    grant = prepared_grant(pair)
    secret = Salter().qb64
    keys = (pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUER)
    seed_raw_round(pair.sender.vault, keys, [secret, 'sk_cipher'])
    with debug_capture(caplog):
        _query_to_holder(pair, grant)
        _deliver_ipex(pair.sender.vault, _holder_round(pair, grant).reply.encode())
    issuer, held = _issuer_round(pair, grant), _holder_round(pair, grant)
    assert issuer.grant == grant.said and issuer.salt and not issuer.sk_cipher
    assert (auxiliary.open_salt(pair.sender.vault, issuer.salt).qb64
            == auxiliary.open_salt(pair.receiver.vault, held.salt).qb64)
    assert f'Replacing unreadable DHKE round {".".join(keys)}: ' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_decodable_round_is_not_overwritten(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-keep')
    grant = prepared_grant(pair)
    first = auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)
    kept = _issuer_round(pair, grant)
    pair.sender.vault.auxiliary.clear(grant)
    monkeypatch.setattr(auxiliary, 'get_round', lambda *args, **kwa: None)   # as if no row were found
    assert auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant) != first   # new keys
    assert _issuer_round(pair, grant) == kept
    monkeypatch.undo()
    pair.sender.vault.auxiliary.clear(grant)
    assert auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant) == first


def test_failed_query_build_persists_nothing(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-refused')
    grant = prepared_grant(pair)

    def refuse(*args, **kwa):
        raise kering.ValidationError('auxiliary messages require a live Grant')
    monkeypatch.setattr(auxiliary.auxing, 'dhkeQuery', refuse)
    with pytest.raises(kering.ValidationError):
        auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)
    assert _issuer_round(pair, grant) is None


def test_hook_errors_are_logged_not_raised(ipex_vaults, monkeypatch, caplog):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-error')
    grant = prepared_grant(pair)

    def broken(*args, **kwa):
        raise OSError('disk full')
    monkeypatch.setattr(pair.receiver.vault.db.dhke, 'pin', broken)
    with caplog.at_level(logging.WARNING, logger='locksmith.core.auxiliary'):
        _query_to_holder(pair, grant)
    assert 'DHKE reply could not be prepared: OSError' in caplog.text
    assert _holder_round(pair, grant) is None
    assert (auxiliary.exchange_id(grant), '/ipex/dhke') in pair.receiver.vault.auxiliary.requests


def test_deliver_sends_one_stream_through_the_route(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'deliver')
    # A Grant the receiver has not seen: built and retained by the sender only.
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, pair.said, pair.holder.pre)
    stream = bytes(ipexing.prepare(pair.sender.vault, pair.issuer, grant, atc))
    assert not pair.receiver.vault.exc.complete(grant.said)

    class Sender(doing.DoDoer):
        def __init__(self):
            super().__init__(doers=[doing.doify(self.go)])

        def go(self, tymth=None, tock=0.0, **kwa):
            self.wind(tymth)
            yield self.tock
            yield from ipexing.deliver(self, pair.sender.vault, pair.issuer, pair.holder.pre, stream)
            self.done = True

    sender = Sender()
    sender.done = False
    doing.Doist(doers=[sender], tock=0.03125, limit=2.0).do()
    assert sender.done
    assert network.sent == [(pair.holder.pre, stream)]
    # The Network feeds the delivered stream to the receiver vault that owns the recipient.
    assert pair.receiver.vault.exc.complete(grant.said)


def test_deliver_closes_entered_children_when_enter_fails(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'deliver-enter')
    stream = bytes(pair.issuer.replay(gvrsn=kering.Vrsn_2_0))
    events = []

    class Child(doing.Doer):
        def __init__(self, name, fail=False, **kwa):
            super().__init__(**kwa)
            self.name, self.fail = name, fail

        def enter(self, **kwa):
            if self.fail:
                raise OSError('connection refused')
            events.append(('enter', self.name))

        def exit(self, **kwa):
            events.append(('exit', self.name))

    monkeypatch.setattr(ipexing.forwarding.StreamPoster, 'sendDirect',
                        lambda self, hab, endpoints, msg: [Child('first'), Child('second', fail=True)])

    class Sender(doing.DoDoer):
        error = None

        def __init__(self):
            super().__init__(doers=[doing.doify(self.go)])

        def go(self, tymth=None, tock=0.0, **kwa):
            self.wind(tymth)
            yield self.tock
            try:
                yield from ipexing.deliver(self, pair.sender.vault, pair.issuer, pair.holder.pre, stream)
            except OSError as ex:
                self.error = ex

    sender = Sender()
    doing.Doist(doers=[sender], tock=0.03125, limit=1.0).do()
    assert isinstance(sender.error, OSError)
    assert events[0] == ('enter', 'first')
    assert ('exit', 'first') in events



def _send_grant(pair, network):
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, pair.said, pair.holder.pre)
    ipexing.submit(pair.sender.vault, pair.issuer, grant, atc)
    # Only the sender runs: the holder parses the delivery inline (Network._receive), and
    # its doers stay idle so later tests choose when its DhkeDoer runs.
    network.run(pair.sender)
    assert pair.sender.vault.db.outbox.get((grant.said,)).status == 'submitted'
    return grant


def _accept(pair, grant, network):
    admit, _ = ipexing.admit(pair.receiver.vault, pair.holder, grant.said, send=True)
    network.run(pair.receiver, pair.sender)
    assert pair.receiver.vault.db.outbox.get((admit.said,)).status == 'submitted'
    assert pair.sender.vault.exc.complete(admit.said)
    return admit


def test_grant_and_query_travel_together_and_establish_one_salt(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'bundle')
    grant = _send_grant(pair, network)
    to_holder = [msg for pre, msg in network.sent if pre == pair.holder.pre]
    assert len(to_holder) == 1 and grant.raw in to_holder[0] and b'/ipex/dhke' in to_holder[0]
    assert to_holder[0].index(grant.raw) < to_holder[0].index(b'/ipex/dhke')
    held = _holder_round(pair, grant)
    assert held.salt and not held.reply_sent
    before = _issuer_round(pair, grant)
    assert before.sk_cipher and not before.salt      # only the reply carried with the Admit can establish it
    admit = _accept(pair, grant, network)
    to_issuer = [msg for pre, msg in network.sent if pre == pair.issuer.pre][-1]
    assert to_issuer.index(held.reply.encode()) < to_issuer.index(admit.raw)
    issuer = _issuer_round(pair, grant)
    assert issuer.salt and not issuer.sk_cipher
    assert (auxiliary.open_salt(pair.sender.vault, issuer.salt).qb64
            == auxiliary.open_salt(pair.receiver.vault, held.salt).qb64)
    assert _holder_round(pair, grant).reply_sent


def test_local_admit_clears_auxiliary_state(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'clear')
    grant = _send_grant(pair, network)
    key = (auxiliary.exchange_id(grant), '/ipex/dhke')
    assert key in pair.receiver.vault.auxiliary.requests
    _accept(pair, grant, network)
    assert key not in pair.receiver.vault.auxiliary.requests
    assert key not in pair.sender.vault.auxiliary.requests


def test_file_grant_gets_no_query(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'file')
    grant = prepared_grant(pair)
    assert _issuer_round(pair, grant) is None and _holder_round(pair, grant) is None


def test_ipex_fixture_grants_are_not_bundled(ipex_vaults):
    from keri.acdc import ipexing as native
    from test_keri_v2_compat import _ipex_fixture
    sender, receiver = ipex_vaults('fixture-s'), ipex_vaults('fixture-r')
    issuer, holder, reg, rip, issued, credential, proof = _ipex_fixture(sender, receiver)
    grant, atc = native.grant(issuer, holder.pre, 'Grant', proof)
    ipexing.prepare(sender.vault, issuer, grant, atc)
    assert not auxiliary.issuer_applicable(sender.vault, issuer, grant)



def _run(network, *apps, turns=64):
    network.run(*apps, turns=turns)


def test_holder_offline_gets_query_and_reply_flows_later(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'offline')
    pair.receiver.close_vault()
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, pair.said, pair.holder.pre)
    ipexing.submit(pair.sender.vault, pair.issuer, grant, atc)
    _run(network, pair.sender)
    assert network.held[pair.holder.pre]          # Grant + query waiting like a mailbox
    pair.receiver = network.add(ipex_vaults('offline-holder'))
    network.flush(pair.holder.pre)
    assert _holder_round(pair, grant).salt
    _run(network, pair.receiver, pair.sender)     # DhkeDoer sends the reply
    assert _issuer_round(pair, grant).salt
    assert _holder_round(pair, grant).reply_sent


def test_issuer_restart_rearms_identical_query(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'rearm')
    pair.receiver.close_vault()                    # hold the reply path back
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, pair.said, pair.holder.pre)
    ipexing.submit(pair.sender.vault, pair.issuer, grant, atc)
    _run(network, pair.sender)
    pair.sender.close_vault()
    pair.sender = network.add(ipex_vaults('rearm-issuer'))
    _run(network, pair.sender, turns=8)            # re-arm happens on the first pass
    assert (auxiliary.exchange_id(grant), '/ipex/dhke') in pair.sender.vault.auxiliary.requests
    pair.receiver = network.add(ipex_vaults('rearm-holder'))
    network.flush(pair.holder.pre)
    _run(network, pair.receiver, pair.sender)
    assert _issuer_round(pair, grant).salt


def test_reply_before_first_doer_pass_after_issuer_restart(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'mailboxfirst')
    pair.receiver.close_vault()
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, pair.said, pair.holder.pre)
    ipexing.submit(pair.sender.vault, pair.issuer, grant, atc)
    _run(network, pair.sender)
    pair.sender.close_vault()
    pair.receiver = network.add(ipex_vaults('mailboxfirst-holder'))
    network.flush(pair.holder.pre)                 # the holder answers inside its hook
    holder = pair.receiver.hby.habByPre(pair.holder.pre)   # the reopened vault's own Hab
    admit, admit_atc = ipexing.admit(pair.receiver.vault, holder, grant.said)
    frame = _holder_round(pair, grant).reply.encode() + bytes(admit.raw) + bytes(admit_atc)
    pair.sender = network.add(ipex_vaults('mailboxfirst-issuer'))
    assert (auxiliary.exchange_id(grant), '/ipex/dhke') not in pair.sender.vault.auxiliary.requests
    # A retained mailbox frame parsed before DhkeDoer's first pass: no scheduler turn has run.
    _deliver_ipex(pair.sender.vault, frame)
    record = _issuer_round(pair, grant)
    assert record.salt and not record.sk_cipher


def test_closed_grant_deletes_issuer_private_key(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'spurned')
    monkeypatch.setattr(auxiliary, 'saved_replies', lambda vault, said: [])   # keep the issuer unestablished
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, q, k: None)
    grant = _send_grant(pair, network)
    assert _issuer_round(pair, grant).sk_cipher
    ipexing.respond(pair.receiver.vault, grant.said, 'Spurn')
    _run(network, pair.receiver, pair.sender)
    record = _issuer_round(pair, grant)
    assert record.sk_cipher == '' and record.salt == ''


def test_expired_grant_deletes_issuer_private_key(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'expired')
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, q, k: None)
    grant = _send_grant(pair, network)
    assert _issuer_round(pair, grant).sk_cipher
    # Patched only now: submit() and SendIpexDoer also consult expiry_error.
    monkeypatch.setattr(ipexing, 'expiry_error', lambda vault, exn: 'This exchange has expired.')
    _run(network, pair.sender)
    record = _issuer_round(pair, grant)
    assert record.sk_cipher == '' and record.salt == ''


def test_admit_without_reply_deletes_issuer_private_key(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'noreply')
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, q, k: None)
    monkeypatch.setattr(auxiliary, 'saved_replies', lambda vault, said: [])   # an older holder
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    record = _issuer_round(pair, grant)
    assert record.sk_cipher == '' and record.salt == ''


def test_saved_to_file_admit_still_delivers_reply(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'fileadmit')
    grant = _send_grant(pair, network)
    ipexing.admit(pair.receiver.vault, pair.holder, grant.said, send=False)
    assert pair.receiver.hby.db.erpy.get(keys=(grant.said,)) is not None
    assert not _holder_round(pair, grant).reply_sent
    _run(network, pair.receiver, pair.sender)
    assert _issuer_round(pair, grant).salt
    assert _holder_round(pair, grant).reply_sent


def test_bad_round_does_not_block_other_rounds(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'badround')
    real_issuer = fast_dhke.DhkeDoer._issuer
    raised = []

    def flaky(self, xid, entries):
        if xid == 'Ebad':
            raised.append(xid)
            raise kering.ValidationError('DHKE query build failed')
        return real_issuer(self, xid, entries)
    monkeypatch.setattr(fast_dhke.DhkeDoer, '_issuer', flaky)
    grant = _send_grant(pair, network)
    for app in (pair.sender, pair.receiver):
        # Names the live Grant, so cleanup keeps it open and _issuer is tried on every pass.
        app.vault.db.dhke.put(('Ebadreg', 'Ebad', auxiliary.ISSUER),
                              DhkeRound(role='issuer', grant=grant.said, peer=pair.holder.pre, sk_cipher='Obad'))
    assert not _holder_round(pair, grant).reply_sent
    _run(network, pair.receiver, pair.sender)      # the holder's reply job still runs
    assert _holder_round(pair, grant).reply_sent and _issuer_round(pair, grant).salt
    assert raised                                  # the bad round really was tried and failed
    extra = ('Eextrareg', auxiliary.exchange_id(grant), auxiliary.ISSUER)
    pair.sender.vault.db.dhke.put(extra, DhkeRound(role='issuer', grant=grant.said, peer=pair.holder.pre,
                                                   sk_cipher='Oextra'))
    ipexing.respond(pair.receiver.vault, grant.said, 'Spurn')
    _run(network, pair.receiver, pair.sender)
    assert pair.sender.vault.db.dhke.get(extra).sk_cipher == ''


def test_resend_uses_backoff(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'backoff')
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, q, k: None)
    clock = [1_000_000.0]
    monkeypatch.setattr(fast_dhke, 'now', lambda: clock[0])
    grant = _send_grant(pair, network)
    _run(network, pair.sender, turns=8)
    first = _issuer_round(pair, grant)
    assert first.query_sent_at == clock[0] and first.attempts == 0
    sends = len(network.sent)
    clock[0] += fast_dhke.DhkeDoer.ResendDelays[0] - 1
    _run(network, pair.sender, turns=8)
    assert len(network.sent) == sends
    clock[0] += 2
    _run(network, pair.sender, turns=8)
    assert len(network.sent) == sends + 1 and _issuer_round(pair, grant).attempts == 1
    # A long tail keeps a holder offline for the whole KRAM window from getting hundreds of repeats.
    assert fast_dhke.DhkeDoer.ResendDelays[:4] == (30.0, 60.0, 120.0, 300.0)
    assert fast_dhke.DhkeDoer.wait(99) == fast_dhke.DhkeDoer.ResendDelays[-1] == 3600.0


def test_holder_reply_uses_backoff(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'replybackoff')
    clock = [1_000_000.0]
    monkeypatch.setattr(fast_dhke, 'now', lambda: clock[0])
    grant = _send_grant(pair, network)
    calls = []

    def unreachable(doer, vault, hab, recipient, stream, *, reply=True, timeout=30.0):
        calls.append(recipient)
        raise OSError('issuer unreachable')
        yield  # a generator, like deliver()
    monkeypatch.setattr(ipexing, 'deliver', unreachable)
    _run(network, pair.receiver, turns=8)
    held = _holder_round(pair, grant)
    assert calls == [pair.issuer.pre]
    assert held.attempts == 1 and held.query_sent_at == clock[0] and not held.reply_sent
    clock[0] += fast_dhke.DhkeDoer.ResendDelays[0] + 1
    _run(network, pair.receiver, turns=8)
    assert len(calls) == 2


def test_cleanup_prunes_unusable_holder_rounds(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'prune')
    grant = _send_grant(pair, network)
    db = pair.receiver.vault.db
    gone = ('Egonereg', 'Egonexid', auxiliary.ISSUEE)    # its Grant left escrow unverified
    db.dhke.put(gone, DhkeRound(role='issuee', grant='Egonegrant', peer=pair.issuer.pre, reply='reply'))
    pair.receiver.vault.dhke.cleanup()
    assert db.dhke.get(gone) is None
    assert _holder_round(pair, grant) is not None        # a live Grant keeps its round
    ipexing.respond(pair.receiver.vault, grant.said, 'Spurn')
    pair.receiver.vault.dhke.cleanup()
    assert _holder_round(pair, grant) is None             # spurned, and no accepted credential uses it


def test_cleanup_keeps_rounds_for_accepted_credentials(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'keep')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    kept = (pair.regk, 'Ekeptxid', auxiliary.ISSUEE)
    pair.receiver.vault.db.dhke.put(kept, DhkeRound(role='issuee', grant='Egonegrant',
                                                    peer=pair.issuer.pre, reply='reply'))
    pair.receiver.vault.dhke.cleanup()
    assert pair.receiver.vault.db.dhke.get(kept).reply_sent
    assert _holder_round(pair, grant) is not None


def test_derived_blinders_are_sealed_and_misses_cached(monkeypatch):
    with habbing.openHby(name='dhke-derived', temp=True, bran='MyPasscodeARealSecret',
                         version=kering.Vrsn_2_0) as hby:
        db = LocksmithBaser(name='dhke-derived', temp=True)
        try:
            vault = SimpleNamespace(db=db, hby=hby)
            hit, miss = Salter(), Salter()
            # Blinder needs a full-length SAID for the ACDC (a short placeholder raises ShortageError).
            acdc = SimpleNamespace(regid='Ereg', israid='Eissuer', said=Diger(ser=b'acdc').qb64)
            blinder = Blinder.blind(salt=hit.qb64, sn=2, acdc=acdc.said, state='revoked')
            update = SimpleNamespace(sad={'b': blinder.said, 'n': '2'})
            for xid, peer, salt in (('Exid0', 'Eother', hit), ('Exid1', 'Eissuer', miss), ('Exid2', 'Eissuer', hit)):
                db.dhke.put(('Ereg', xid, 'issuee'), DhkeRound(role='issuee', grant=xid, peer=peer,
                                                               salt=auxiliary.seal_salt(vault, salt)))
            unblinds = []
            real_unblind = Blinder.unblind

            def counting(*args, **kwa):
                unblinds.append(kwa['salt'])
                return real_unblind(*args, **kwa)
            monkeypatch.setattr(Blinder, 'unblind', staticmethod(counting))
            assert [proof.said for proof in auxiliary.derived_blinders(vault, acdc, [update], set())] == [blinder.said]
            assert len(unblinds) == 2                       # one miss (Exid1), one hit (Exid2)
            assert [proof.said for proof in auxiliary.derived_blinders(vault, acdc, [update], set())] == [blinder.said]
            assert len(unblinds) == 2                       # both outcomes were cached
            other, missed, found = (db.dhke.get(('Ereg', xid, 'issuee')) for xid in ('Exid0', 'Exid1', 'Exid2'))
            assert other.derived == {}                      # another issuer's round is never tried
            key = f'{acdc.said}.{blinder.said}'               # cached per ACDC SAID and BLID
            assert missed.derived == {key: ''}
            assert found.derived[key] and found.derived[key] != blinder.qb64
            assert auxiliary.open_blinder(vault, found.derived[key]).qb64 == blinder.qb64
        finally:
            db.close()


def test_doer_drains_dhke_cues(ipex_vaults, monkeypatch):
    """Auxiliary cues land on the parsing Kevery's deck: vault.cues for mailbox frames,
    hby.kvy.cues for frames parsed by the Habery's own parser. Both are drained, and
    every other cue stays, in order."""
    def dhke_cue(cue):
        return cue.get('kin') in ('auxiliary', 'keystate')

    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'cues')
    grant = prepared_grant(pair)
    holder, issuer = pair.receiver.vault, pair.sender.vault
    holder.cues.append(dict(kin='before'))
    _query_to_holder(pair, grant)                          # mailbox doer -> vault.kvy -> vault.cues
    holder.cues.extend([dict(kin='keystate', aid='Eaid', sn=0), dict(kin='after')])
    assert any(cue.get('kin') == 'auxiliary' for cue in holder.cues)
    issuer.hby.kvy.cues.extend([dict(kin='first'), dict(kin='keystate', aid='Eaid', sn=0)])
    pair.sender.hby.psr.parse(ims=bytearray(_holder_round(pair, grant).reply.encode()))
    issuer.hby.kvy.cues.append(dict(kin='last'))
    assert any(cue.get('kin') == 'auxiliary' for cue in issuer.hby.kvy.cues)
    kept = {id(deck): [cue for cue in deck if not dhke_cue(cue)]
            for deck in (holder.cues, issuer.cues, issuer.hby.kvy.cues, holder.hby.kvy.cues)}
    holder.dhke.drain_cues()
    issuer.dhke.drain_cues()
    for deck in (holder.cues, issuer.cues, issuer.hby.kvy.cues, holder.hby.kvy.cues):
        assert list(deck) == kept[id(deck)]
    assert dict(kin='before') in holder.cues and dict(kin='last') in issuer.hby.kvy.cues


def test_derived_blinder_miss_under_forged_said_does_not_block_genuine_hit():
    with habbing.openHby(name='dhke-forged', temp=True, version=kering.Vrsn_2_0) as hby:
        db = LocksmithBaser(name='dhke-forged', temp=True)
        try:
            vault = SimpleNamespace(db=db, hby=hby)
            salt = Salter()
            genuine = SimpleNamespace(regid='Ereg', israid='Eissuer', said=Diger(ser=b'genuine').qb64)
            forged = SimpleNamespace(regid='Ereg', israid='Eissuer', said=Diger(ser=b'forged').qb64)
            blinder = Blinder.blind(salt=salt.qb64, sn=1, acdc=genuine.said, state='issued')
            update = SimpleNamespace(sad={'b': blinder.said, 'n': '1'})
            db.dhke.put(('Ereg', 'Exid', 'issuee'), DhkeRound(role='issuee', grant='Exid', peer='Eissuer',
                                                              salt=auxiliary.seal_salt(vault, salt)))
            assert auxiliary.derived_blinders(vault, forged, [update], set()) == []   # an escrowed forgery
            found = auxiliary.derived_blinders(vault, genuine, [update], set())
            assert [proof.said for proof in found] == [blinder.said]
        finally:
            db.close()


def _stale_issuer_setup(ipex_vaults, monkeypatch, fast_dhke, prefix):
    """A real issuer round with a fake round ahead of it, whose job runs first."""
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, prefix)
    grant = _send_grant(pair, network)
    keys = (pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUER)
    pair.sender.vault.db.dhke.put(('0fakereg', 'Efakexid', auxiliary.ISSUER),
                                  DhkeRound(role='issuer', grant='Efakegrant', peer=pair.holder.pre, sk_cipher='Ofake'))
    return network, pair, grant, keys


@pytest.mark.parametrize('due', ['first', 'resend'])
def test_establish_between_jobs_keeps_salt_and_deleted_key(ipex_vaults, monkeypatch, fast_dhke, due):
    network, pair, grant, keys = _stale_issuer_setup(ipex_vaults, monkeypatch, fast_dhke, f'stale-{due}')
    db = pair.sender.vault.db
    record = db.dhke.get(keys)
    assert record.sk_cipher and not record.salt
    record.query_sent_at = 0.0 if due == 'first' else 1.0       # stamp now, or resend now
    db.dhke.pin(keys, record)
    reply = _holder_round(pair, grant).reply.encode()
    real_issuer = fast_dhke.DhkeDoer._issuer

    def establish_during_delivery():
        _deliver_ipex(pair.sender.vault, reply)                 # the real _establish for the next round
        # keripy's in-memory reply is gone after a restart or a clear, so it cannot guard the round.
        pair.sender.vault.auxiliary.clear(grant)
        yield 0.0
        yield 0.0

    def issuer(self, xid, entries):
        if xid == 'Efakexid':
            return establish_during_delivery()
        return real_issuer(self, xid, entries)
    monkeypatch.setattr(fast_dhke.DhkeDoer, '_issuer', issuer)
    for job in pair.sender.vault.dhke.jobs():                    # as dhkeDo runs them
        try:
            for _ in job:
                pass
        except Exception:
            pass
    after = db.dhke.get(keys)
    assert after.salt and after.sk_cipher == ''


def test_reply_marked_sent_between_jobs_stays_sent(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'stale-holder')
    grant = _send_grant(pair, network)
    vault = pair.receiver.vault
    vault.db.dhke.put(('0fakereg', 'Efakexid', auxiliary.ISSUEE),
                      DhkeRound(role='issuee', grant='Efakegrant', peer=pair.issuer.pre, reply='reply'))
    assert not _holder_round(pair, grant).reply_sent
    real_holder = fast_dhke.DhkeDoer._holder
    delivered = []

    def carried_by_admit():
        auxiliary.mark_replies_sent(vault, grant.said)          # what SendIpexDoer does for an Admit
        yield 0.0

    def holder(self, grant_said, entries):
        if grant_said == 'Efakegrant':
            return carried_by_admit()
        return real_holder(self, grant_said, entries)

    def deliver(doer, vault, hab, recipient, stream, *, reply=True, timeout=30.0):
        delivered.append(recipient)
        yield 0.0
    monkeypatch.setattr(fast_dhke.DhkeDoer, '_holder', holder)
    monkeypatch.setattr(ipexing, 'deliver', deliver)
    for job in vault.dhke.jobs():
        for _ in job:
            pass
    after = _holder_round(pair, grant)
    assert after.reply_sent and after.attempts == 0 and delivered == []


def test_cleanup_does_not_reparse_accepted_credentials_each_pass(ipex_vaults, monkeypatch):
    from keri.peer import exchanging
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'reparse')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    kept = (pair.regk, 'Ekeptxid', auxiliary.ISSUEE)
    pair.receiver.vault.db.dhke.put(kept, DhkeRound(role='issuee', grant='Egonegrant',
                                                    peer=pair.issuer.pre, reply='reply'))
    parses = []
    real_load = exchanging.loadParsedNestedSubstreams

    def counting(hby, said):
        parses.append(said)
        return real_load(hby, said)
    monkeypatch.setattr(exchanging, 'loadParsedNestedSubstreams', counting)
    pair.receiver.vault.dhke.cleanup()
    assert parses and pair.receiver.vault.db.dhke.get(kept).reply_sent
    first = len(parses)
    pair.receiver.vault.dhke.cleanup()
    assert len(parses) == first                                  # nothing new was accepted
    assert pair.receiver.vault.db.dhke.get(kept) is not None


def test_cleanup_closes_issuer_round_without_its_grant(ipex_vaults, caplog):
    app = ipex_vaults('orphan')
    keys = ('Eorphanreg', 'Eorphanxid', auxiliary.ISSUER)
    app.vault.db.dhke.put(keys, DhkeRound(role='issuer', grant='Emissinggrant', peer='Eholder', sk_cipher='Oorphan'))
    with caplog.at_level(logging.WARNING, logger='locksmith.core.dhke'):
        app.vault.dhke.cleanup()
        app.vault.dhke.cleanup()
    assert app.vault.db.dhke.get(keys).sk_cipher == ''
    assert sum('Emissinggrant' in message for message in caplog.messages) == 1


def test_failing_query_build_backs_off(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'buildfail')
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, q, k: None)
    clock = [1_000_000.0]
    monkeypatch.setattr(fast_dhke, 'now', lambda: clock[0])
    grant = _send_grant(pair, network)
    _run(network, pair.sender, turns=8)                          # first pass stamps query_sent_at
    builds = []

    def broken(vault, hab, grant):
        builds.append(grant.said)
        raise kering.ValidationError('query build failed')
    monkeypatch.setattr(auxiliary, 'issuer_query', broken)
    clock[0] += fast_dhke.DhkeDoer.ResendDelays[0] + 1
    _run(network, pair.sender, turns=8)
    assert _issuer_round(pair, grant).attempts == 1
    assert len(builds) == 1                                      # backed off, not retried every pass


def test_failing_rearm_after_restart_backs_off(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'rearmfail')
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, q, k: None)
    clock = [1_000_000.0]
    monkeypatch.setattr(fast_dhke, 'now', lambda: clock[0])
    grant = _send_grant(pair, network)
    _run(network, pair.sender, turns=8)                          # first pass stamps query_sent_at
    pair.sender.close_vault()
    pair.sender = network.add(ipex_vaults('rearmfail-issuer'))
    assert (auxiliary.exchange_id(grant), '/ipex/dhke') not in pair.sender.vault.auxiliary.requests
    builds = []

    def broken(vault, hab, grant):
        builds.append(grant.said)
        raise kering.ValidationError('query build failed')
    monkeypatch.setattr(auxiliary, 'issuer_query', broken)
    _run(network, pair.sender, turns=8)                          # keripy is not armed after the restart
    assert len(builds) == 1 and _issuer_round(pair, grant).attempts == 1
    for _ in range(3):                                           # still inside wait(1)
        clock[0] += 10
        _run(network, pair.sender, turns=8)
    assert len(builds) == 1
    clock[0] += fast_dhke.DhkeDoer.wait(1)
    _run(network, pair.sender, turns=8)
    assert len(builds) == 2 and _issuer_round(pair, grant).attempts == 2
    clock[0] += 10
    _run(network, pair.sender, turns=8)
    assert len(builds) == 2


def _revoke_and_sync(pair):
    doer = credentialing.RevokeCredentialDoer(pair.sender, pair.said)
    doing.Doist(doers=[doer], tock=0.03125, limit=31).do()
    assert doer.done and not doer.deeds
    update = pair.sender.vault.rgy.store.event(pair.sender.vault.db.issued.get((pair.said,)).update)
    _deliver_ipex(pair.receiver.vault, pair.issuer.replay(gvrsn=kering.Vrsn_2_0))
    pair.receiver.vault.rgy.store.accept(pair.regk, 2, update)
    return update


def test_holder_sees_revoked_after_dhke_and_after_reopen(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'revoked')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    assert credentialing.credential(pair.receiver.vault, pair.said)['status']['et'] == 'issued'
    _revoke_and_sync(pair)
    assert credentialing.credential(pair.sender.vault, pair.said)['status']['et'] == 'revoked'
    assert credentialing.credential(pair.receiver.vault, pair.said)['status']['et'] == 'revoked'
    pair.receiver.close_vault()
    reopened = ipex_vaults('revoked-holder')
    assert credentialing.credential(reopened.vault, pair.said)['status']['et'] == 'revoked'


def test_revocation_without_salt_still_revokes_and_warns(ipex_vaults, monkeypatch, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'nosalt')
    monkeypatch.setattr(auxiliary, 'issuer_applicable', lambda *a: False)  # an issuer without DHKE
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    # credentialing logs through a hio ogler logger: propagate=False, level CRITICAL. caplog's
    # handler sits on the root logger, so attach it to this logger directly.
    level = credentialing.logger.level
    credentialing.logger.addHandler(caplog.handler)
    credentialing.logger.setLevel(logging.WARNING)
    try:
        _revoke_and_sync(pair)
    finally:
        credentialing.logger.removeHandler(caplog.handler)
        credentialing.logger.setLevel(level)
    assert 'without a shared salt' in caplog.text
    assert credentialing.credential(pair.sender.vault, pair.said)['status']['et'] == 'revoked'
    status = credentialing.credential(pair.receiver.vault, pair.said)['status']
    assert status['et'] == 'unknown' and status['reason'] == 'no_shared_salt'
    sent = credentialing.credential(pair.sender.vault, pair.said, grant_said=grant.said)['status']
    assert 'reason' not in sent                  # the issuer's view of its own Grant


def test_foreign_issuer_round_is_ignored(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'planted')
    monkeypatch.setattr(auxiliary, 'issuer_applicable', lambda *a: False)  # an issuer without DHKE
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    _revoke_and_sync(pair)
    # A round any Grant sender could plant by naming this registry in its own Grant.
    planted = (pair.regk, 'Eplanted', auxiliary.ISSUEE)
    pair.receiver.vault.db.dhke.put(planted, auxiliary.DhkeRound(
        role='issuee', grant='Eplanted', peer=pair.holder.pre,
        salt=auxiliary.seal_salt(pair.receiver.vault, Salter())))
    status = credentialing.credential(pair.receiver.vault, pair.said)['status']
    assert status['et'] == 'unknown' and status['reason'] == 'no_shared_salt'
    assert pair.receiver.vault.db.dhke.get(planted).derived == {}


def _blinded_with(pair, update, issuer_round):
    """True when the issuer blinded this revocation update with the salt of ``issuer_round``."""
    salt = auxiliary.open_salt(pair.sender.vault, issuer_round.salt).qb64
    return Blinder.unblind(said=update.sad['b'], acdc=pair.said, states=['revoked'],
                           salt=salt, sn=Number(numh=update.sad['n']).num) is not None


def test_regrant_after_spurn_uses_newest_salt(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'regrant')
    first = _send_grant(pair, network)
    _run(network, pair.receiver, pair.sender)           # reply delivered by DhkeDoer
    ipexing.respond(pair.receiver.vault, first.said, 'Spurn')
    _run(network, pair.receiver, pair.sender)
    second = _send_grant(pair, network)
    _accept(pair, second, network)
    assert _issuer_round(pair, first).salt and _issuer_round(pair, second).salt
    newest = auxiliary.issuer_salt(pair.sender.vault, pair.regk).qb64
    assert newest == auxiliary.open_salt(pair.sender.vault, _issuer_round(pair, second).salt).qb64
    update = _revoke_and_sync(pair)
    assert _blinded_with(pair, update, _issuer_round(pair, second))
    assert not _blinded_with(pair, update, _issuer_round(pair, first))
    assert credentialing.credential(pair.receiver.vault, pair.said)['status']['et'] == 'revoked'


def test_derived_blinders_are_deduplicated(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'dedup')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    update = _revoke_and_sync(pair)
    held = _holder_round(pair, grant)
    twin = auxiliary.DhkeRound(role='issuee', grant='Etwin', peer=held.peer, salt=held.salt)
    pair.receiver.vault.db.dhke.put((pair.regk, 'Etwin', 'issuee'), twin)
    acdc = credentialing.SerderACDC(sad=credentialing.credential(pair.receiver.vault, pair.said)['sad'])
    proofs = auxiliary.derived_blinders(pair.receiver.vault, acdc, [update], set())
    assert [proof.said for proof in proofs] == [update.sad['b']]
    assert auxiliary.derived_blinders(pair.receiver.vault, acdc, [update], set())[0].said == update.sad['b']
    assert auxiliary.derived_blinders(pair.receiver.vault, acdc, [update], {update.sad['b']}) == []


def test_deleting_received_credential_forgets_its_salts(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'forget')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    assert auxiliary.issuee_rounds(pair.receiver.vault, pair.regk, pair.issuer.pre)
    assert credentialing.delete_credential(pair.receiver.vault, pair.said, received=True)
    assert auxiliary.issuee_rounds(pair.receiver.vault, pair.regk, pair.issuer.pre) == []


def test_spurned_newer_grant_does_not_take_the_admitted_grants_salt(ipex_vaults, monkeypatch, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'readmit')
    older = _send_grant(pair, network)
    _run(network, pair.receiver, pair.sender)           # reply delivered by DhkeDoer
    newer = _send_grant(pair, network)
    _run(network, pair.receiver, pair.sender)
    assert _issuer_round(pair, older).salt and _issuer_round(pair, newer).salt
    ipexing.respond(pair.receiver.vault, newer.said, 'Spurn')
    _run(network, pair.receiver, pair.sender)
    assert _holder_round(pair, newer) is None            # pruned: no accepted credential used it yet
    _accept(pair, older, network)
    update = _revoke_and_sync(pair)
    assert _blinded_with(pair, update, _issuer_round(pair, older))
    assert credentialing.credential(pair.receiver.vault, pair.said)['status']['et'] == 'revoked'


def test_unreadable_salt_does_not_block_revocation(ipex_vaults, monkeypatch, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'badsalt')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    assert _issuer_round(pair, grant).salt

    secret = Salter().qb64

    def unreadable(vault, regk):
        raise leaky_error(secret)

    monkeypatch.setattr(auxiliary, 'issuer_salt', unreadable)
    level = credentialing.logger.level
    credentialing.logger.addHandler(caplog.handler)
    credentialing.logger.setLevel(logging.WARNING)
    try:
        doer = credentialing.RevokeCredentialDoer(pair.sender, pair.said)
        doing.Doist(doers=[doer], tock=0.03125, limit=31).do()
    finally:
        credentialing.logger.removeHandler(caplog.handler)
        credentialing.logger.setLevel(level)
    assert credentialing.credential(pair.sender.vault, pair.said)['status']['et'] == 'revoked'
    assert 'without a shared salt' in caplog.text
    assert 'Credential revocation failed' not in caplog.text
    assert f'The shared salt for {pair.said} could not be read: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_unreadable_holder_round_degrades_to_unknown(ipex_vaults, monkeypatch, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'badround')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    _revoke_and_sync(pair)
    secret = Salter().qb64

    def undecryptable(vault, stored):
        raise leaky_error(secret)

    monkeypatch.setattr(auxiliary, 'open_salt', undecryptable)
    with debug_capture(caplog):
        listed = credentialing.credentials(pair.receiver.vault, received=True)
    assert [entry['status']['et'] for entry in listed] == ['unknown']
    assert f'Derived registry proofs for {pair.said} could not be read: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_received_credential_whose_view_crashes_can_be_deleted(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'crashdel')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)

    def crash(vault, nest):
        raise RuntimeError('unreadable evidence')

    monkeypatch.setattr(credentialing, 'authentication', crash)
    assert credentialing.delete_credential(pair.receiver.vault, pair.said, received=True)
    assert pair.receiver.vault.db.accepted.get((pair.said,)) is None
    assert auxiliary.issuee_rounds(pair.receiver.vault, pair.regk, pair.issuer.pre) == []


def test_unreadable_grant_still_deletes_and_keeps_salts(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'nogrant')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)

    def unreadable(hby, said):
        raise RuntimeError('corrupt Grant')

    monkeypatch.setattr(credentialing.exchanging, 'loadParsedNestedSubstreams', unreadable)
    assert credentialing.delete_credential(pair.receiver.vault, pair.said, received=True)
    assert pair.receiver.vault.db.accepted.get((pair.said,)) is None
    assert auxiliary.issuee_rounds(pair.receiver.vault, pair.regk, pair.issuer.pre)


def test_deleting_keeps_salts_another_accepted_credential_uses(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'sibling')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    # A non-Locksmith issuer can put several credentials in one registry.
    monkeypatch.setattr(auxiliary, 'accepted_registries', lambda vault: {pair.regk})
    assert credentialing.delete_credential(pair.receiver.vault, pair.said, received=True)
    assert auxiliary.issuee_rounds(pair.receiver.vault, pair.regk, pair.issuer.pre)


def _keripy_issuer(hby, rgy, holder, ax=None):
    """A plain keripy issuer: its registry inception anchored, and a Grant sent before sn=1 exists."""
    issuer = hby.makeHab(name='issuer')
    issuer_aux = loadHandlers(hby, hby.exc, Mock(), rgy=rgy)
    rip = regcept(israid=issuer.pre)
    acdc = acdcmap(israid=issuer.pre, iseaid=holder.pre, regid=rip.said,
                   attribute=dict(d='', role='member'))
    issuer.interact(data=[dict(i=rip.said, s='0', d=rip.said)])
    grant, atc = ipexGrant(issuer, holder.pre, 'Issue', origin=acdc, ax=ax)
    return issuer, issuer_aux, rip, acdc, grant, atc


@pytest.mark.parametrize('ax', [None, [True]], ids=['plain', 'ax'])
def test_variant_b_grant_from_keripy_issuer_is_accepted(ipex_vaults, monkeypatch, caplog, ax):
    holder_app = ipex_vaults(f'vb-holder-{bool(ax)}')
    vault = holder_app.vault
    holder = holder_app.hby.makeHab(name='holder')
    payloads = record_payloads(monkeypatch)
    # Log hygiene on the variant-B path too, where DhkeDoer passes derived blinders to retryGrant.
    with debug_capture(caplog), habbing.openHby(name=f'vb-issuer-{bool(ax)}', temp=True, version=kering.Vrsn_2_0) as issuer_hby, \
            closing(Regery(hby=issuer_hby, name=issuer_hby.name, temp=True)) as issuer_rgy:
        issuer, issuer_aux, rip, acdc, grant, atc = _keripy_issuer(issuer_hby, issuer_rgy, holder, ax)
        issuer_hby.psr.parse(ims=bytearray(holder.replay(gvrsn=kering.Vrsn_2_0)))
        _deliver_ipex(vault, issuer.replay(gvrsn=kering.Vrsn_2_0))
        issuer_rgy.store.accept(rip.said, 0, rip)
        issuer_hby.psr.parseOneBare(ims=bytearray(grant.raw) + atc, framed=False)
        _deliver_ipex(vault, bytes(grant.raw) + bytes(atc))
        assert grant.said in vault.auxiliary.grants          # escrowed, no proof yet
        # With AX, escrow keeps the issuer's source seal (ests); the retry must re-verify it.
        assert bool(list(vault.hby.db.ests.getTopItemIter(keys=(grant.said, '')))) is bool(ax)

        def upkeep_pass():
            # What each DhkeDoer pass runs. No try raises here, so backoff never applies and
            # every call goes through the (registry updates, issuee rounds) change detection.
            vault.dhke.finish_pending_grants()
            if grant.said in vault.dhke.pending_heads:
                assert vault.dhke.pending_heads[grant.said][1:] == (0, None)

        upkeep_pass()
        assert not vault.exc.complete(grant.said)            # no salt, no sn=1

        public, private = pysodium.crypto_box_keypair()
        query, qatc = dhkeQuery(issuer, grant, {rip.said: Encrypter(raw=public)})
        _deliver_ipex(vault, bytes(query.raw) + bytes(qatc))
        held = vault.db.dhke.get((rip.said, grant.said, auxiliary.ISSUEE))
        assert held is not None and held.reply
        issuer_hby.psr.parseOneBare(ims=bytearray(held.reply.encode()), framed=False)
        reply, _ = issuer_aux.replies[(grant.said, '/ipex/dhke')]
        upkeep_pass()
        assert not vault.exc.complete(grant.said)            # salt, but no sn=1 yet

        # keripy's reference KDF (test_auxing.py), inline so a symmetric derive_salt bug cannot hide.
        shared = pysodium.crypto_box_beforenm(Encrypter(qb64=reply.ked['a']['pk'][rip.said]).raw, private)
        salt = Salter(raw=shared[:16])
        issued = Blinder.blind(salt=salt.qb64, sn=1, acdc=acdc.said, state='issued')
        bup = blindate(regid=rip.said, prior=rip.said, blid=issued.said, sn=1)
        issuer.interact(data=[dict(i=rip.said, s='1', d=bup.said)])
        _deliver_ipex(vault, issuer.replay(gvrsn=kering.Vrsn_2_0))
        vault.rgy.store.accept(rip.said, 0, rip)
        vault.rgy.store.accept(rip.said, 1, bup)
        upkeep_pass()                                        # the new TEL head changes the heads
        assert vault.exc.complete(grant.said)
        assert vault.hby.db.epse.get(keys=(grant.said,)) is None
        assert grant.said not in vault.auxiliary.grants

        sn = holder.kever.sn
        admit, admit_atc = ipexing.admit(vault, holder, grant.said)
        assert vault.exc.complete(admit.said)
        assert holder.kever.sn == sn + bool(ax)              # an AX Grant makes admit anchor the Admit
        assert credentialing.credential(vault, acdc.said)['status']['et'] == 'issued'

        # The keripy issuer accepts the Admit once its own Grant has the proof (as test_auxing.py does).
        issuer_rgy.store.accept(rip.said, 1, bup)
        issuer_aux.retryGrant(grant, blinders=[issued])
        assert issuer_hby.db.exns.get(keys=(grant.said,)) is not None
        issuer_hby.psr.parse(ims=bytearray(holder.replay(gvrsn=kering.Vrsn_2_0)))
        issuer_hby.psr.parseOneBare(ims=bytearray(admit.raw) + admit_atc, framed=False)
        assert issuer_hby.db.exns.get(keys=(admit.said,)) is not None
        assert issuer_hby.db.erpy.get(keys=(grant.said,)).qb64 == admit.said
    held = vault.db.dhke.get((rip.said, grant.said, auxiliary.ISSUEE))
    derived = [auxiliary.open_blinder(vault, value) for value in held.derived.values() if value]
    assert [proof.qb64 for proof in derived] == [issued.qb64]     # the check below is not vacuous
    secrets = [salt.qb64, auxiliary.open_salt(vault, held.salt).qb64, issued,
               Matter(raw=private, code=MtrDex.X25519_Private).qb64]
    assert_no_secret(secrets, caplog.text, *payloads)


def test_variant_b_grant_expires_without_proof(ipex_vaults, monkeypatch):
    clock = [helping.nowUTC()]
    start = clock[0]
    monkeypatch.setattr(helping, 'nowUTC', lambda: clock[0])
    holder_app = ipex_vaults('vbx-holder')
    vault = holder_app.vault
    holder = holder_app.hby.makeHab(name='holder')
    with habbing.openHby(name='vbx-issuer', temp=True, version=kering.Vrsn_2_0) as issuer_hby, \
            closing(Regery(hby=issuer_hby, name=issuer_hby.name, temp=True)) as issuer_rgy:
        issuer, _, _, _, grant, atc = _keripy_issuer(issuer_hby, issuer_rgy, holder)
        _deliver_ipex(vault, issuer.replay(gvrsn=kering.Vrsn_2_0))
        _deliver_ipex(vault, bytes(grant.raw) + bytes(atc))
        assert grant.said in vault.auxiliary.grants
        assert vault.hby.db.epse.get(keys=(grant.said,)) is not None

        # Past keripy's generic TimeoutPSE (10 s) but inside the 300 s grantProofTimeout.
        clock[0] = start + timedelta(seconds=299)
        _retry_ipex(vault)
        assert grant.said in vault.auxiliary.grants
        assert vault.hby.db.epse.get(keys=(grant.said,)) is not None

        clock[0] = start + timedelta(seconds=301)
        _retry_ipex(vault)
        assert grant.said not in vault.auxiliary.grants
        assert vault.hby.db.epse.get(keys=(grant.said,)) is None


def test_no_secret_reaches_the_logs(ipex_vaults, monkeypatch, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'logs')
    keys = []
    real_keypair = auxiliary.pysodium.crypto_box_keypair

    def capture_keypair():
        pk, sk = real_keypair()
        keys.append(Matter(raw=sk, code=MtrDex.X25519_Private).qb64)   # issuer and holder keys
        return pk, sk
    monkeypatch.setattr(auxiliary.pysodium, 'crypto_box_keypair', capture_keypair)
    payloads = record_payloads(monkeypatch)
    with debug_capture(caplog) as loggers:
        grant = _send_grant(pair, network)
        _accept(pair, grant, network)
        _revoke_and_sync(pair)
        assert credentialing.credential(pair.receiver.vault, pair.said)['status']['et'] == 'revoked'
        # Nothing created or reset a logger mid-run (a lazy ogler.getLogger() call would put
        # a logger back to CRITICAL and strip caplog's handler): the capture held throughout.
        assert _debug_loggers() == loggers
        assert all(logger.level == logging.DEBUG and caplog.handler in logger.handlers for logger in loggers)
    held, issued = _holder_round(pair, grant), _issuer_round(pair, grant)
    assert any(held.derived.values())                       # the derived-blinder check is not vacuous
    assert len(keys) == 2                                   # one issuer and one holder X25519 key
    secrets = [*keys,
               auxiliary.open_salt(pair.receiver.vault, held.salt).qb64,
               auxiliary.open_salt(pair.sender.vault, issued.salt).qb64,
               *(auxiliary.open_blinder(pair.receiver.vault, value)
                 for value in held.derived.values() if value)]
    assert 'Emitting doer_event: Dhke' in caplog.text       # positive control: Locksmith capture works
    # Positive control: keripy DEBUG text (eventing.py:3723 at the pin) reached the capture
    # through the shared ogler logger. keripy's exchange DEBUG lines are on failure paths only.
    assert any(record.name == 'hio.help.ogling' and record.levelno == logging.DEBUG
               and record.getMessage().startswith('Event Body=') for record in caplog.records)
    assert len(secrets) >= 5
    # qb64, plus the raw bytes in hex and repr form (secret_forms).
    assert_no_secret(secrets, caplog.text, *payloads)


def test_query_after_admit_is_rejected(ipex_vaults, monkeypatch):
    from keri.acdc import auxing
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'late')
    grant = _send_grant(pair, network)
    stream = auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)   # byte-identical rebuild
    assert stream in [msg for pre, msg in network.sent if pre == pair.holder.pre][0]
    _accept(pair, grant, network)
    before = list(pair.receiver.vault.db.dhke.getTopItemIter())
    _deliver_ipex(pair.receiver.vault, stream)
    assert list(pair.receiver.vault.db.dhke.getTopItemIter()) == before
    assert (auxiliary.exchange_id(grant), auxing.DHKE_ROUTE) not in pair.receiver.vault.auxiliary.requests
    with pytest.raises(kering.ValidationError, match='require a live Grant'):
        auxing.dhkeQuery(pair.issuer, grant, {pair.regk: _issuer_round(pair, grant).pk})


def test_reply_without_pending_query_is_ignored(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'orphan')
    grant = prepared_grant(pair)
    _query_to_holder(pair, grant)
    pair.sender.vault.auxiliary.clear(grant)
    # Remove the stored round as well: with it, processReply would re-arm the query (Task 10).
    pair.sender.vault.db.dhke.rem(keys=(pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUER))
    before = list(pair.sender.vault.db.dhke.getTopItemIter())
    _deliver_ipex(pair.sender.vault, _holder_round(pair, grant).reply.encode())
    assert list(pair.sender.vault.db.dhke.getTopItemIter()) == before
    assert (auxiliary.exchange_id(grant), '/ipex/dhke') not in pair.sender.vault.auxiliary.replies


def test_reply_and_admit_in_one_frame(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'oneframe')
    grant = prepared_grant(pair)
    _query_to_holder(pair, grant)
    admit, atc = ipexing.admit(pair.receiver.vault, pair.holder, grant.said)
    frame = _holder_round(pair, grant).reply.encode() + bytes(admit.raw) + bytes(atc)
    _deliver_ipex(pair.sender.vault, frame)
    record = _issuer_round(pair, grant)
    assert record.salt and not record.sk_cipher                # established, and the round is closed
    assert pair.sender.vault.exc.complete(admit.said)        # the Admit in the same frame was processed


def test_foreign_signer_query_is_rejected(ipex_vaults, monkeypatch):
    from keri.acdc import auxing
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'foreign')
    grant = prepared_grant(pair)
    xid = auxiliary.exchange_id(grant)
    # A third vault, so _makeMessage stores the forged query in its own handler, not the issuer's.
    stranger = network.add(ipex_vaults('foreign-stranger')).hby.makeHab(name='stranger')
    for vault in (pair.receiver.vault, pair.sender.vault):
        _deliver_ipex(vault, stranger.replay(gvrsn=kering.Vrsn_2_0))   # so rejection is not a missing KEL
    forged = {pair.regk: Encrypter(raw=pysodium.crypto_box_keypair()[0]).qb64}
    query, qatc = auxing._makeMessage(stranger, auxing.DHKE_ROUTE, dict(x=xid, pk=forged),
                                      kering.Ilks.qry, kind=kering.Kinds.json)
    _deliver_ipex(pair.receiver.vault, bytes(query.raw) + bytes(qatc))
    assert _holder_round(pair, grant) is None
    assert (xid, auxing.DHKE_ROUTE) not in pair.receiver.vault.auxiliary.requests
    auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)       # the genuine query is pending
    reply, ratc = auxing._makeMessage(stranger, auxing.DHKE_ROUTE, dict(x=xid, pk=forged),
                                      kering.Ilks.rpy, kind=kering.Kinds.json)
    _deliver_ipex(pair.sender.vault, bytes(reply.raw) + bytes(ratc))
    record = _issuer_round(pair, grant)
    assert record.sk_cipher and record.salt == ''
    assert (xid, auxing.DHKE_ROUTE) not in pair.sender.vault.auxiliary.replies


def test_wrong_registry_map_is_rejected(ipex_vaults, monkeypatch):
    from keri.acdc import auxing
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'wrongmap')
    grant = prepared_grant(pair)
    xid = auxiliary.exchange_id(grant)
    other = Diger(ser=b'not-this-registry').qb64
    # Every issued registry plus one more, so only the "outside the Grant" check can reject it.
    wrong = {pair.regk: Encrypter(raw=pysodium.crypto_box_keypair()[0]).qb64,
             other: Encrypter(raw=pysodium.crypto_box_keypair()[0]).qb64}
    with pytest.raises(kering.ValidationError, match='DHKE includes a registry outside the direct issuance DAG'):
        auxing.dhkeQuery(pair.issuer, grant, wrong)
    # Signed by the real issuer, but built without the builder's registry check. No real round
    # exists in this test, so storing it in the issuer's handler collides with nothing.
    query, qatc = auxing._makeMessage(pair.issuer, auxing.DHKE_ROUTE, dict(x=xid, pk=wrong),
                                      kering.Ilks.qry, kind=kering.Kinds.json)
    _deliver_ipex(pair.receiver.vault, bytes(query.raw) + bytes(qatc))
    assert _holder_round(pair, grant) is None
    assert pair.receiver.vault.db.dhke.get((other, xid, auxiliary.ISSUEE)) is None
    assert (xid, auxing.DHKE_ROUTE) not in pair.receiver.vault.auxiliary.requests


def seed_raw_round(vault, keys, value):
    """Store a DHKE row as JSON, bypassing DhkeRound, as an older or newer Locksmith could."""
    vault.db.setVal(db=vault.db.dhke.sdb, key='.'.join(keys).encode(), val=json.dumps(value).encode())


def test_undecodable_round_blocks_nothing_and_leaks_nothing(ipex_vaults, monkeypatch, caplog, fast_dhke, qapp):
    from PySide6.QtWidgets import QWidget
    from locksmith.ui.vault.credentials.received.accept_grant import AcceptGrantDialog
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'undecodable')
    secret = Salter().qb64
    for app in (pair.sender, pair.receiver):
        for role in (auxiliary.ISSUER, auxiliary.ISSUEE):
            # Not a field mapping, so keripy's Komer would raise with the whole row in its message.
            seed_raw_round(app.vault, (pair.regk, 'Ebadxid', role), [secret, 'sk_cipher'])
    # A row from a newer Locksmith with an extra field: DhkeRound._der drops the field.
    newer = dict(role='issuee', grant='Enewergrant', peer=pair.issuer.pre, salt=Salter().qb64, renamed='x')
    seed_raw_round(pair.receiver.vault, ('Enewerreg', 'Enewerxid', auxiliary.ISSUEE), newer)
    kept = auxiliary.rounds(pair.receiver.vault, 'Enewerreg', auxiliary.ISSUEE)
    assert [(record.salt, record.peer_pk) for _, record in kept] == [(newer['salt'], '')]   # defaulted
    payloads = record_payloads(monkeypatch)
    with debug_capture(caplog):
        grant = _send_grant(pair, network)
        dialog = AcceptGrantDialog(app=pair.receiver, parent=QWidget(), grant_said=grant.said, save=False)
        assert dialog.admit_button.isEnabled()
        _accept(pair, grant, network)
        for app in (pair.sender, pair.receiver):               # DhkeDoer upkeep, as each pass runs it
            app.vault.dhke.cleanup()
            app.vault.dhke.drain_cues()
            app.vault.dhke.finish_pending_grants()
            list(app.vault.dhke.jobs())
        assert [entry['status']['et'] for entry in credentialing.credentials(pair.receiver.vault, received=True)] \
            == ['issued']
        _revoke_and_sync(pair)
        assert credentialing.credential(pair.receiver.vault, pair.said)['status']['et'] == 'revoked'
    issuer = _issuer_round(pair, grant)
    assert issuer.salt and not issuer.sk_cipher and _holder_round(pair, grant).reply_sent
    # Decoded, so cleanup could prune it: its Grant is gone and no accepted credential uses it.
    assert auxiliary.rounds(pair.receiver.vault, 'Enewerreg', auxiliary.ISSUEE) == []
    assert 'DHKE upkeep failed' not in caplog.text
    assert 'Skipping unreadable DHKE round' in caplog.text      # the bad rows were seen, by key only
    errors = [record.error for app in (pair.sender, pair.receiver)
              for _, record in app.vault.db.outbox.getTopItemIter()]
    assert_no_secret([secret], caplog.text, *payloads, *errors)


@pytest.mark.parametrize('helper, error', [
    ('issuer_applicable', RuntimeError), ('issuer_query', RuntimeError), ('issuer_query', kering.ValidationError),
    ('saved_replies', RuntimeError), ('mark_replies_sent', RuntimeError), ('mark_replies_sent', ValueError)])
def test_failing_dhke_helper_never_blocks_ipex_delivery(ipex_vaults, monkeypatch, caplog, helper, error):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, f'helper-{helper}-{error.__name__}')
    secret = Salter().qb64

    def broken(*args, **kwa):
        raise error(f'Invalid Base64 material = {secret}.')
    payloads = record_payloads(monkeypatch)
    with debug_capture(caplog):
        if helper in ('issuer_applicable', 'issuer_query'):
            monkeypatch.setattr(auxiliary, helper, broken)
            grant = _send_grant(pair, network)                 # still submitted, without the query
            assert pair.receiver.vault.exc.complete(grant.said)
            assert _holder_round(pair, grant) is None
        else:
            grant = _send_grant(pair, network)
            monkeypatch.setattr(auxiliary, helper, broken)
            admit = _accept(pair, grant, network)              # submitted, and the issuer has the Admit
            assert pair.receiver.vault.db.outbox.get((admit.said,)).attempts == 1   # never resent
    assert f': {error.__name__}' in caplog.text                # logged as its type only
    errors = [record.error for app in (pair.sender, pair.receiver)
              for _, record in app.vault.db.outbox.getTopItemIter()]
    assert_no_secret([secret], caplog.text, *payloads, *errors)


def test_failed_admit_delivery_leaves_the_reply_unsent(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'admitfail')
    grant = _send_grant(pair, network)

    def unreachable(doer, vault, hab, recipient, stream, *, reply=True, timeout=30.0):
        raise OSError('issuer unreachable')
        yield  # a generator, like deliver()
    monkeypatch.setattr(ipexing, 'deliver', unreachable)
    admit, _ = ipexing.admit(pair.receiver.vault, pair.holder, grant.said, send=True)
    network.run(pair.receiver, turns=8)
    assert pair.receiver.vault.db.outbox.get((admit.said,)).status == 'failed'
    assert not _holder_round(pair, grant).reply_sent


def leaky_error(secret):
    """keripy's Matter._exfil error for corrupt secret material quotes the material."""
    return kering.ConversionError(f'Invalid Base64 material = {secret}.')


def test_query_hook_failure_is_logged_by_type_and_not_raised(ipex_vaults, monkeypatch, caplog):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-query-error')
    grant = prepared_grant(pair)
    stream = auxiliary.issuer_query(pair.sender.vault, pair.issuer, grant)
    query = SerderKERI(raw=bytearray(stream))
    registries = {pair.regk: query.ked['q']['pk'][pair.regk]}
    # Called directly, not through the parser, which would swallow an escaping error. keripy's
    # vetting is not under test here, so its result is fixed.
    monkeypatch.setattr(auxiliary.auxing.AuxiliaryHandler, 'processQuery', lambda self, **kwa: registries)
    secret = Salter().qb64

    def corrupt(*args, **kwa):
        raise leaky_error(secret)
    monkeypatch.setattr(auxiliary, 'derive_salt', corrupt)
    with debug_capture(caplog):
        result = pair.receiver.vault.auxiliary.processQuery(serder=query, route=auxiliary.auxing.DHKE_ROUTE)
    assert result == registries
    assert _holder_round(pair, grant) is None
    assert 'DHKE reply could not be prepared: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_reply_hook_failure_is_logged_by_type_and_not_raised(ipex_vaults, monkeypatch, caplog):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-reply-error')
    grant = prepared_grant(pair)
    _query_to_holder(pair, grant)
    reply = SerderKERI(raw=bytearray(_holder_round(pair, grant).reply.encode()))
    registries = {pair.regk: reply.ked['a']['pk'][pair.regk]}
    monkeypatch.setattr(auxiliary.auxing.AuxiliaryHandler, 'processReply', lambda self, **kwa: registries)
    before = _issuer_round(pair, grant)
    secret = Salter().qb64

    def corrupt(vault, stored):
        raise leaky_error(secret)
    monkeypatch.setattr(auxiliary, 'open_key', corrupt)
    with debug_capture(caplog):
        result = pair.sender.vault.auxiliary.processReply(serder=reply, diger=None,
                                                          route=auxiliary.auxing.DHKE_ROUTE)
    assert result == registries
    after = _issuer_round(pair, grant)
    assert after.sk_cipher == before.sk_cipher and after.salt == ''      # still open, nothing stored
    assert 'DHKE reply could not be stored: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_rearm_failure_is_logged_by_type(ipex_vaults, monkeypatch, caplog):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-rearm-error')
    grant = prepared_grant(pair)
    _query_to_holder(pair, grant)
    pair.sender.vault.auxiliary.clear(grant)               # as after a restart
    secret = Salter().qb64

    def corrupt(vault, hab, grant):
        raise leaky_error(secret)
    monkeypatch.setattr(auxiliary, 'issuer_query', corrupt)
    with debug_capture(caplog):
        _deliver_ipex(pair.sender.vault, _holder_round(pair, grant).reply.encode())
    assert 'DHKE query could not be re-armed: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_dhke_doer_logs_failures_by_type_only(ipex_vaults, monkeypatch, caplog, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'doer-logs')
    grant = _send_grant(pair, network)                     # an open issuer round, an unsent holder reply
    issuer, holder = pair.sender.vault.dhke, pair.receiver.vault.dhke
    secret = Salter().qb64

    def corrupt(*args, **kwa):
        raise leaky_error(secret)

    def corrupt_delivery(*args, **kwa):
        raise leaky_error(secret)
        yield  # a generator, like deliver()
    acdc = SimpleNamespace(proto=kering.Protocols.acdc, regid=pair.regk, israid=pair.issuer.pre, said='Eacdc')
    escrowed = auxiliary.auxing.PendingGrant(SimpleNamespace(said='Eescrowed', sad={'ri': pair.holder.pre}),
                                             (SimpleNamespace(serder=acdc),), helping.nowUTC())
    with debug_capture(caplog):
        with monkeypatch.context() as patch:
            patch.setattr(ipexing, 'expiry_error', corrupt)
            issuer.cleanup()
        with monkeypatch.context() as patch:
            patch.setattr(fast_dhke.DhkeDoer, '_holder_grant_closed', corrupt)
            holder.cleanup()
        with monkeypatch.context() as patch:
            patch.setattr(fast_dhke.DhkeDoer, '_issuer', corrupt)
            list(issuer.jobs())
        with monkeypatch.context() as patch:
            patch.setattr(fast_dhke.DhkeDoer, '_holder', corrupt)
            list(holder.jobs())
        with monkeypatch.context() as patch:
            patch.setattr(auxiliary, 'issuer_query', corrupt)
            pair.sender.vault.auxiliary.clear(grant)       # keripy's round is gone, as after a restart
            list(issuer.jobs())
        with monkeypatch.context() as patch:
            patch.setattr(fast_dhke.DhkeDoer, 'cleanup', corrupt)
            network.run(pair.sender, turns=4)
        with monkeypatch.context() as patch:
            patch.setattr(ipexing, 'deliver', corrupt_delivery)
            network.run(pair.receiver, turns=4)
        with monkeypatch.context() as patch:
            patch.setattr(auxiliary, 'derived_blinders', corrupt)
            patch.setitem(pair.receiver.vault.auxiliary.grants, 'Eescrowed', escrowed)
            holder.finish_pending_grants()
        with monkeypatch.context() as patch:
            patch.setattr(auxiliary.exchanging, 'loadParsedNestedSubstreams', corrupt)
            patch.setattr(pair.receiver.vault.db.accepted, 'getTopItemIter',
                          lambda *args, **kwa: iter([(('Eaccepted',), SimpleNamespace(grant='Egrant'))]))
            auxiliary.accepted_registries(pair.receiver.vault)
    xid = auxiliary.exchange_id(grant)
    for message in (f'DHKE issuer round for Grant {grant.said} could not be closed',
                    f'DHKE holder rounds for Grant {grant.said} could not be pruned',
                    f'DHKE query for exchange {xid} could not be prepared',
                    f'DHKE reply for Grant {grant.said} could not be prepared',
                    f'DHKE query for exchange {xid} could not be re-armed; backing off',
                    'DHKE upkeep failed', 'DHKE delivery failed; it will be retried',
                    'Escrowed Grant Eescrowed could not be retried', 'Accepted credential Eaccepted could not be read'):
        assert f'{message}: ConversionError' in caplog.text, message
    assert 'Traceback' not in caplog.text
    assert_no_secret([secret], caplog.text)


def test_unreadable_holder_salts_do_not_block_admit(ipex_vaults, monkeypatch, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'admit-blinders')
    grant = _send_grant(pair, network)
    secret = Salter().qb64

    def corrupt(vault, grant):
        raise leaky_error(secret)
    monkeypatch.setattr(auxiliary, 'grant_blinders', corrupt)
    with debug_capture(caplog):
        _accept(pair, grant, network)                     # submitted, and the issuer has the Admit
    assert f'Derived registry proofs for Grant {grant.said} could not be read: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_failing_auxiliary_clear_does_not_block_a_local_admit(ipex_vaults, monkeypatch, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'admit-clear')
    grant = _send_grant(pair, network)
    secret = Salter().qb64

    def corrupt(hby, grant):
        raise leaky_error(secret)
    monkeypatch.setattr(ipexing.auxing, 'clearAuxiliary', corrupt)
    with debug_capture(caplog):
        admit, _ = ipexing.admit(pair.receiver.vault, pair.holder, grant.said)
    assert pair.receiver.vault.exc.complete(admit.said)
    assert pair.receiver.hby.db.erpy.get(keys=(grant.said,)).qb64 == admit.said
    assert f'Auxiliary state for Grant {grant.said} could not be cleared: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_issuer_applicable_skips_group_issuers_and_local_recipients(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'applicable')
    grant = prepared_grant(pair)
    assert auxiliary.issuer_applicable(pair.sender.vault, pair.issuer, grant)      # positive control
    with monkeypatch.context() as patch:
        # A real group needs multisig inception; treat the issuer's own Hab class as the group class.
        patch.setattr(auxiliary, 'GroupHab', type(pair.issuer))
        assert not auxiliary.issuer_applicable(pair.sender.vault, pair.issuer, grant)
    local = pair.sender.hby.makeHab(name='local-holder')
    said = _issue(pair.sender, pair.schema, local)
    local_grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, said, local.pre)
    ipexing.prepare(pair.sender.vault, pair.issuer, local_grant, atc)
    assert not auxiliary.issuer_applicable(pair.sender.vault, pair.issuer, local_grant)


def test_failing_dhke_cleanup_does_not_block_deletion(ipex_vaults, monkeypatch, caplog):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'delete-guard')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    secret = Salter().qb64

    def corrupt(*args, **kwa):
        raise leaky_error(secret)
    monkeypatch.setattr(auxiliary, 'accepted_registries', corrupt)
    with debug_capture(caplog):
        assert credentialing.delete_credential(pair.receiver.vault, pair.said, received=True)
    assert pair.receiver.vault.db.accepted.get((pair.said,)) is None
    assert f'DHKE rounds of {pair.said} could not be forgotten: ConversionError' in caplog.text
    assert_no_secret([secret], caplog.text)


def test_late_reply_to_an_older_grant_does_not_take_the_salt(monkeypatch):
    with habbing.openHby(name='dhke-late', temp=True, version=kering.Vrsn_2_0) as hby:
        db = LocksmithBaser(name='dhke-late', temp=True)
        try:
            vault = SimpleNamespace(db=db, hby=hby)
            monkeypatch.setattr(auxiliary, 'admitted', lambda vault, said: False)   # before any Admit
            older, newer = Salter(), Salter()
            # The newer Grant's round was answered first; the older Grant's reply arrived later.
            db.dhke.put(('Ereg', 'Eolder', 'issuer'), DhkeRound(
                role='issuer', grant='Eolder', peer='Eh', dt='2026-12-12T10:00:00.000000+00:00',
                salt=older.qb64, established_at='2026-12-12T12:00:00.000000+00:00'))
            db.dhke.put(('Ereg', 'Enewer', 'issuer'), DhkeRound(
                role='issuer', grant='Enewer', peer='Eh', dt='2026-12-12T11:00:00.000000+00:00',
                salt=newer.qb64, established_at='2026-12-12T11:30:00.000000+00:00'))
            chosen, _ = auxiliary.issuer_choice(vault, 'Ereg')
            assert chosen.grant == 'Enewer'
            assert auxiliary.issuer_salt(vault, 'Ereg').qb64 == newer.qb64
            assert auxiliary.issuer_dhke_state(vault, 'Ereg') == 'complete'
        finally:
            db.close()


def test_requery_with_new_issuer_keys_gets_a_fresh_reply(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'rekeyed')
    grant = prepared_grant(pair)
    _query_to_holder(pair, grant)
    first = _holder_round(pair, grant)
    assert first.peer_pk == _issuer_round(pair, grant).pk
    # The holder restarts, so keripy forgets the query; the issuer loses its rows and re-keys.
    pair.receiver.close_vault()
    pair.receiver = network.add(ipex_vaults('rekeyed-holder'))
    pair.sender.vault.auxiliary.clear(grant)
    pair.sender.vault.db.dhke.rem(keys=(pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUER))
    _query_to_holder(pair, grant)
    again, issuer = _holder_round(pair, grant), _issuer_round(pair, grant)
    assert again.peer_pk == issuer.pk != first.peer_pk
    assert again.pk != first.pk and again.reply != first.reply      # not the old reply replayed
    _deliver_ipex(pair.sender.vault, again.reply.encode())
    issuer = _issuer_round(pair, grant)
    assert (auxiliary.open_salt(pair.sender.vault, issuer.salt).qb64
            == auxiliary.open_salt(pair.receiver.vault, again.salt).qb64)


def test_reply_for_a_replaced_issuer_round_is_ignored(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'replaced')
    grant = prepared_grant(pair)
    _query_to_holder(pair, grant)                     # keripy holds the query with the first key
    keys = (pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUER)
    record = pair.sender.vault.db.dhke.get(keys)
    pk, sk = pysodium.crypto_box_keypair()            # the stored round no longer matches that query
    record.pk, record.sk_cipher = Encrypter(raw=pk).qb64, auxiliary.seal_key(pair.sender.vault, sk)
    pair.sender.vault.db.dhke.pin(keys, record)
    _deliver_ipex(pair.sender.vault, _holder_round(pair, grant).reply.encode())
    after = pair.sender.vault.db.dhke.get(keys)
    assert after.sk_cipher == record.sk_cipher and after.salt == ''


def test_grant_with_two_registries_establishes_a_salt_for_each(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'tworeg')
    chained = _issue(pair.sender, pair.schema, pair.holder, attributes={'LEI': 'CHAINED-VALUE'},
                     edges={'authority': {'n': pair.said, 's': pair.schema.said, 'o': 'NI2I'}})
    regk = credentialing.credential(pair.sender.vault, chained)['sad']['rd']
    for sn in (0, 1):
        pair.receiver.vault.rgy.store.accept(regk, sn, pair.sender.vault.rgy.store.seqEvent(regk, sn))
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, chained, pair.holder.pre)
    ipexing.submit(pair.sender.vault, pair.issuer, grant, atc)
    network.run(pair.sender)
    nests = exchanging.loadParsedNestedSubstreams(pair.sender.hby, grant.said)
    assert auxiliary.dhke_registries(grant, nests) == sorted([regk, pair.regk])
    xid = auxiliary.exchange_id(grant)
    held = {key: pair.receiver.vault.db.dhke.get((key, xid, auxiliary.ISSUEE)) for key in (regk, pair.regk)}
    assert all(record.salt and record.reply for record in held.values())
    assert held[regk].reply == held[pair.regk].reply                 # one reply covers both
    _accept(pair, grant, network)
    salts = {}
    for key in (regk, pair.regk):
        issuer = pair.sender.vault.db.dhke.get((key, xid, auxiliary.ISSUER))
        assert issuer.salt and not issuer.sk_cipher
        salts[key] = auxiliary.open_salt(pair.sender.vault, issuer.salt).qb64
        assert salts[key] == auxiliary.open_salt(pair.receiver.vault, held[key].salt).qb64
    assert salts[regk] != salts[pair.regk]                           # a fresh key pair per registry


def test_resent_grant_skips_the_query_once_its_rounds_are_closed(ipex_vaults, monkeypatch, caplog, fast_dhke):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'grant-retry')
    real_answer = auxiliary.LocksmithAuxiliaryHandler._answer
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', lambda self, q, k: None)
    grant = _send_grant(pair, network)
    built = []
    real_query = auxiliary.issuer_query

    def counting(vault, hab, grant):
        built.append(grant.said)
        return real_query(vault, hab, grant)
    monkeypatch.setattr(auxiliary, 'issuer_query', counting)
    ipexing.retry(pair.sender.vault, grant.said)                 # positive control: the round is open
    network.run(pair.sender)
    assert built == [grant.said]
    assert pair.sender.vault.db.outbox.get((grant.said,)).status == 'submitted'
    monkeypatch.setattr(auxiliary.LocksmithAuxiliaryHandler, '_answer', real_answer)
    _query_to_holder(pair, grant)                                # the holder answers now
    _deliver_ipex(pair.sender.vault, _holder_round(pair, grant).reply.encode())
    assert _issuer_round(pair, grant).salt and not _issuer_round(pair, grant).sk_cipher
    built.clear()
    ipexing.retry(pair.sender.vault, grant.said)
    with debug_capture(caplog):
        network.run(pair.sender)
    assert pair.sender.vault.db.outbox.get((grant.said,)).status == 'submitted'
    assert built == []
    assert 'DHKE query was not added' not in caplog.text


def test_deleting_a_credential_keeps_the_round_of_an_open_regrant(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'open-regrant')
    first = _send_grant(pair, network)
    _accept(pair, first, network)
    second = _send_grant(pair, network)                  # answered by the holder, not admitted yet
    assert _holder_round(pair, second) is not None
    assert credentialing.delete_credential(pair.receiver.vault, pair.said, received=True)
    assert _holder_round(pair, first) is None            # the deleted credential's own Grant
    assert _holder_round(pair, second) is not None       # an open Grant: cleanup() decides later
    _accept(pair, second, network)
    _revoke_and_sync(pair)
    assert credentialing.credential(pair.receiver.vault, pair.said)['status']['et'] == 'revoked'


def test_deleting_an_issued_credential_forgets_its_closed_issuer_rounds(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'issued-delete')
    grant = _send_grant(pair, network)
    _accept(pair, grant, network)
    db = pair.sender.vault.db
    assert _issuer_round(pair, grant).salt
    still_open = (pair.regk, 'Eopenxid', auxiliary.ISSUER)
    db.dhke.put(still_open, DhkeRound(role='issuer', grant='Eopengrant', peer=pair.holder.pre, sk_cipher='Oopen'))
    other = ('Eotherreg', 'Eotherxid', auxiliary.ISSUER)
    db.dhke.put(other, DhkeRound(role='issuer', grant='Eothergrant', peer=pair.holder.pre, salt=Salter().qb64))
    assert credentialing.delete_credential(pair.sender.vault, pair.said)
    assert db.issued.get((pair.said,)) is None
    assert _issuer_round(pair, grant) is None            # closed, in the deleted credential's registry
    assert db.dhke.get(still_open).sk_cipher == 'Oopen'  # open: cleanup() closes it first
    assert db.dhke.get(other) is not None                # another registry
