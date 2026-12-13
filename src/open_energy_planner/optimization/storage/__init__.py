"""Persist the requested planning objective without rewriting archived plan strategies."""

from dataclasses import asdict

from open_energy_planner.optimization.domain import (
    DEFAULT_FINANCIAL_TOLERANCE,
    DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
    FinancialTolerance,
    Strategy,
    validate_solver_budget,
)

_TOLERANCE_DOCUMENT = "financial-tolerance.json"
_BUDGET_DOCUMENT = "solver-budget.json"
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
        budget = self._read_budget()
        self.solver_budget_s = budget if budget is not None else DEFAULT_SOLVER_TIME_LIMIT_SECONDS
        self._budget_unreadable = budget is None
        self._update_issue(self.issue is not None)

    def _read_tolerance(self):
        """Distinguish a missing document from a saved preference that cannot be read."""
        try:
            if self.documents.exists(_TOLERANCE_DOCUMENT):
                return FinancialTolerance(**self.documents.read(_TOLERANCE_DOCUMENT))
        except (ValueError, TypeError, OSError):
            return None
        return DEFAULT_FINANCIAL_TOLERANCE

    def _read_budget(self):
        """Use the original primary limit when the budget has never been configured."""
        try:
            if self.documents.exists(_BUDGET_DOCUMENT):
                return validate_solver_budget(self.documents.read(_BUDGET_DOCUMENT))
        except (ValueError, TypeError, OSError):
            return None
        return DEFAULT_SOLVER_TIME_LIMIT_SECONDS

    @property
    def solver_budget_override(self):
        """Keep default snapshots and worker calls compatible with older configurations."""
        if self.solver_budget_s != DEFAULT_SOLVER_TIME_LIMIT_SECONDS:
            return self.solver_budget_s
        return None

    def _update_issue(self, goal_unreadable=False):
        """Retain a configuration fault while any preference remains unreadable."""
        unreadable = goal_unreadable or self._tolerance_unreadable or self._budget_unreadable
        self.issue = _UNREADABLE if unreadable else None

    def save(self, strategy, *, tolerance=None, solver_budget_s=None):
        """Commit before changing live intent. Failed writes leave the old request intact."""
        strategy = Strategy(strategy)
        restored = (
            self._read_tolerance()
            if tolerance is None and self._tolerance_unreadable
            else tolerance
        )
        if solver_budget_s is not None:
            validate_solver_budget(solver_budget_s)
        with self.documents.transaction():
            self.documents.write("current.json", strategy.value)
            if tolerance is not None:
                self.documents.write(_TOLERANCE_DOCUMENT, asdict(tolerance))
            if solver_budget_s is not None:
                self.documents.write(_BUDGET_DOCUMENT, solver_budget_s)
        if restored is not None:
            self.financial_tolerance = restored
            self._tolerance_unreadable = False
        self.current = strategy
        if solver_budget_s is not None:
            self.solver_budget_s = solver_budget_s
            self._budget_unreadable = False
        self._update_issue()
