"""Locksmith /ipex/dhke: store, key agreement, hooks, doer and end-to-end revocation."""
import logging

import pysodium
import pytest
from keri import kering
from keri.app import habbing
from keri.core import Blinder, Salter

from locksmith.core import auxiliary
from locksmith.db.basing import DhkeRound, LocksmithBaser
from dhke_harness import Network, issued_pair, prepared_grant
from test_keri_v2_compat import _deliver_ipex, ipex_vaults as ipex_vaults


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


def test_repeated_query_resends_saved_reply_without_new_keys(ipex_vaults, monkeypatch):
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'hook-repeat')
    grant = prepared_grant(pair)
    stream = _query_to_holder(pair, grant)
    first = _holder_round(pair, grant)
    first.reply_sent, first.attempts, first.query_sent_at = True, 2, 1_000_000.0
    pair.receiver.vault.db.dhke.pin((pair.regk, auxiliary.exchange_id(grant), auxiliary.ISSUEE), first)
    pair.receiver.close_vault()
    pair.receiver = network.add(ipex_vaults('hook-repeat-holder'))
    _deliver_ipex(pair.receiver.vault, stream)
    again = _holder_round(pair, grant)
    assert (again.pk, again.salt, again.reply) == (first.pk, first.salt, first.reply)
    assert not again.reply_sent and again.attempts == 0 and again.query_sent_at == 0.0


def test_group_holder_gets_no_round(ipex_vaults, monkeypatch):
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'hook-group')
    grant = prepared_grant(pair)
    from keri.app.habbing import GroupHab
    replies = []
    monkeypatch.setattr(auxiliary.auxing, 'dhkeReply', lambda *args, **kwa: replies.append(args))
    monkeypatch.setattr(pair.receiver.hby, 'habByPre',
                        lambda pre: GroupHab.__new__(GroupHab) if pre == pair.holder.pre else None)
    _query_to_holder(pair, grant)
    assert replies == []                      # the group check returned before any reply was built
    assert _holder_round(pair, grant) is None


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
    with caplog.at_level(logging.ERROR, logger='locksmith.core.auxiliary'):
        _query_to_holder(pair, grant)
    assert 'DHKE reply could not be prepared' in caplog.text
    assert (auxiliary.exchange_id(grant), '/ipex/dhke') in pair.receiver.vault.auxiliary.requests


def test_deliver_sends_one_stream_through_the_route(ipex_vaults, monkeypatch):
    from hio.base import doing as _doing
    from locksmith.core import ipexing
    network = Network(monkeypatch)
    pair = issued_pair(ipex_vaults, network, 'deliver')
    # A Grant the receiver has not seen: built and retained by the sender only.
    grant, atc = ipexing.grant(pair.sender.vault, pair.issuer, pair.said, pair.holder.pre)
    stream = bytes(ipexing.prepare(pair.sender.vault, pair.issuer, grant, atc))
    assert not pair.receiver.vault.exc.complete(grant.said)

    class Sender(_doing.DoDoer):
        def __init__(self):
            super().__init__(doers=[_doing.doify(self.go)])

        def go(self, tymth=None, tock=0.0, **kwa):
            self.wind(tymth)
            yield self.tock
            yield from ipexing.deliver(self, pair.sender.vault, pair.issuer, pair.holder.pre, stream)
            self.done = True

    sender = Sender()
    sender.done = False
    _doing.Doist(doers=[sender], tock=0.03125, limit=2.0).do()
    assert sender.done
    assert network.sent == [(pair.holder.pre, stream)]
    # The Network feeds the delivered stream to the receiver vault that owns the recipient.
    assert pair.receiver.vault.exc.complete(grant.said)


def test_deliver_closes_entered_children_when_enter_fails(ipex_vaults, monkeypatch):
    from hio.base import doing as _doing
    from locksmith.core import ipexing
    pair = issued_pair(ipex_vaults, Network(monkeypatch), 'deliver-enter')
    stream = bytes(pair.issuer.replay(gvrsn=kering.Vrsn_2_0))
    events = []

    class Child(_doing.Doer):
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

    class Sender(_doing.DoDoer):
        error = None

        def __init__(self):
            super().__init__(doers=[_doing.doify(self.go)])

        def go(self, tymth=None, tock=0.0, **kwa):
            self.wind(tymth)
            yield self.tock
            try:
                yield from ipexing.deliver(self, pair.sender.vault, pair.issuer, pair.holder.pre, stream)
            except OSError as ex:
                self.error = ex

    sender = Sender()
    _doing.Doist(doers=[sender], tock=0.03125, limit=1.0).do()
    assert isinstance(sender.error, OSError)
    assert events[0] == ('enter', 'first')
    assert ('exit', 'first') in events
