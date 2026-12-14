"""Locksmith's /ipex/dhke support: shared-salt store, key agreement and handler hooks.

keripy coupling. Beyond keripy's public DHKE builders and handler, this module and
``dhke.py`` rely on these keripy internals, checked at the pinned commit 58853b38:

- ``AuxiliaryHandler._grantForXid`` finds the live Grant a query answers (``_answer``).
- ``AuxiliaryHandler.requests`` is keyed ``(xid, route)`` and holds ``(query, nests)``.
  ``_rearm``, ``_establish`` and ``DhkeDoer._issuer`` read it.
- ``AuxiliaryHandler.grants`` maps a Grant SAID to ``PendingGrant(grant, nests, deadline)``.
  ``DhkeDoer`` reads ``.grant`` and ``.nests``. keripy stores those nests as ``asdict()``
  dicts when the Grant arrives in a live parse (``Parser.msgProcess`` receives
  ``asdict(exts)``), and as ``MsgParseDom`` objects when its escrow retry reloads them with
  ``loadParsedNestedSubstreams``. Both shapes occur, so ``DhkeDoer`` reads either, as
  keripy's own ``_grantContext`` does.
- Re-arming after a restart relies on ``dhkeQuery`` storing the query it builds, through
  ``_makeMessage`` and ``AuxiliaryHandler._storeRequest`` (``issuer_query``).
- ``hby.db.epse`` (Grants escrowed for proof) and ``hby.db.erpy`` (the reply to each
  exchange message).
- ``exchange_id`` repeats keripy's private ``_grantXid``, without its SAID check.
- The round store is read with ``LMDBer.getTopItemIter`` and ``getVal`` on the ``dhke.``
  Komer's ``sdb``, and decoded with ``helping.datify`` as Komer does (``round_items``).

Logging. keripy's ``ConversionError`` quotes corrupt key material, and Komer's decode
error quotes the whole row. So on any path that can touch a secret, DHKE code never calls
``logger.exception``; it logs a warning with ``type(ex).__name__`` only.
"""
import json
import logging
from collections.abc import Mapping

import pysodium
from keri import kering
from keri.acdc import auxing
from keri.app.habbing import GroupHab
from keri.core import Blinder, BlindState, BoundState, Encrypter, Number, Salter
from keri.core.signing import CiXAllQB64Dex, Matter, MtrDex
from keri.help import helping
from keri.peer import exchanging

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


_unreadable = set()  # keys of undecodable rows already logged in this process


def _read_round(raw):
    """(the stored row as a DhkeRound, None) or (None, why it cannot be decoded, by type only)."""
    try:
        record = helping.datify(DhkeRound, json.loads(bytes(raw).decode('utf-8')))
        if isinstance(record, DhkeRound):
            return record, ''
        return None, 'not a DHKE round'
    except Exception as ex:
        return None, type(ex).__name__


def _decode_round(keys, raw):
    """A stored row as a DhkeRound, or None (logged once, by key only) if it cannot be decoded.

    keripy's Komer raises on such a row with the whole row in its message, and in a
    passcode-less vault that row holds plaintext salts and keys. So rows are decoded here,
    one at a time, with keripy's helping.datify (which calls DhkeRound._der), the same
    way Komer decodes JSON.
    """
    record, error = _read_round(raw)
    if record is not None:
        return record
    if keys not in _unreadable:
        _unreadable.add(keys)
        logger.warning('Skipping unreadable DHKE round %s: %s', '.'.join(keys), error)
    return None


def round_items(vault, regk=None):
    """Every readable stored round, or those of one registry, as ((regk, xid, role), DhkeRound) pairs.

    An undecodable row is skipped, so it cannot hide the others or stop the caller. Every
    read of the round store goes through this function or ``_raw_round``.
    """
    store = vault.db.dhke
    top = f'{regk}{store.sep}'.encode() if regk else b''
    items = []
    for key, raw in vault.db.getTopItemIter(db=store.sdb, top=top):
        keys = tuple(bytes(key).decode('utf-8').split(store.sep))
        if (record := _decode_round(keys, raw)) is not None:
            items.append((keys, record))
    return items


