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
    ResendDelays = (30.0, 60.0, 120.0, 300.0)

    def __init__(self, vault, **kwa):
        self.vault = vault
        self.pending_heads = {}  # escrowed Grant SAID -> registry progress at its last retry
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
                    except Exception:
                        logger.exception('DHKE delivery failed; it will be retried')
            except Exception:
                logger.exception('DHKE upkeep failed')
            yield self.Tock

    def drain_cues(self):
        """Consume DHKE cues; the handler hooks already persisted the state they announce."""
        cues = self.vault.cues
        for _ in range(len(cues)):
            cue = cues.popleft()
            if cue.get('kin') == 'auxiliary':
                continue
            if cue.get('kin') == 'keystate':
                # Every DHKE delivery starts with the sender's KEL, so the next resend repairs this.
                logger.info('DHKE sender key state missing for %s at sn %s', cue.get('aid'), cue.get('sn'))
                continue
            cues.append(cue)

    def cleanup(self):
        """Close finished issuer rounds and prune unusable holder rounds, one Grant at a time.

        Runs before any delivery work, so a failing round elsewhere cannot keep a private key
        at rest or let holder rounds pile up.
        """
        db, hby = self.vault.db, self.vault.hby
        issuer, holder = {}, {}
        for keys, record in list(db.dhke.getTopItemIter()):
            if keys[2] == auxiliary.ISSUER and record.sk_cipher:
                issuer.setdefault(record.grant, []).append((keys, record))
            elif keys[2] == auxiliary.ISSUEE:
                holder.setdefault(record.grant, []).append((keys, record))
        for grant_said, entries in issuer.items():
            try:
                grant = hby.db.exns.get(keys=(grant_said,))
                if grant is not None and (hby.db.erpy.get(keys=(grant_said,)) is not None
                                          or ipexing.expiry_error(self.vault, grant)):
                    self._close(entries)  # Admitted, spurned or expired: the private key is no longer needed.
            except Exception:
                logger.exception('DHKE issuer round for Grant %s could not be closed', grant_said)
        in_use = None
        for grant_said, entries in holder.items():
            try:
                if not self._holder_grant_closed(grant_said):
                    continue
                if in_use is None:
                    in_use = auxiliary.accepted_registries(self.vault)
                for keys, record in entries:
                    if keys[0] not in in_use:
                        db.dhke.rem(keys=keys)  # No credential can use this salt.
                    elif not record.reply_sent:
                        record.reply_sent = True  # Kept for an accepted credential; nothing left to deliver.
                        db.dhke.pin(keys, record)
            except Exception:
                logger.exception('DHKE holder rounds for Grant %s could not be pruned', grant_said)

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
        """
        issuer, holder = {}, {}
        for keys, record in list(self.vault.db.dhke.getTopItemIter()):
            _, xid, role = keys
            if role == auxiliary.ISSUER and record.sk_cipher:
                issuer.setdefault(xid, []).append((keys, record))
            elif role == auxiliary.ISSUEE and record.reply and not record.reply_sent:
                holder.setdefault(record.grant, []).append((keys, record))
        for xid, entries in issuer.items():
            try:
                job = self._issuer(xid, entries)
            except Exception:
                logger.exception('DHKE query for exchange %s could not be prepared', xid)
                continue
            if job is not None:
                yield job
        for grant_said, entries in holder.items():
            try:
                job = self._holder(grant_said, entries)
            except Exception:
                logger.exception('DHKE reply for Grant %s could not be prepared', grant_said)
                continue
            if job is not None:
                yield job

    def _close(self, entries):
        for keys, record in entries:
            record.sk_cipher = ''
            self.vault.db.dhke.pin(keys, record)

    def _issuer(self, xid, entries):
        hby, db = self.vault.hby, self.vault.db
        grant = hby.db.exns.get(keys=(entries[0][1].grant,))
        if grant is None or hby.db.erpy.get(keys=(grant.said,)) is not None:
            return None  # cleanup() closes answered and expired rounds.
        outbox = db.outbox.get(keys=(grant.said,))
        if outbox is None or outbox.status != 'submitted':
            return None  # The Grant delivery itself carries the first query.
        hab = hby.habByPre(grant.pre)
        if hab is None:
            return None
        if (xid, auxing.DHKE_ROUTE) not in self.vault.auxiliary.requests:
            # Re-arm keripy's in-memory round; processReply also does this when a reply arrives first.
            auxiliary.issuer_query(self.vault, hab, grant)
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
        stream = bytearray(hab.replay(gvrsn=kering.Vrsn_2_0))
        stream.extend(auxiliary.issuer_query(self.vault, hab, grant))
        for keys, record in entries:
            record.query_sent_at, record.attempts = now(), record.attempts + 1
            self.vault.db.dhke.pin(keys, record)
        yield from ipexing.deliver(self, self.vault, hab, grant.sad['ri'], stream, reply=True)

    def _holder(self, grant_said, entries):
        hby = self.vault.hby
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
        for keys, record in entries:
            record.query_sent_at, record.attempts = now(), record.attempts + 1
            self.vault.db.dhke.pin(keys, record)
        record = entries[0][1]
        stream = bytearray(hab.replay(gvrsn=kering.Vrsn_2_0))
        stream.extend(record.reply.encode())
        yield from ipexing.deliver(self, self.vault, hab, record.peer, stream, reply=False)
        auxiliary.mark_replies_sent(self.vault, grant_said)  # Only once the transport accepted it.

    def finish_pending_grants(self):
        """Retry escrowed variant-B Grants once their sn=1 proof can be unblinded locally.

        A Grant is retried only when its registries gained an update or a usable issuee salt
        since the last try, so a Grant that cannot complete costs no Argon2 work on every pass.
        """
        aux = self.vault.auxiliary
        for said in [said for said in self.pending_heads if said not in aux.grants]:
            del self.pending_heads[said]
        for said, pending in list(aux.grants.items()):
            try:
                grant = pending.grant
                if grant.sad.get('ri') not in self.vault.hby.prefixes:
                    continue
                acdcs = [nest['serder'] if isinstance(nest, Mapping) else nest.serder
                         for nest in pending.nests]
                acdcs = [acdc for acdc in acdcs if acdc.regid]
                updates = {acdc.said: auxiliary.registry_updates(self.vault, acdc.regid) for acdc in acdcs}
                heads = tuple((len(updates[acdc.said]),
                               len(auxiliary.issuee_rounds(self.vault, acdc.regid, acdc.israid)))
                              for acdc in acdcs)
                if self.pending_heads.get(said) == heads:
                    continue  # Nothing new since the last try.
                self.pending_heads[said] = heads
                proofs = []
                for acdc in acdcs:
                    proofs.extend(auxiliary.derived_blinders(self.vault, acdc, updates[acdc.said], set()))
                if proofs:
                    aux.retryGrant(grant, blinders=proofs)
                    if self.vault.hby.db.exns.get(keys=(said,)) is None:
                        logger.info('Escrowed Grant %s is still waiting for registry proof', said)
            except Exception:
                logger.exception('Escrowed Grant %s could not be retried', said)
