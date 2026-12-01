"""Contract compiler regressions for missing rate and counter evidence."""

from dataclasses import replace
from datetime import timedelta

import pytest

from open_energy_planner.contracts.bonus import BonusRule
from open_energy_planner.contracts.calculation.formula import Formula
from open_energy_planner.contracts.compilation import BonusCompiler
from open_energy_planner.contracts.model import TariffCalculator
from open_energy_planner.prices.model import combine
from tests.app.contract.test_contract_prices import NOW, contract, price_series


def test_price_preview_retains_base_prices_when_only_the_bonus_rate_fails():
    """Division by zero at market 0.20 leaves the base tariff. Market 0.30 pays 0.30 extra."""
    rule = BonusRule("preview", NOW - timedelta(days=1), Formula("0.03 / abs(market - 0.20)"), 7500)
    schedule = replace(contract(), bonuses=(rule,))
    timeline = combine((price_series((0.20, 0.30)),), NOW, market_area="NL", hours=0.5)
    tariffs = TariffCalculator().calculate(timeline, schedule)

    preview = BonusCompiler().preview(schedule, tariffs)

    assert [row.tariff for row in preview] == list(tariffs)
    assert [row.bonus_rate for row in preview] == [None, pytest.approx(0.30)]
    assert [row.issue for row in preview] == ["bonus_rate_unavailable", None]


def test_current_bonus_evidence_only_requires_baselines_for_requested_families():
    """An unrequested family contributes nothing. Its missing baseline blocks the requested family."""
    rule = BonusRule("preview", NOW - timedelta(days=1), Formula("0.03"), 7500)
    schedule = replace(contract(), bonuses=(rule,))
    compiler = BonusCompiler()

    assert compiler.current_evidence(schedule, NOW, None, None, None, identities={"excluded"}) == ()
    with pytest.raises(ValueError, match="bonus_counter_baseline_required"):
        compiler.current_evidence(schedule, NOW, None, None, None, identities={"preview"})