def _raw_round(vault, keys):
    store = vault.db.dhke
    return vault.db.getVal(db=store.sdb, key=store.sep.join(keys).encode('utf-8'))


def get_round(vault, keys):
    """The stored round at (regk, xid, role), or None if there is none or it cannot be decoded."""
    raw = _raw_round(vault, keys)
    return _decode_round(tuple(keys), raw) if raw is not None else None


def _store_new_round(vault, keys, record):
    """Add a round, replacing an undecodable row at its key but never a readable round."""
    raw = _raw_round(vault, keys)
    error = _read_round(raw)[1] if raw is not None else ''
    if not error:
        vault.db.dhke.put(keys, record)
        return
    vault.db.dhke.pin(keys, record)
    logger.warning('Replacing unreadable DHKE round %s: %s', '.'.join(keys), error)


def rounds(vault, regk, role):
    """Stored rounds for one registry and role, as ((regk, xid, role), DhkeRound) pairs."""
    return [(keys, record) for keys, record in round_items(vault, regk) if keys[2] == role]


def admitted(vault, grant_said):
    """True when this wallet holds an /ipex/admit reply to the Grant (keripy's erpy index)."""
    response = vault.hby.db.erpy.get(keys=(grant_said,))
    answer = vault.hby.db.exns.get(keys=(response.qb64,)) if response is not None else None
    return answer is not None and answer.route == '/ipex/admit'


def issuer_choice(vault, regk):
    """(the established issuer round whose salt revocation uses, or None; every issuer round).

    The holder may prune the round of a Grant it spurned, so once any Grant for the registry
    has been admitted, only the newest established round of an admitted Grant counts. Before
    any Admit, the newest established round counts. Only Grants with a round are known here:
    a Grant sent by file has no round and cannot block the fallback.

    "Newest" is Grant order: the round's ``dt``, stamped when the Grant's query is first
    built. ``issuer_dhke_state`` uses the same order, so a late reply to an older Grant
    cannot take the salt from a newer one. ``established_at`` only breaks ties.
    """
    issued = [record for _, record in rounds(vault, regk, ISSUER)]
    established = [record for record in issued if record.salt]
    accepted = {record.grant for record in issued if admitted(vault, record.grant)}
    if accepted:
        established = [record for record in established if record.grant in accepted]
    chosen = max(established, key=lambda record: (record.dt, record.established_at), default=None)
    return chosen, issued


def issuer_salt(vault, regk):
    """The shared salt of the round ``issuer_choice`` picks, or None."""
    chosen, _ = issuer_choice(vault, regk)
    return open_salt(vault, chosen.salt) if chosen is not None else None


def nest_proofs(nest):
    """The blind-state proofs attached to one parsed credential substream."""
    return [Blinder(clan=clan, qb64=b''.join(part.qb64b for part in proof))
            for clan, groups in ((BlindState, nest.bsqs), (BoundState, nest.bsss))
            for proof in groups]


def issuer_query(vault, hab, grant):
    """Return the issuer's signed DHKE query for a Grant, creating its rounds on first use.

    Rebuilding from the stored dt, public keys and kind gives byte-identical output, so a
    resend after a restart re-arms keripy's in-memory round and the holder sees a repeat.
    """
    xid = exchange_id(grant)
    nests = exchanging.loadParsedNestedSubstreams(vault.hby, grant.said)
    regks = dhke_registries(grant, nests)
    if not regks:
        raise kering.ValidationError('Grant has no direct-issuance registry')
    stored = {regk: get_round(vault, (regk, xid, ISSUER)) for regk in regks}
    fresh = all(record is None for record in stored.values())
    if fresh:
        dt = helping.nowIso8601()
        for regk in regks:
            pk, sk = pysodium.crypto_box_keypair()
            stored[regk] = DhkeRound(role=ISSUER, grant=grant.said, peer=grant.sad['ri'], dt=dt,
                                     kind=kering.Kinds.json, pk=Encrypter(raw=pk).qb64,
                                     sk_cipher=seal_key(vault, sk))
    elif any(record is None for record in stored.values()):
        raise kering.ValidationError('Stored DHKE rounds do not match the Grant registries')
    first = stored[regks[0]]
    serder, atc = auxing.dhkeQuery(hab, grant, {regk: stored[regk].pk for regk in regks},
                                   dt=first.dt, kind=first.kind)
    if fresh:
        # Store the rounds only once keripy has accepted the query, so a refused build
        # leaves no private key behind. An undecodable row at a round's key would otherwise
        # keep that exchange from ever establishing.
        for regk in regks:
            _store_new_round(vault, (regk, xid, ISSUER), stored[regk])
    return bytes(serder.raw) + bytes(atc)


