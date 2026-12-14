# -*- encoding: utf-8 -*-

"""
KERI
locksmith.core.basing package

"""

from dataclasses import dataclass, field, fields

from keri.core import SerderACDC
from keri.db import dbing, koming, subing


@dataclass
class OTPSecret:
    vault: str
    secret: str

class OTPSecrets(dbing.LMDBer):

    TailDirPath = "keri/locksmith"
    AltTailDirPath = ".keri/locksmith"
    TempPrefix = "locksmith"

    def __init__(self, name="locksmithOtpSecrets", headDirPath=None, reopen=True, **kwa):
        self.otpSecrets = None

        super(OTPSecrets, self).__init__(name=name, headDirPath=headDirPath, reopen=reopen, **kwa)

    def reopen(self, **kwa):  # type: ignore[override]
        """
        Reopen database and initialize sub-dbs
        """
        super(OTPSecrets, self).reopen(**kwa)

        self.otpSecrets = koming.Komer(db=self, subkey='otpSecrets.', klas=OTPSecret)

        return self.env

@dataclass
class IdentifierMetaInfo:
    """
    Class to track identifier metadata
    """
    prefix: str
    auth_pending: bool

@dataclass
class BrowserPluginSettings:
    """
    Track browser plugin connection settings.

    Stores the Locksmith Identifier (HAD prefix) and Plugin Identifier
    for browser plugin integration.
    """
    locksmith_identifier: str
    locksmith_alias: str
    plugin_identifier: str | None = None


@dataclass
class IssuedCredential:
    raw: str
    blinder: str = ''
    update: str = ''
    stream: str = ''
    witness_threshold: int = 0
    created_at: str = ''


@dataclass
class PendingIssuance:
    raw: str
    recipient: str | None
    inception: str = ''
    salt: str = ''
    anchors: list[str] = field(default_factory=list)


@dataclass
class PresentationProof:
    blinder: str
    update: str


@dataclass
class DhkeRound:
    """One /ipex/dhke round for one registry of one Grant, on one side.

    Keyed (regk, xid, role). Salts and the issuer's private key are ciphertext when the
    vault has a passcode and plaintext qb64 otherwise, like PendingIssuance.salt.
    """
    role: str                     # 'issuer' or 'issuee'
    grant: str                    # Grant SAID
    peer: str                     # the other party's AID
    dt: str = ''                  # issuer: query timestamp, kept to rebuild an identical query
    kind: str = 'JSON'            # query body serialization kind
    pk: str = ''                  # this side's X25519 public key qb64 (code 'C')
    peer_pk: str = ''             # issuee only: the issuer's public key this round answered
    sk_cipher: str = ''           # issuer only: private key until the round is established or closed
    salt: str = ''                # shared salt once established
    reply: str = ''               # issuee only: signed reply stream (raw + attachments)
    # issuee only: the reply was delivered, on its own or with a submitted Admit. Delivered is
    # not accepted: an issuer that parsed a saved-to-file Admit first refuses the reply (a
    # known keripy limitation, tracked separately).
    reply_sent: bool = False
    derived: dict = field(default_factory=dict)  # issuee only: '{acdc}.{blid}' -> sealed blinder, '' for a miss
    established_at: str = ''
    query_sent_at: float = 0.0    # last transmission, epoch seconds: issuer query or holder reply
    attempts: int = 0             # issuer: query resends; holder: reply transmissions

    @classmethod
    def _der(cls, d):
        """Decode a stored row (keripy's helping.datify calls this).

        A row written by an older or newer Locksmith still decodes: unknown keys are dropped,
        and missing keys take their defaults ('' for the fields without one).
        """
        names = {item.name for item in fields(cls)}
        values = dict(role='', grant='', peer='')
        values.update((key, value) for key, value in d.items() if key in names)
        return cls(**values)


@dataclass
class CredentialRequest:
    sender: str
    recipient: str
    schema: str
    plan: list
    ax: list | None = None
    stream: str = ''
    submitted: bool = False


@dataclass
class AcceptedCredential:
    grant: str
    admit: str
    accepted_at: str = ''


