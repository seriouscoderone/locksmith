"""Locksmith /ipex/dhke: store, key agreement, hooks, doer and end-to-end revocation."""
import pysodium
import pytest
from keri import kering
from keri.app import habbing
from keri.core import Blinder, Salter

from locksmith.core import auxiliary
from locksmith.db.basing import DhkeRound, LocksmithBaser
from test_keri_v2_compat import ipex_vaults as ipex_vaults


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