def issuer_rounds_closed(vault, grant):
    """True when the Grant has issuer rounds and every one is closed, so a resent Grant needs no query.

    keripy refuses to rebuild the query of an answered round ("already has a reply").
    """
    xid = exchange_id(grant)
    mine = [record for keys, record in round_items(vault)
            if keys[1] == xid and keys[2] == ISSUER and record.grant == grant.said]
    return bool(mine) and not any(record.sk_cipher for record in mine)


def issuee_rounds(vault, regk, issuer):
    """This holder's rounds for a registry, answered for queries from that registry's issuer.

    Any Grant sender can make the holder answer a query that names a registry, so rounds
    answered for anyone else must never count for that registry.
    """
    return [(keys, record) for keys, record in rounds(vault, regk, ISSUEE) if record.peer == issuer]


def accepted_registries(vault):
    """Registries of the credentials this wallet has accepted.

    Each accepted record is read in its own try block, so one corrupt entry cannot hide
    the registries of the others.
    """
    regks = set()
    for keys, accepted in vault.db.accepted.getTopItemIter():
        try:
            for nest in exchanging.loadParsedNestedSubstreams(vault.hby, accepted.grant):
                acdc = nest.serder
                if acdc.proto == kering.Protocols.acdc and acdc.said == keys[0] and acdc.regid:
                    regks.add(acdc.regid)
        except Exception as ex:
            logger.warning('Accepted credential %s could not be read: %s', keys[0], type(ex).__name__)
    return regks


def registry_updates(vault, regk):
    """Local TEL updates sn >= 1 for a registry, oldest first; empty without a head."""
    store = vault.rgy.store
    head = store.headEvent(regk)
    if head is None:
        return []
    updates = []
    for sn in range(1, Number(numh=head.sad['n']).num + 1):
        update = store.seqEvent(regk, sn)
        if update is None:
            break
        updates.append(update)
    return updates


def derived_blinders(vault, acdc, updates, attached):
    """Unblind registry updates that have no disclosure, using this wallet's issuee salts.

    Only rounds answered for the credential's own issuer count. ``attached`` holds BLIDs
    already disclosed. vetBinds rejects duplicate disclosures, so the result has at most
    one Blinder per BLID and none for an attached BLID. Each round caches a hit as a sealed
    blinder and a miss as '', so a (round, ACDC, BLID) triple costs at most one Argon2 run.

    The unblinding depends on the ACDC SAID, so the cache key is ``f'{acdc.said}.{blid}'``.
    A forged or escrowed ACDC with another SAID cannot cache a miss for the genuine one.
    """
    entries = [(keys, record) for keys, record in issuee_rounds(vault, acdc.regid, acdc.israid)
               if record.salt]
    found = {}
    for update in updates if entries else ():
        blid = update.sad['b']
        if blid in attached or blid in found:
            continue
        key = f'{acdc.said}.{blid}'
        cached = next((record.derived[key] for _, record in entries if record.derived.get(key)), None)
        if cached is not None:
            found[blid] = open_blinder(vault, cached)
            continue
        sn = Number(numh=update.sad['n']).num
        for keys, record in entries:
            if key in record.derived:
                continue  # A known miss for this round's salt and this ACDC.
            proof = Blinder.unblind(said=blid, acdc=acdc.said, states=['issued', 'revoked'],
                                    salt=open_salt(vault, record.salt).qb64, sn=sn)
            record.derived[key] = seal_blinder(vault, proof) if proof is not None else ''
            vault.db.dhke.pin(keys, record)
            if proof is not None:
                found[blid] = proof
                break
    return list(found.values())