@dataclass
class GrantReceipt:
    credential: str
    admit: str = ''
    send: bool = False
    status: str = 'preparing'
    error: str = ''


@dataclass
class ProofingSession:
    citizen: str
    proofer: str
    nonce: str
    expires_at: float
    anchor_sn: int = -1
    anchor_said: str = ''
    receipt: str = ''
    status: str = 'challenge'


@dataclass
class IpexSubmission:
    status: str = 'pending'
    attempts: int = 0
    retry_at: float = 0.0
    error: str = ''
    missing_route: bool = False


@dataclass
class MailboxFrame:
    raw: str


@dataclass
class MailboxMigration:
    until: float
    witnesses: list[str]


@dataclass
class ConnectionRecord:
    """Consecutive connection failures, retained across wallet reopen."""

    attempts: int = 0
    retry_at: float = 0.0
    error: str = ''
    paused: bool = False


class LocksmithBaser(dbing.LMDBer):
    TailDirPath = "keri/rt"
    AltTailDirPath = ".keri/rt"
    TempPrefix = "rt"

    def __init__(self, name="locksmith", headDirPath=None, reopen=True, **kwa):
        """
        Initialize the LocksmithBaser database.

        Args:
            name: Database name (typically the vault name)
            headDirPath: Base directory path for the database
            reopen: Whether to reopen the database on init
            **kwa: Additional keyword arguments passed to LMDBer
        """

        # identifier metadata
        self.idm = None

        # Browser plugin settings
        self.pluginSettings = None

        super(LocksmithBaser, self).__init__(name=name, headDirPath=headDirPath, reopen=reopen, **kwa)

    def reopen(self, **kwa):  # type: ignore[override]
        """
        Reopen database and initialize sub-dbs
        """
        super(LocksmithBaser, self).reopen(**kwa)

        # Identifier metadata storage
        self.idm = koming.Komer(db=self, subkey='.idm', klas=IdentifierMetaInfo)

        # Browser plugin settings storage
        self.pluginSettings = koming.Komer(
            db=self,
            subkey='pluginSettings.',
            klas=BrowserPluginSettings
        )

        # Schema-to-issuer choices and private wallet inventory. Received
        # credentials refer to the evidence retained by Keripy's exchange store.
        self.issuers = subing.Suber(db=self, subkey='issuers.')
        self.issued = koming.Komer(db=self, subkey='issued.', klas=IssuedCredential)
        self.pending_issuances = koming.Komer(db=self, subkey='pendingIssuances.', klas=PendingIssuance)
        self.accepted = koming.Komer(db=self, subkey='accepted.', klas=AcceptedCredential)
        self.receipts = koming.Komer(db=self, subkey='receipts.', klas=GrantReceipt)
        self.proofing = koming.Komer(db=self, subkey='proofing.', klas=ProofingSession)
        # Private creation intent: registry alias -> native inception, not an accepted registry.
        self.registry_creations = subing.SerderSuber(db=self, subkey='rcrt.', klas=SerderACDC)
        # Private request intent: operation ID -> inputs and exact signed Apply.
        # Retain across restart so creation and delivery retries reuse one registry.
        self.requests = koming.Komer(db=self, subkey='crqs.', klas=CredentialRequest)
        # Private presentation proofs: one returned blinder/update per (Grant, registry).
        self.presentations = koming.Komer(db=self, subkey='prpf.', klas=PresentationProof)
        self.outbox = koming.Komer(db=self, subkey='outbox.', klas=IpexSubmission)
        # Shared DHKE salts and in-flight rounds: (registry, exchange, role) -> DhkeRound.
        self.dhke = koming.Komer(db=self, subkey='dhke.', klas=DhkeRound)
        # Activity history choice per exchange root and direction, valid for one message tip.
        self.archived_exchanges = subing.Suber(db=self, subkey='archivedExchanges.')
        self.inbox = koming.Komer(db=self, subkey='inbox.', klas=MailboxFrame)
        self.mailboxMigrations = koming.Komer(db=self, subkey='mailboxMigrations.', klas=MailboxMigration)
        self.connections = koming.Komer(db=self, subkey='connections.', klas=ConnectionRecord)

        return self.env
