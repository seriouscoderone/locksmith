"""Locksmith's /ipex/dhke support: shared-salt store, key agreement and handler hooks."""
import logging

import pysodium
from keri import kering
from keri.acdc import auxing
from keri.core import Blinder, BlindState, BoundState, Encrypter, Number, Salter
from keri.core.signing import CiXAllQB64Dex, Matter, MtrDex

from locksmith.db.basing import DhkeRound

logger = logging.getLogger(__name__)

ISSUER, ISSUEE = 'issuer', 'issuee'


def exchange_id(grant):
    """The IPEX exchange identifier keripy uses to correlate auxiliary messages."""
    return grant.said if grant.ilk == kering.Ilks.xip else grant.sad.get('x', '')


def plain(vault):
    """True for a passcode-less vault, whose wallet secrets are stored unencrypted."""
    return not vault.hby.mgr.aeid


def seal_salt(vault, salt):
    return salt.qb64 if plain(vault) else vault.hby.mgr.encrypter.encrypt(prim=salt).qb64


def open_salt(vault, stored):
    return Salter(qb64=stored) if plain(vault) else vault.hby.mgr.decrypter.decrypt(qb64=stored)


def seal_key(vault, sk):
    key = Matter(raw=sk, code=MtrDex.X25519_Private)
    if plain(vault):
        return key.qb64
    return vault.hby.mgr.encrypter.encrypt(ser=key.qb64b, code=CiXAllQB64Dex.X25519_Cipher_QB64_L0).qb64


def open_key(vault, stored):
    if plain(vault):
        return Matter(qb64=stored).raw
    return Matter(qb64b=vault.hby.mgr.decrypter.decrypt(qb64=stored, bare=True)).raw


def seal_blinder(vault, blinder):
    """Cache form of a derived blinder: it reveals the update's state, so seal it like a salt."""
    if plain(vault):
        return blinder.qb64
    return vault.hby.mgr.encrypter.encrypt(ser=blinder.qb64b, code=CiXAllQB64Dex.X25519_Cipher_QB64_L0).qb64


def open_blinder(vault, stored):
    qb64 = stored if plain(vault) else vault.hby.mgr.decrypter.decrypt(qb64=stored, bare=True).decode()
    return Blinder(clan=BlindState, qb64=qb64)


def derive_salt(peer_pk, sk):
    """keripy's reference DHKE salt (tests/acdc/test_auxing.py:440-458), for interop."""
    return Salter(raw=pysodium.crypto_box_beforenm(Encrypter(qb64=peer_pk).raw, sk)[:16])


def dhke_registries(grant, nests):
    """Registries keripy requires in a DHKE round: every node issued by the Grant sender to its recipient."""
    issuee = grant.sad['ri']
    return sorted({nest.serder.regid for nest in nests
                   if nest.serder.regid and nest.serder.israid == grant.pre
                   and nest.serder.iseaid == issuee})


def rounds(vault, regk, role):
    """Stored rounds for one registry and role, as ((regk, xid, role), DhkeRound) pairs."""
    return [(keys, record) for keys, record in vault.db.dhke.getTopItemIter(keys=(regk,))
            if keys[2] == role]


def issuer_salt(vault, regk):
    """The shared salt from this wallet's newest established issuer round, or None."""
    established = [record for _, record in rounds(vault, regk, ISSUER) if record.salt]
    if not established:
        return None
    return open_salt(vault, max(established, key=lambda record: record.established_at).salt)


def nest_proofs(nest):
    """The blind-state proofs attached to one parsed credential substream."""
    return [Blinder(clan=clan, qb64=b''.join(part.qb64b for part in proof))
            for clan, groups in ((BlindState, nest.bsqs), (BoundState, nest.bsss))
            for proof in groups]


class LocksmithAuxiliaryHandler(auxing.AuxiliaryHandler):
    """keripy's in-memory auxiliary handler, bound to one Locksmith vault."""

    def __init__(self, hby, vault=None):
        super().__init__(hby)
        self.vault = vault