def grant_blinders(vault, grant):
    """Salt-derived proofs for a Grant's registry nodes, excluding BLIDs the Grant discloses."""
    proofs = []
    for nest in exchanging.loadParsedNestedSubstreams(vault.hby, grant.said):
        acdc = nest.serder
        if acdc.regid:
            attached = {proof.said for proof in nest_proofs(nest)}
            proofs.extend(derived_blinders(vault, acdc, registry_updates(vault, acdc.regid), attached))
    return proofs


def holder_dhke_state(vault, grant, *, nests=None):
    """'established' if every DHKE registry of this incoming Grant has a holder round,
    'none' if it should have and does not, 'not_applicable' otherwise.

    Only rounds answered for the Grant's sender count, as in issuee_rounds. ``nests`` are
    the Grant's parsed substreams, when the caller has them already.
    """
    if nests is None:
        nests = exchanging.loadParsedNestedSubstreams(vault.hby, grant.said)
    regks = dhke_registries(grant, nests)
    origins = grant.sad.get('a', {}).get('o') or []
    origin = next((nest.serder for nest in nests if origins and nest.serder.said == origins[0]), None)
    if not regks or origin is None or (origin.israid, origin.iseaid) != (grant.pre, grant.sad['ri']):
        return 'not_applicable'
    if isinstance(vault.hby.habByPre(grant.sad['ri']), GroupHab):
        return 'none'  # Group holders take the no-DHKE path.
    xid = exchange_id(grant)
    for regk in regks:
        record = get_round(vault, (regk, xid, ISSUEE))
        if record is None or record.peer != grant.pre:
            return 'none'
    return 'established'


def issuer_dhke_applies(vault, issuer, recipient):
    """False for an issued credential Locksmith never runs DHKE for, as ``issuer_applicable``
    decides for its Grants: no recipient, a local recipient, or a group or non-local issuer."""
    hab = vault.hby.habByPre(issuer)
    return bool(recipient) and recipient not in vault.hby.prefixes and hab is not None \
        and not isinstance(hab, GroupHab)


def issuer_dhke_state(vault, regk, *, issuer=None, recipient=None):
    """The registry's key-exchange state, consistent with the salt ``issuer_salt`` uses.

    'pending' while a round newer than the chosen one is still open (or any round is open
    and none is chosen), 'complete' when a salt is chosen, 'not completed' when every round
    closed without a usable salt, and 'not started' without rounds. Given the credential's
    issuer and recipient, a registry without rounds is 'not applicable' when
    ``issuer_dhke_applies`` is False.
    """
    chosen, issued = issuer_choice(vault, regk)
    if not issued and issuer is not None and not issuer_dhke_applies(vault, issuer, recipient):
        return 'not applicable'
    if any(record.sk_cipher and (chosen is None or record.dt > chosen.dt) for record in issued):
        return 'pending'
    if chosen is not None:
        return 'complete'
    return 'not completed' if issued else 'not started'


def forget_issuee_rounds(vault, regk, issuer, grant_said):
    """Delete the holder rounds a deleted credential could have used.

    Only rounds of its own Grant or of a closed Grant (one with an Admit or Spurn) go. An
    open Grant, such as an answered re-grant, keeps its round: the holder may still admit it,
    and the issuer would then revoke with that salt. cleanup() prunes it if it closes unused.
    """
    for keys, record in issuee_rounds(vault, regk, issuer):
        if record.grant == grant_said or vault.hby.db.erpy.get(keys=(record.grant,)) is not None:
            vault.db.dhke.rem(keys=keys)


