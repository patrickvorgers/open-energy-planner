"""Validated immutable contract documents in the shared active database."""

import logging
from dataclasses import replace
from datetime import datetime

from open_energy_planner.contracts.wire import contract_document, parse_contract

ARCHIVE_HASH_LENGTH = 64
RULE_NAMES_DOCUMENT = "current-rule-names.json"
_LOGGER = logging.getLogger(__name__)


class ContractStore:
    """Preserve rule revisions before advancing one atomic current-version pointer.

    The app lock serializes callers. Original contract versions remain available for
    plan reconstruction and corrections. Startup corruption is reported without
    deleting evidence or inventing a default contract. Include the active database in backup.
    """

    def __init__(self, documents):
        """Restore a validated revision or retain an explicit unreadable-cache issue."""
        self.documents = documents
        self.current_name = "current.json"
        self.current = None
        self.issue = None
        try:
            if self.documents.exists(self.current_name):
                self.current = self._with_rule_names(
                    self.load(self.documents.read(self.current_name))
                )
        except (OSError, ValueError, TypeError, KeyError):
            self.issue = "contract_cache_unreadable"

    def load(self, version):
        """Read a content-addressed original revision. Validate path, shape and hash."""
        if (
            not isinstance(version, str)
            or len(version) != ARCHIVE_HASH_LENGTH
            or any(character not in "0123456789abcdef" for character in version)
        ):
            raise ValueError("Invalid contract reference")
        body = self.documents.read(f"{version}.json")
        if not isinstance(body, dict):
            raise TypeError("Expected a contract archive object")
        recorded_at = datetime.fromisoformat(body.pop("recorded_at"))
        result = parse_contract(body, recorded_at, validate_examples=False)
        if result.version != version:
            raise ValueError("Contract archive hash mismatch")
        return result

    def _with_rule_names(self, contract):
        """Restore display labels only if their document belongs to the current revision."""
        try:
            if self.documents.exists(RULE_NAMES_DOCUMENT):
                document = self.documents.read(RULE_NAMES_DOCUMENT)
                if document["version"] == contract.version:
                    names = document["names"]
                    if not isinstance(names, list):
                        raise TypeError("Expected an ordered price rule name list")
                    periods = tuple(
                        replace(period, name=name)
                        for period, name in zip(contract.periods, names, strict=True)
                    )
                    return replace(contract, periods=periods)
        except (OSError, ValueError, TypeError, KeyError):
            _LOGGER.warning(
                "Stored price rule names could not be read. Contract tariffs remain available."
            )
        return contract

    def save(self, contract):
        """Persist a complete candidate before changing current state. Preserve old versions on failure."""
        with self.documents.transaction():
            target = f"{contract.version}.json"
            body = contract_document(contract)
            for key in ("status", "version", "preview"):
                body.pop(key)
            body.pop("bonus_preview", None)
            names = [period.pop("name", None) for period in body["periods"]]
            if self.documents.exists(target):
                self.load(contract.version)
            else:
                self._replace(target, body)
            if any(names) or self.documents.exists(RULE_NAMES_DOCUMENT):
                self._replace(RULE_NAMES_DOCUMENT, {"version": contract.version, "names": names})
            self._replace(self.current_name, contract.version)

        self.current, self.issue = contract, None

    def _replace(self, target, document):
        """Write one document inside the serialized store transaction."""
        self.documents.write(target, document)
