"""Background DHKE work for one vault: cleanup, resends, re-arming, replies and variant-B Grants."""
import logging
import time
from collections.abc import Mapping

from hio.base import doing
from keri import kering
from keri.acdc import auxing

from locksmith.core import auxiliary, ipexing

logger = logging.getLogger(__name__)


def now():
    return time.time()


class DhkeDoer(doing.DoDoer):
    """Keep this vault's DHKE rounds moving until each Grant is answered or expires."""

    Tock = 1.0
    # The tail keeps a holder offline for the whole 24 h KRAM window to a few dozen repeats.
    ResendDelays = (30.0, 60.0, 120.0, 300.0, 900.0, 3600.0)

    def __init__(self, vault, **kwa):
        self.vault = vault
        # escrowed Grant SAID -> (registry progress at its last retry, failed retries, retry_at or None)
        self.pending_heads = {}
        self.in_use = (None, frozenset())  # (accepted-credential fingerprint, their registries)
        # Exchanges whose early re-arm was tried in this process; later tries wait for _resend.
        self.rearm_tried = set()
        super().__init__(doers=[doing.doify(self.dhkeDo)], always=True, **kwa)

    @classmethod
    def wait(cls, attempts):
        """The backoff after a given number of attempts."""
        return cls.ResendDelays[min(attempts, len(cls.ResendDelays) - 1)]

    def dhkeDo(self, tymth=None, tock=0.0, **kwa):
        self.wind(tymth)
        yield self.tock
        while True:
            if getattr(self.vault, 'closed', False) or not self.vault.db.opened:
                yield self.Tock
                continue
            try:
                self.cleanup()
                self.drain_cues()
                self.finish_pending_grants()
                for job in self.jobs():
                    try:
                        yield from job
                    except Exception as ex:
                        logger.warning('DHKE delivery failed; it will be retried: %s', type(ex).__name__)
            except Exception as ex:
                logger.warning('DHKE upkeep failed: %s', type(ex).__name__)
            yield self.Tock

    def cue_decks(self):
        """Every deck the auxiliary handler can cue into, once each.

        keripy appends to the parsing Kevery's cues: ``vault.kvy.cues`` (``vault.cues``) for
        mailbox frames, and ``hby.kvy.cues`` for frames parsed by the Habery's own parser or
        for a handler call without cues. Nothing else drains ``hby.kvy.cues``.
        """
        vault = self.vault
        decks = [vault.cues, getattr(getattr(vault, 'kvy', None), 'cues', None), vault.hby.kvy.cues]
        unique = []
        for deck in decks:
            if deck is not None and all(deck is not seen for seen in unique):
                unique.append(deck)
        return unique

    def drain_cues(self):
        """Consume DHKE cues; the handler hooks already persisted the state they announce.

        Other cues stay in their deck, in order.
        """
        for cues in self.cue_decks():
            for _ in range(len(cues)):
                cue = cues.popleft()
                if cue.get('kin') == 'auxiliary':
                    continue
                if cue.get('kin') == 'keystate':
                    # Raised by DHKE and by KRAM alike; nothing here consumes it. Every DHKE delivery
                    # starts with the sender's KEL, so a DHKE resend repairs it.
                    logger.info('Sender key state missing for %s at sn %s', cue.get('aid'), cue.get('sn'))
                    continue
                cues.append(cue)

    def cleanup(self):
        """Close finished issuer rounds and prune unusable holder rounds, one Grant at a time.

        Runs before any delivery work, so a failing round elsewhere cannot keep a private key
        at rest or let holder rounds pile up.
        """
        db, hby = self.vault.db, self.vault.hby
        issuer, holder = {}, {}
        for keys, record in auxiliary.round_items(self.vault):
            if keys[2] == auxiliary.ISSUER and record.sk_cipher:
                issuer.setdefault(record.grant, []).append((keys, record))
            elif keys[2] == auxiliary.ISSUEE:
                holder.setdefault(record.grant, []).append((keys, record))
        for grant_said, entries in issuer.items():
            try:
                grant = hby.db.exns.get(keys=(grant_said,))
                if grant is None or self._chain_damaged(grant):
                    # Logged once: a closed round has no sk_cipher, so it is not seen again.
                    logger.warning('DHKE issuer round for Grant %s has no usable Grant; closing it', grant_said)
                    self._close(entries)
                elif (hby.db.erpy.get(keys=(grant_said,)) is not None
                      or ipexing.expiry_error(self.vault, grant)):
                    self._close(entries)  # Admitted, spurned or expired: the private key is no longer needed.
            except Exception as ex:
                logger.warning('DHKE issuer round for Grant %s could not be closed: %s', grant_said, type(ex).__name__)
        in_use = None
        for grant_said, entries in holder.items():
            try:
                if not self._holder_grant_closed(grant_said):
                    continue
                if in_use is None:
                    in_use = self.accepted_registries()
                for keys, record in entries:
                    if keys[0] not in in_use:
                        db.dhke.rem(keys=keys)  # No credential can use this salt.
                    elif not record.reply_sent:
                        record.reply_sent = True  # Kept for an accepted credential; nothing left to deliver.
                        db.dhke.pin(keys, record)
            except Exception as ex:
                logger.warning('DHKE holder rounds for Grant %s could not be pruned: %s', grant_said, type(ex).__name__)

    def accepted_registries(self):
        """``auxiliary.accepted_registries``, re-parsed only when the accepted credentials change.

        A holder round kept for an accepted credential stays closed for good, so cleanup asks
        for these registries on every pass.
        """
        fingerprint = tuple((keys, accepted.grant)
                            for keys, accepted in self.vault.db.accepted.getTopItemIter())
        if self.in_use[0] != fingerprint:
            self.in_use = (fingerprint, frozenset(auxiliary.accepted_registries(self.vault)))
        return self.in_use[1]

    def _chain_damaged(self, grant):
        """True when a Grant's prior chain loops or names a message this wallet does not have.

        ``ipexing.expiry_error`` returns None for such a chain, so it can never expire.
        """
        exns, seen, exn = self.vault.hby.db.exns, set(), grant
        while exn.sad.get('p', ''):
            if exn.said in seen:
                return True
            seen.add(exn.said)
            exn = exns.get(keys=(exn.sad['p'],))
            if exn is None:
                return True
        return False

    def _holder_grant_closed(self, grant_said):
        """True once a received Grant can no longer use its DHKE reply."""
        hby = self.vault.hby
        response = hby.db.erpy.get(keys=(grant_said,))
        if response is not None:
            answer = hby.db.exns.get(keys=(response.qb64,))
            return answer is not None and answer.route == '/ipex/spurn'  # spurned here
        grant = hby.db.exns.get(keys=(grant_said,))
        if grant is not None:
            return bool(ipexing.expiry_error(self.vault, grant))
        # Never verified: gone once it has left keripy's escrow. aux.grants is empty after a
        # restart until the escrow retry reloads it, so epse decides.
        return (grant_said not in self.vault.auxiliary.grants
                and hby.db.epse.get(keys=(grant_said,)) is None)

    def jobs(self):
        """Yield delivery generators for issuer resends and unsent holder replies.

        Each Grant is prepared in its own try block, so one bad round cannot hold up the others.
        The snapshot here only groups the rounds. A job is prepared after the previous job's
        delivery, which spans scheduler turns in which a reply can establish a round or an
        Admit can carry a reply, so ``_issuer`` and ``_holder`` re-read each round first.
        """
        issuer, holder = {}, {}
        for keys, record in auxiliary.round_items(self.vault):
            _, xid, role = keys
            if role == auxiliary.ISSUER and record.sk_cipher:
                issuer.setdefault(xid, []).append((keys, record))
            elif role == auxiliary.ISSUEE and record.reply and not record.reply_sent:
                holder.setdefault(record.grant, []).append((keys, record))
        self.rearm_tried.intersection_update(issuer)  # forget exchanges with no open round
        for xid, entries in issuer.items():
            try:
                job = self._issuer(xid, entries)
            except Exception as ex:
                logger.warning('DHKE query for exchange %s could not be prepared: %s', xid, type(ex).__name__)
                continue
            if job is not None:
                yield job
        for grant_said, entries in holder.items():
            try:
                job = self._holder(grant_said, entries)
            except Exception as ex:
                logger.warning('DHKE reply for Grant %s could not be prepared: %s', grant_said, type(ex).__name__)
                continue
            if job is not None:
                yield job

    def _close(self, entries):
        for keys, record in entries:
            record.sk_cipher = ''
            self.vault.db.dhke.pin(keys, record)

    def _fresh(self, entries, usable):
        """Re-read rounds from the store, keeping those that still need work.

        Callers pin only these records, with no yield in between, so a stale snapshot never
        writes back a deleted private key, an erased salt or an unsent reply.
        """
        fresh = []
        for keys, _ in entries:
            record = auxiliary.get_round(self.vault, keys)
            if record is not None and usable(record):
                fresh.append((keys, record))
        return fresh

    def _issuer(self, xid, entries):
        hby, db = self.vault.hby, self.vault.db
        entries = self._fresh(entries, lambda record: record.sk_cipher)
        if not entries:
            return None  # Established or closed since the snapshot.
        grant = hby.db.exns.get(keys=(entries[0][1].grant,))
        if grant is None or hby.db.erpy.get(keys=(grant.said,)) is not None:
            return None  # cleanup() closes answered and expired rounds.
        outbox = db.outbox.get(keys=(grant.said,))
        if outbox is None or outbox.status != 'submitted':
            return None  # The Grant delivery itself carries the first query.
        hab = hby.habByPre(grant.pre)
        if hab is None:
            return None
        if (xid, auxing.DHKE_ROUTE) not in self.vault.auxiliary.requests and xid not in self.rearm_tried:
            # Re-arm keripy's in-memory round once per process; processReply also does this when a
            # reply arrives first, and every _resend rebuilds the query, which re-arms it.
            self.rearm_tried.add(xid)
            try:
                auxiliary.issuer_query(self.vault, hab, grant)
            except Exception as ex:
                logger.warning('DHKE query for exchange %s could not be re-armed; backing off: %s', xid, type(ex).__name__)
                # Nothing persisted by the failed build; fresh records, pinned with no yield in between.
                for keys, record in self._fresh(entries, lambda record: record.sk_cipher):
                    record.query_sent_at, record.attempts = now(), record.attempts + 1
                    db.dhke.pin(keys, record)
                return None
        first = entries[0][1]
        if first.query_sent_at == 0.0:
            for keys, record in entries:
                record.query_sent_at = now()
                db.dhke.pin(keys, record)
            return None
        if now() < first.query_sent_at + self.wait(first.attempts):
            return None
        return self._resend(hab, grant, entries)

    def _resend(self, hab, grant, entries):
        """Stamp the attempt, build the query and return its delivery generator.

        Stamping first means a build that keeps failing backs off like a failed delivery.
        """
        for keys, record in entries:
            record.query_sent_at, record.attempts = now(), record.attempts + 1
            self.vault.db.dhke.pin(keys, record)
        stream = bytearray(hab.replay(gvrsn=kering.Vrsn_2_0))
        stream.extend(auxiliary.issuer_query(self.vault, hab, grant))
        return ipexing.deliver(self, self.vault, hab, grant.sad['ri'], stream, reply=True)

    def _holder(self, grant_said, entries):
        hby = self.vault.hby
        entries = self._fresh(entries, lambda record: record.reply and not record.reply_sent)
        if not entries:
            return None  # Sent or gone since the snapshot.
        response = hby.db.erpy.get(keys=(grant_said,))
        if response is not None:
            answer = hby.db.exns.get(keys=(response.qb64,))
            if answer is not None and answer.route == '/ipex/admit':
                receipt = self.vault.db.receipts.get((answer.pre, grant_said))
                if receipt is not None and receipt.send:
                    return None  # SendIpexDoer carries the reply ahead of the Admit.
            # A saved-to-file Admit carries nothing, so the reply still goes on its own.
        stored = hby.db.exns.get(keys=(grant_said,))
        pending = self.vault.auxiliary.grants.get(grant_said)
        grant = stored if stored is not None else (pending.grant if pending is not None else None)
        hab = hby.habByPre(grant.sad['ri']) if grant is not None else None
        if hab is None:
            return None  # Not reloaded yet after a restart, or gone; cleanup() prunes gone Grants.
        first = entries[0][1]
        if first.attempts and now() < first.query_sent_at + self.wait(first.attempts - 1):
            return None
        return self._send_reply(hab, grant_said, entries)

    def _send_reply(self, hab, grant_said, entries):
        """Stamp the attempt and return the reply's delivery generator."""
        for keys, record in entries:
            record.query_sent_at, record.attempts = now(), record.attempts + 1
            self.vault.db.dhke.pin(keys, record)
        record = entries[0][1]
        stream = bytearray(hab.replay(gvrsn=kering.Vrsn_2_0))
        stream.extend(record.reply.encode())
        return self._deliver_reply(hab, grant_said, record.peer, stream)

    def _deliver_reply(self, hab, grant_said, peer, stream):
        yield from ipexing.deliver(self, self.vault, hab, peer, stream, reply=False)
        auxiliary.mark_replies_sent(self.vault, grant_said)  # Only once the transport accepted it.

    def finish_pending_grants(self):
        """Retry escrowed variant-B Grants once their sn=1 proof can be unblinded locally.

        A Grant is retried only when its registries gained an update or a usable issuee salt
        since the last try, so a Grant that cannot complete costs no Argon2 work on every pass.
        A try that raised is retried with backoff even if nothing changed.
        """
        aux = self.vault.auxiliary
        for said in [said for said in self.pending_heads if said not in aux.grants]:
            del self.pending_heads[said]
        for said, pending in list(aux.grants.items()):
            prior, heads = self.pending_heads.get(said), None
            if prior is not None and prior[2] is not None and now() < prior[2]:
                continue  # A failed try backs off.
            try:
                grant = pending.grant
                if grant.sad.get('ri') not in self.vault.hby.prefixes:
                    continue
                # keripy stores both shapes; see the keripy coupling notes in auxiliary.py.
                acdcs = [nest['serder'] if isinstance(nest, Mapping) else nest.serder
                         for nest in pending.nests]
                # keripy skips nests that are not ACDCs (auxing.vetAuxiliary).
                acdcs = [acdc for acdc in acdcs if acdc.proto == kering.Protocols.acdc and acdc.regid]
                updates = {acdc.said: auxiliary.registry_updates(self.vault, acdc.regid) for acdc in acdcs}
                heads = tuple((len(updates[acdc.said]),
                               len(auxiliary.issuee_rounds(self.vault, acdc.regid, acdc.israid)))
                              for acdc in acdcs)
                if prior is not None and prior[0] == heads and prior[2] is None:
                    continue  # Nothing new since the last try.
                proofs = []
                for acdc in acdcs:
                    proofs.extend(auxiliary.derived_blinders(self.vault, acdc, updates[acdc.said], set()))
                if proofs:
                    aux.retryGrant(grant, blinders=proofs)
                    if self.vault.hby.db.exns.get(keys=(said,)) is None:
                        logger.info('Escrowed Grant %s is still waiting for registry proof', said)
                self.pending_heads[said] = (heads, 0, None)
            except Exception as ex:
                logger.warning('Escrowed Grant %s could not be retried: %s', said, type(ex).__name__)
                failures = prior[1] + 1 if prior is not None else 1
                self.pending_heads[said] = (heads, failures, now() + self.wait(failures - 1))