def forget_issuer_rounds(vault, regk):
    """Delete the closed issuer rounds of a deleted issued credential's registry.

    An open round keeps its private key until cleanup() closes it.
    """
    for keys, record in rounds(vault, regk, ISSUER):
        if not record.sk_cipher:
            vault.db.dhke.rem(keys=keys)


def issuer_applicable(vault, hab, grant):
    """True when this wallet should run DHKE for an outgoing Grant it delivers over the network."""
    origins = grant.sad.get('a', {}).get('o') if grant.route == '/ipex/grant' else None
    if not origins or isinstance(hab, GroupHab) or grant.sad.get('ri') in vault.hby.prefixes:
        return False
    if vault.db.issued.get(keys=(origins[0],)) is None:
        return False  # Only credentials this wallet issued; held credentials are presented, not issued.
    nests = exchanging.loadParsedNestedSubstreams(vault.hby, grant.said)
    origin = next((nest.serder for nest in nests if nest.serder.said == origins[0]), None)
    return bool(origin is not None and origin.regid
                and (origin.israid, origin.iseaid) == (grant.pre, grant.sad['ri']))


def _holder_rounds_for_grant(vault, grant_said):
    return [(keys, record) for keys, record in round_items(vault)
            if keys[2] == ISSUEE and record.grant == grant_said]


def saved_replies(vault, grant_said):
    """This holder's signed DHKE reply streams for a Grant, without duplicates."""
    return list(dict.fromkeys(record.reply.encode()
                              for _, record in _holder_rounds_for_grant(vault, grant_said) if record.reply))


def mark_replies_sent(vault, grant_said):
    for keys, record in _holder_rounds_for_grant(vault, grant_said):
        if not record.reply_sent:
            record.reply_sent = True
            vault.db.dhke.pin(keys, record)


