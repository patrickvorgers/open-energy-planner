"""Persist the requested planning objective without rewriting archived plan strategies."""

from dataclasses import asdict

from open_energy_planner.optimization.domain import (
    DEFAULT_FINANCIAL_TOLERANCE,
    FinancialTolerance,
    Strategy,
)

_TOLERANCE_DOCUMENT = "financial-tolerance.json"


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
            self.issue = "strategy_configuration_unreadable"

        self.financial_tolerance = DEFAULT_FINANCIAL_TOLERANCE
        try:
            if documents.exists(_TOLERANCE_DOCUMENT):
                self.financial_tolerance = FinancialTolerance(**documents.read(_TOLERANCE_DOCUMENT))
        except (ValueError, TypeError, OSError):
            self.issue = "strategy_configuration_unreadable"

    def save(self, strategy, *, tolerance=None):
        """Commit before changing live intent. Failed writes leave the old request intact."""
        strategy = Strategy(strategy)
        with self.documents.transaction():
            self.documents.write("current.json", strategy.value)
            self.documents.write(
                _TOLERANCE_DOCUMENT,
                asdict(tolerance if tolerance is not None else self.financial_tolerance),
            )
        if tolerance is not None:
            self.financial_tolerance = tolerance
        self.current, self.issue = strategy, None
