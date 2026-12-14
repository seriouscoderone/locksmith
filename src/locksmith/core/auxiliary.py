"""Locksmith's keripy auxiliary handler (/ipex/dhke and /ipex/unblind routes)."""
import logging

from keri.acdc import auxing

logger = logging.getLogger(__name__)


class LocksmithAuxiliaryHandler(auxing.AuxiliaryHandler):
    """keripy's in-memory auxiliary handler, bound to one Locksmith vault."""

    def __init__(self, hby, vault=None):
        super().__init__(hby)
        self.vault = vault