class LocksmithAuxiliaryHandler(auxing.AuxiliaryHandler):
    """keripy's in-memory auxiliary handler, plus durable DHKE state for one vault.

    keripy keeps queries and replies only in memory and clears them on Admit, so the
    salt is derived and stored inside the hooks rather than from cues.

    The hooks that answer a query (_answer) and store a salt (_establish) run only
    after keripy's processQuery and processReply vetting returns. Locksmith does not
    repeat those checks: rejecting a late query (no live Grant), a foreign signer
    (wrong IPEX role) or a registry map outside the Grant relies on keripy raising
    there. _rearm runs before vetting, but it only rebuilds this vault's own query.
    """

    def __init__(self, hby, vault=None):
        super().__init__(hby)
        self.vault = vault

    def processQuery(self, *, serder, route, **kwa):
        registries = super().processQuery(serder=serder, route=route, **kwa)
        if route == auxing.DHKE_ROUTE and self.vault is not None:
            try:
                self._answer(serder, registries)
            except Exception as ex:
                # Parser.parse() swallows hook errors silently; keep a record.
                logger.warning('DHKE reply could not be prepared: %s', type(ex).__name__)
        return registries

    def processReply(self, *, serder, route, **kwa):
        if route == auxing.DHKE_ROUTE and self.vault is not None:
            self._rearm(serder)
        registries = super().processReply(serder=serder, route=route, **kwa)
        if route == auxing.DHKE_ROUTE and self.vault is not None:
            try:
                self._establish(serder.ked['a']['x'], registries)
            except Exception as ex:
                logger.warning('DHKE reply could not be stored: %s', type(ex).__name__)
        return registries

    def _rearm(self, reply):
        """Rebuild this issuer's query after a restart, before keripy matches the reply to it.

        Mailbox frames retained across a restart can be parsed before DhkeDoer's first pass.
        Without this, keripy rejects the reply as having no pending query, and the Admit that
        follows it closes the round without a salt.
        """
        try:
            payload = reply.ked.get('a')
            xid = payload.get('x') if isinstance(payload, Mapping) else None
            if not xid or (xid, auxing.DHKE_ROUTE) in self.requests:
                return
            waiting = [record for keys, record in round_items(self.vault)
                       if keys[1] == xid and keys[2] == ISSUER and record.sk_cipher]
            if not waiting:
                return
            grant = self.hby.db.exns.get(keys=(waiting[0].grant,))
            if grant is None or self.hby.db.erpy.get(keys=(grant.said,)) is not None:
                return  # The Grant is closed; keripy rejects the reply anyway.
            hab = self.hby.habByPre(grant.pre)
            if hab is not None:
                issuer_query(self.vault, hab, grant)
        except Exception as ex:
            logger.warning('DHKE query could not be re-armed: %s', type(ex).__name__)

    def _answer(self, query, issuer_keys):
        xid = query.ked['q']['x']
        grant = self._grantForXid(xid)
        hab = self.hby.habByPre(grant.sad['ri'])
        if hab is None or isinstance(hab, GroupHab):
            return  # Group holders take the no-DHKE path.
        for issuer_pk in issuer_keys.values():
            code = Matter(qb64=issuer_pk).code
            if code != MtrDex.X25519:
                # keripy also accepts Ed25519 DH keys, but defines no salt derivation for them.
                logger.warning('Unsupported DHKE key type %s from %s', code, grant.pre)
                return
        db = self.vault.db
        existing = {regk: get_round(self.vault, (regk, xid, ISSUEE)) for regk in issuer_keys}
        # A round stored before peer_pk existed has none, and keeps the old resend.
        if any(existing.values()) and all(record is not None and record.peer_pk in ('', issuer_keys[regk])
                                          for regk, record in existing.items()):
            # A resend: the issuer has not seen our reply. Send the same one again, without backoff.
            for regk, record in existing.items():
                record.reply_sent, record.attempts, record.query_sent_at = False, 0, 0.0
                db.dhke.pin((regk, xid, ISSUEE), record)
            return
        # Otherwise the issuer re-keyed this exchange (it lost its rounds): the old reply would
        # give it a different salt, so answer afresh. The issuer can no longer use the old salt.
        keys, salts = {}, {}
        for regk, issuer_pk in issuer_keys.items():
            pk, sk = pysodium.crypto_box_keypair()
            keys[regk] = Encrypter(raw=pk)
            salts[regk] = derive_salt(issuer_pk, sk)
        reply, atc = auxing.dhkeReply(hab, grant, query, keys, kind=query.kind)
        stream = (bytes(reply.raw) + bytes(atc)).decode()
        now = helping.nowIso8601()
        for regk in issuer_keys:
            db.dhke.pin((regk, xid, ISSUEE), DhkeRound(
                role=ISSUEE, grant=grant.said, peer=grant.pre, kind=query.kind,
                pk=keys[regk].qb64, peer_pk=issuer_keys[regk], salt=seal_salt(self.vault, salts[regk]),
                reply=stream, established_at=now))
        self.vault.signals.emit_doer_event('Dhke', 'established', {'grant': grant.said, 'role': ISSUEE})

    def _establish(self, xid, holder_keys):
        db, now, changed = self.vault.db, helping.nowIso8601(), False
        # keripy matched the reply to this query: only a round whose key it sent can use the reply.
        request = self.requests.get((xid, auxing.DHKE_ROUTE))
        sent = request[0].ked['q'].get('pk', {}) if request is not None else {}
        for regk, holder_pk in holder_keys.items():
            record = get_round(self.vault, (regk, xid, ISSUER))
            if record is None or not record.sk_cipher:
                continue  # Not a round this wallet opened, or already closed.
            if sent.get(regk) != record.pk:
                logger.warning('DHKE reply for registry %s answers a key this round did not send; ignored', regk)
                continue
            salt = derive_salt(holder_pk, open_key(self.vault, record.sk_cipher))
            record.salt, record.sk_cipher, record.established_at = seal_salt(self.vault, salt), '', now
            db.dhke.pin((regk, xid, ISSUER), record)
            changed = True
        if changed:
            self.vault.signals.emit_doer_event('Dhke', 'established', {'xid': xid, 'role': ISSUER})
