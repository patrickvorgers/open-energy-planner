"""Persist the requested planning objective without rewriting archived plan strategies."""

from dataclasses import asdict

from open_energy_planner.optimization.domain import (
    DEFAULT_FINANCIAL_TOLERANCE,
    FinancialTolerance,
    Strategy,
)

_TOLERANCE_DOCUMENT = "financial-tolerance.json"
_UNREADABLE = "strategy_configuration_unreadable"


class StrategyStore:
    """Keep the requested objective in the active database. Plans retain their own immutable choice."""

    def __init__(self, documents):
        """Restore a supported choice, with an explicit fault for unreadable settings."""
        self.documents = documents
        self.current, self.issue = Strategy.COST, None
        try:
            if documents.exists("current.json"):
                self.current = Strategy(documents.read("current.json"))
        except (ValueError, TypeError, OSError):
            self.issue = _UNREADABLE

        tolerance = self._read_tolerance()
        self.financial_tolerance = (
            tolerance if tolerance is not None else DEFAULT_FINANCIAL_TOLERANCE
        )
        self._tolerance_unreadable = tolerance is None
        if self._tolerance_unreadable:
            self.issue = _UNREADABLE

    def _read_tolerance(self):
        """Distinguish a missing document from a saved preference that cannot be read."""
        try:
            if self.documents.exists(_TOLERANCE_DOCUMENT):
                return FinancialTolerance(**self.documents.read(_TOLERANCE_DOCUMENT))
        except (ValueError, TypeError, OSError):
            return None
        return DEFAULT_FINANCIAL_TOLERANCE

    def save(self, strategy, *, tolerance=None):
        """Commit before changing live intent. Failed writes leave the old request intact."""
        strategy = Strategy(strategy)
        restored = (
            self._read_tolerance()
            if tolerance is None and self._tolerance_unreadable
            else tolerance
        )
        with self.documents.transaction():
            self.documents.write("current.json", strategy.value)
            if tolerance is not None:
                self.documents.write(_TOLERANCE_DOCUMENT, asdict(tolerance))
        if restored is not None:
            self.financial_tolerance = restored
            self._tolerance_unreadable = False
        self.current = strategy
        self.issue = _UNREADABLE if self._tolerance_unreadable else None
