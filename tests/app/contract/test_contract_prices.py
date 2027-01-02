"""Independent contract arithmetic, effective boundaries, persistence and planner scenarios."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from open_energy_planner.contracts.calculation.formula import Formula
from open_energy_planner.contracts.model import TariffCalculator
from open_energy_planner.contracts.storage import ContractStore
from open_energy_planner.contracts.wire import parse_contract
from open_energy_planner.home_assistant.observation_wire import parse_report
from open_energy_planner.home_assistant.observations import (
    InputsUnavailable,
    SnapshotAssembler,
)
from open_energy_planner.installation.commands import execution_document
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval
from open_energy_planner.optimization.export_bonus import ExportBonus
from open_energy_planner.planning_policy import planning_grid
from open_energy_planner.prices.model import PriceKind, PricePoint, combine
from tests.app.contract.support.pricing import NOW, Future, contract, input_source, price_series
from tests.app.contract.support.settings import settings
from tests.database.support.archive import corrupt_document, make_store, read_document
from tests.ha_contract.support.observations import configuration, report_body


@pytest.mark.parametrize(
    "market, expected", [(0, 0.1308481), (0.10, 0.2518481), (-0.10, 0.0098481)]
)
def test_documented_2026_import_example_keeps_tax_precision_and_does_not_tax_the_inclusive_fee(
    market, expected
):
    """2026 tax at 0.09161 is VAT-exclusive. The 0.02 fee already includes VAT, so a zero market costs 0.1308481 rather than double-taxing the fee."""
    assert Formula("(market + 0.09161) * 1.21 + 0.02").evaluate(market) == pytest.approx(
        expected, abs=1e-12
    )


@pytest.mark.parametrize("market,expected", [(0, 0.1327481), (0.1, 0.2537481), (-0.1, 0.0117481)])
def test_nextenergy_example_adds_the_inclusive_purchase_fee_after_vat(market, expected):
    """The advertised 0.0219 fee is already inclusive. Preserve 2026 tax precision and add no second VAT charge on that fee."""
    assert Formula("(market + 0.09161) * 1.21 + 0.0219").evaluate(market) == pytest.approx(
        expected, abs=1e-12
    )


def test_island_mode_does_not_require_export_counter_baseline(tmp_path):
    """Zero grid export cannot earn a bonus, so an unavailable annual counter must not block planning."""
    body = settings()
    body["bonuses"] = [
        {
            "rule_id": "solar",
            "effective_from": "2026-01-01T00:00:00+00:00",
            "rate_formula": "0.04",
            "cap_kwh": 100,
            "timezone": "UTC",
        }
    ]
    source = input_source(tmp_path, rules=parse_contract(body, NOW - timedelta(hours=1)))
    config = configuration()
    with pytest.raises(InputsUnavailable, match="bonus_counter_baseline_required"):
        source.current(config, NOW)
    island = source.current(config, NOW, island_mode=True)
    assert island.problem.grid_import_limit_w == island.problem.grid_export_limit_w == 0
    assert not island.problem.export_bonuses
    assert not island.bonus_evidence
    assert island.problem.intervals[0].buy_price == pytest.approx(0.242)


@pytest.mark.parametrize("same_revision", [True, False])
def test_contract_basis_reports_only_matching_expired_forecast(tmp_path, same_revision):
    """Keep the upstream deadline through contract admission without revealing another revision."""
    config = configuration()

    class ExpiredFuture(Future):
        """Return expired cached evidence with its source and original deadline."""

        def current(self, config, now, *, report=None):
            """Choose whether the upstream revision still matches the active installation."""
            result = super().current(config, now, report=report)
            return replace(
                result,
                config_revision=config.revision if same_revision else "another-revision",
                expiry_source="Solar production forecast",
                valid_until=NOW,
            )

    source = input_source(tmp_path, future=ExpiredFuture())
    with pytest.raises(InputsUnavailable, match="forecast_or_prices_invalid") as rejected:
        source.current(config, NOW)
    if same_revision:
        assert rejected.value.block_text.expired_at == NOW
        assert "Solar production forecast" in rejected.value.block_text.message
    else:
        assert rejected.value.block_text is None


@pytest.mark.parametrize(
    "market,buy,sell", [(-0.2, -0.121, -0.22), (0, 0.121, -0.02), (0.2, 0.363, 0.18)]
)
def test_import_and_export_have_independently_checked_signs(market, buy, sell):
    """Apply a 0.10 surcharge then 21% tax to import, and subtract 0.02 from export revenue."""
    rules = contract()
    assert rules.periods[0].import_formula.evaluate(market) == pytest.approx(buy)
    assert rules.periods[0].export_formula.evaluate(market) == pytest.approx(sell)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("min(market, 0)", -0.2),
        ("max(0, market)", 0),
        ("abs(market)", 0.2),
        ("-market + +0.1", 0.3),
        ("market / 2", -0.1),
        ("0.1 + 0.2", 0.3),
    ],
)
def test_safe_arithmetic_functions_and_decimal_literals(text, expected):
    """Evaluate supported arithmetic at -0.2. Decimal 0.1 + 0.2 converts to exactly the same float as 0.3."""
    assert Formula(text).evaluate(-0.2) == expected


@pytest.mark.parametrize(
    "text",
    [
        "__import__('os')",
        "market.real",
        "market[0]",
        "[market]",
        "lambda: market",
        "market ** 2",
        "market > 0",
        "True",
        "unknown + 1",
        "sum(market)",
        "max(market, key=abs)",
        "abs(market, 0)",
        "max()",
        "1e999",
        "0x10",
        "1e-99999999999999999999999999999999",
        "9" * 400,
        "market + " * 100 + "0",
        "",
    ],
)
def test_unsupported_formula_syntax_is_rejected_before_use(text):
    """Reject executable, ambiguous or oversized syntax rather than executing or simplifying it."""
    with pytest.raises(ValueError):
        Formula(text)


@pytest.mark.parametrize("text,market", [("1 / market", 0), ("1000000 * market", 2)])
def test_undefined_or_excessive_actual_prices_are_not_zero(text, market):
    """Reject division by zero or an excessive calculated rate rather than inventing a free tariff."""
    with pytest.raises(ValueError):
        Formula(text).evaluate(market)


def test_preview_is_explicit_and_does_not_guarantee_all_future_prices():
    """Preview standard examples, then reject a different actual price at the formula's singularity."""
    rules = contract(buy="1 / (market - 0.3)")
    assert len(rules.preview()[0]) == 3
    with pytest.raises(ValueError):
        rules.periods[0].import_formula.evaluate(0.3)
    with pytest.raises(ValueError):
        contract(buy="1 / market")


def test_contract_period_boundary_selects_new_rules_at_exact_instant():
    """Split one wholesale hour at 12:30. The half-open new period charges 0.5 instead of 0.3."""
    rules = contract(buy="market + 0.1")
    first = replace(rules.periods[0], effective_until=NOW + timedelta(minutes=30))
    second = replace(
        first,
        effective_from=first.effective_until,
        effective_until=None,
        import_formula=Formula("market + 0.3"),
    )
    rules = replace(rules, periods=(first, second))
    result = TariffCalculator().calculate(
        combine((price_series((0.2,), minutes=60),), NOW, market_area="NL", hours=1), rules
    )
    assert [(item.start, item.end, item.buy_price, item.period_index) for item in result] == [
        (NOW, NOW + timedelta(minutes=15), 0.3, 0),
        (NOW + timedelta(minutes=15), NOW + timedelta(minutes=30), 0.3, 0),
        (NOW + timedelta(minutes=30), NOW + timedelta(minutes=45), 0.5, 1),
        (NOW + timedelta(minutes=45), NOW + timedelta(hours=1), 0.5, 1),
    ]


@pytest.mark.parametrize(
    "fault", ["overlap", "unordered", "gap", "naive", "currency", "area", "bonus"]
)
def test_unsupported_contracts_and_missing_coverage_fail_explicitly(fault):
    """Reject ambiguous periods, missing coverage/identity and unsupported bonus fields without applying defaults."""
    body = settings()
    if fault in ("overlap", "unordered"):
        body["periods"] *= 2
    elif fault == "gap":
        body["periods"][0]["effective_from"] = (NOW + timedelta(hours=1)).isoformat()
    elif fault == "naive":
        body["periods"][0]["effective_from"] = "2026-01-01T00:00:00"
    elif fault in ("currency", "area"):
        body["currency" if fault == "currency" else "market_area"] = "wrong"
    else:
        body["bonus"] = {"rate": 1}
    with pytest.raises((ValueError, TypeError)):
        rules = parse_contract(body, NOW)
        TariffCalculator().calculate(combine((price_series(),), NOW, market_area="NL"), rules)


def test_archive_corrections_preserve_original_rule_text_and_reference(tmp_path):
    """Correct past formula text in a new revision. Reload both original and corrected rules independently."""
    store = make_store(tmp_path, ContractStore)
    old = contract()
    store.save(old)
    original = read_document(tmp_path, "contracts", f"{old.version}.json")
    corrected = replace(contract(buy="market + 0.05"), recorded_at=NOW)
    store.save(corrected)
    assert store.load(old.version) == old
    assert store.load(corrected.version) == corrected
    assert make_store(tmp_path, ContractStore).current == corrected
    assert read_document(tmp_path, "contracts", f"{old.version}.json") == original
    assert corrected.version != old.version


def test_optional_rule_name_preserves_tariffs_and_unnamed_archive(tmp_path):
    """Archive valid tariffs independently from names and restore the current names after restart."""
    store = make_store(tmp_path, ContractStore)
    original = contract()
    assert original.version == "b47ff6c25617d36c668b52c79d3bc09eb3e43bc160b6354b4d87f7406d3ea461"
    store.save(original)
    body = settings()
    body["periods"][0]["name"] = "  Winter\u00a0rates  "
    assert parse_contract(body, original.recorded_at).version == original.version
    named = parse_contract(body, NOW)
    store.save(named)
    assert named.version != original.version
    assert named.preview() == original.preview()
    reopened = make_store(tmp_path, ContractStore)
    assert reopened.current.periods[0].name == "Winter\u00a0rates"
    assert reopened.load(original.version) == original
    archived = reopened.load(named.version)
    assert archived.periods[0].name is None
    assert archived.preview() == named.preview()
    document = json.loads(read_document(tmp_path, "contracts", f"{named.version}.json"))
    assert "name" not in document["periods"][0]
    for malformed in ("null", json.dumps({"version": named.version, "names": "not a list"})):
        corrupt_document(tmp_path, "contracts", "current-rule-names.json", malformed)
        assert make_store(tmp_path, ContractStore).current == archived
    body["periods"][0]["name"] = "  "
    reopened.save(parse_contract(body, NOW))
    assert make_store(tmp_path, ContractStore).current == archived


@pytest.mark.parametrize("name", [42, "a" * 81, "two\nlines"])
def test_invalid_rule_name_is_rejected(name):
    """Reject non-text, overlong and multiline labels at the contract boundary."""
    body = settings()
    body["periods"][0]["name"] = name
    with pytest.raises((TypeError, ValueError), match="[Pp]rice rule name"):
        parse_contract(body, NOW)


def test_failed_pointer_save_does_not_publish_new_contract(tmp_path, monkeypatch):
    """Fail the final atomic pointer replacement. Retain the previous current revision in memory and on disk."""
    store = make_store(tmp_path, ContractStore)
    old, new = contract(), contract(buy="market")
    old = replace(old, periods=(replace(old.periods[0], name="Original label"),))
    new = replace(new, periods=(replace(new.periods[0], name="Replacement label"),))
    store.save(old)
    replace_file = store._replace

    def fail_pointer(path, body):
        """Allow immutable archive creation but fail advancement of the authoritative pointer."""
        if path == store.current_name:
            raise OSError("fixture disk failure")
        replace_file(path, body)

    monkeypatch.setattr(store, "_replace", fail_pointer)
    with pytest.raises(OSError):
        store.save(new)
    assert store.current == make_store(tmp_path, ContractStore).current == old


@pytest.mark.parametrize("data", ["null", "[]", "42", '"../outside"'])
def test_structurally_corrupt_contract_cache_is_reported_without_deletion(tmp_path, data):
    """Reject unusable references or archive objects while preserving all original bytes for diagnosis."""
    store = make_store(tmp_path, ContractStore)
    store.save(contract())
    corrupt_document(tmp_path, "contracts", f"{contract().version}.json", data)
    recovered = make_store(tmp_path, ContractStore)
    assert recovered.current is None
    assert recovered.issue == "contract_cache_unreadable"
    assert read_document(tmp_path, "contracts", f"{contract().version}.json") == data


def test_planning_basis_uses_effective_rates_and_preserves_exact_evidence(tmp_path):
    """Overwrite 999 placeholders with 0.242/0.605 import costs and preserve source/rule evidence in the snapshot."""
    config = configuration()
    source = input_source(tmp_path)
    basis = source.current(config, NOW)
    assert [step.buy_price for step in basis.problem.intervals] == [0.242, 0.605]
    assert [step.sell_price for step in basis.problem.intervals] == [0.08, 0.38]
    report = parse_report(report_body(now=NOW), config, NOW)
    snapshot = SnapshotAssembler().build(config, report, basis, NOW)
    assert snapshot.contract_version == contract().version
    assert snapshot.price_version != "unused-placeholder"
    record = snapshot.record()
    assert record["tariff_evidence"][0]["market_price"] == 0.1
    assert record["tariff_evidence"][0]["source_version"] == price_series().version
    assert record["tariff_evidence"][0]["price_kind"] == "published"


def test_corrected_contract_changes_future_version_without_mutating_old_snapshot(tmp_path):
    """Apply a correction to new planning only. Old snapshot bytes and effective rates remain fixed."""
    config = configuration()
    source = input_source(tmp_path)
    old = source.current(config, NOW)
    report = parse_report(report_body(), config, NOW)
    snapshot = SnapshotAssembler().build(config, report, old, NOW)
    encoded = json.dumps(snapshot.record(), sort_keys=True)
    source.contract = lambda: contract(buy="market")
    new = source.current(config, NOW)
    assert new.price_version != old.price_version
    assert new.problem.intervals[0].buy_price == 0.1
    assert old.problem.intervals[0].buy_price == 0.242
    assert json.dumps(snapshot.record(), sort_keys=True) == encoded


def test_effective_version_tracks_selected_rates_not_receipt_or_rolling_time(tmp_path):
    """Changing issue precedence changes selected tariffs/version. Receipt-only refresh and a rolling start do not."""
    source = input_source(tmp_path)
    prices = source.prices()
    first = replace(price_series(), issued_at=NOW - timedelta(hours=2))
    second = replace(
        price_series((0.2, 0.2)), source_id="second", issued_at=NOW - timedelta(hours=3)
    )
    prices.series = (first, second)
    semantic = prices.version
    original = source.current(configuration(), NOW)
    prices.series = (first, replace(second, issued_at=NOW - timedelta(hours=1)))
    assert prices.version == semantic
    revised = source.current(configuration(), NOW)
    assert revised.problem.intervals[0].buy_price == pytest.approx(0.363)
    assert original.problem.intervals[0].buy_price == pytest.approx(0.242)
    assert revised.price_version != original.price_version
    prices.series = tuple(
        replace(item, received_at=NOW + timedelta(seconds=1)) for item in prices.series
    )
    refreshed = source.current(configuration(), NOW + timedelta(seconds=1))
    assert refreshed.price_version == revised.price_version


def test_partial_step_and_shortened_price_horizon_preserve_energy_rates(tmp_path):
    """Start halfway through a quarter with only that quarter priced. Retain half its forecast energy and source expiry."""
    future = Future((Interval(NOW, 0.25, 999, 999, load_kwh=0.4),))
    prices = replace(
        price_series((0.1,), kind=PriceKind.FORECAST), expires_at=NOW + timedelta(minutes=10)
    )
    source = input_source(tmp_path, series=prices, future=future)
    result = source.current(configuration(), NOW + timedelta(minutes=7, seconds=30))
    assert result.problem.intervals[0].duration_h == 0.125
    assert result.problem.intervals[0].load_kwh == 0.2
    assert result.valid_until == NOW + timedelta(minutes=10)
    assert result.expiry_source == "Market prices from price-fixture"


def test_fresh_tail_wins_then_recent_stale_prices_cover_missing_quarters(tmp_path):
    """Build new executable tariffs from final rates, fresh alternatives and the bounded cached tail."""
    end = NOW + timedelta(hours=1)
    steps = tuple(
        Interval(NOW + timedelta(minutes=15 * index), 0.25, 999, 999) for index in range(4)
    )
    published = price_series((0.1,))
    source = input_source(tmp_path, series=published, future=Future(steps))
    prices = source.prices()
    old = replace(
        price_series((0.2,) * 4, kind=PriceKind.FORECAST),
        source_id="old-forecast",
        expires_at=NOW,
    )
    recent = replace(
        old,
        source_id="fresh-forecast",
        expires_at=end,
        points=(replace(old.points[1], value=0.3),),
    )
    prices.series = (published, old, recent)
    result = source.current(configuration(), NOW)
    assert [rate.market_price for rate in result.tariff_evidence] == [0.1, 0.3, 0.2, 0.2]
    assert result.valid_until == end
    assert prices.timeline(NOW, allow_stale=True).stale_sources == ("old-forecast",)
    assert prices.timeline(NOW).covered_until == NOW + timedelta(minutes=30)
    prices.series = (published, replace(old, expires_at=NOW - timedelta(days=1)), recent)
    shortened = source.current(configuration(), NOW)
    assert len(shortened.problem.intervals) == 2


def test_unused_forecast_does_not_affect_publication_deadline_or_price_version(tmp_path):
    """Published command prices remain authoritative even when a reference forecast changes."""
    source = input_source(tmp_path)
    prices = source.prices()
    old = replace(
        price_series((0.9, 0.8), kind=PriceKind.FORECAST),
        source_id="reference",
        expires_at=NOW + timedelta(seconds=5),
    )
    prices.series = (*prices.series, old)
    before = source.current(configuration(), NOW)
    prices.series = (
        prices.series[0],
        replace(
            old,
            points=(replace(old.points[0], value=3.0), old.points[1]),
        ),
    )
    after = source.current(configuration(), NOW)
    assert before.valid_until == after.valid_until == NOW + timedelta(hours=1)
    assert before.price_version == after.price_version
    assert before.tariff_evidence == after.tariff_evidence


def test_price_and_contract_boundary_inside_current_quarter_blocks_approximation(tmp_path):
    """Split a seven-minute contract boundary for billing while preserving the original quarter's control group."""
    rules = contract(buy="market")
    first = replace(rules.periods[0], effective_until=NOW + timedelta(minutes=7))
    second = replace(
        first,
        effective_from=first.effective_until,
        effective_until=None,
        import_formula=Formula("market + 0.1"),
    )
    future = Future(
        (
            Interval(NOW, 0.25, 999, 999, load_kwh=0.30, pv_kwh=0.15, control_group="initial"),
            Interval(NOW + timedelta(minutes=15), 0.25, 999, 999),
        )
    )
    source = input_source(tmp_path, rules=replace(rules, periods=(first, second)), future=future)
    result = source.current(configuration(), NOW)
    steps = result.problem.intervals
    assert [step.buy_price for step in steps] == pytest.approx([0.1, 0.2, 0.5])
    assert [step.duration_h for step in steps] == pytest.approx([7 / 60, 8 / 60, 0.25])
    assert steps[0].control_group == steps[1].control_group == "initial"
    assert steps[2].control_group != "initial"
    assert [step.load_kwh for step in steps] == pytest.approx([0.14, 0.16, 0])
    assert [step.pv_kwh for step in steps] == pytest.approx([0.07, 0.08, 0])
    assert [step.pv_sources[0][0] for step in steps] == ["pv", "pv", "pv"]
    assert [step.pv_sources[0][1] for step in steps] == pytest.approx([0.07, 0.08, 0])
    assert [
        (tariff.start, tariff.end, tariff.period_index) for tariff in result.tariff_evidence
    ] == [
        (NOW, NOW + timedelta(minutes=7), 0),
        (NOW + timedelta(minutes=7), NOW + timedelta(minutes=15), 1),
        (NOW + timedelta(minutes=15), NOW + timedelta(minutes=30), 1),
    ]


def test_billing_preserves_off_grid_tariff_origins_and_stops_at_first_gap(tmp_path):
    """Price source and contract edges split billing exactly, within the original control groups."""

    def instant(minutes):
        return NOW + timedelta(minutes=minutes)

    rules = contract(buy="market")
    first = replace(rules.periods[0], effective_until=instant(18))
    second = replace(
        first,
        effective_from=instant(18),
        effective_until=None,
        import_formula=Formula("market + 0.1"),
    )
    prices = replace(
        price_series(),
        points=(
            PricePoint(NOW, instant(20), -0.1, PriceKind.PUBLISHED, 60),
            PricePoint(instant(20), instant(35), 0.3, PriceKind.PUBLISHED, 15),
            PricePoint(instant(45), instant(60), 0.6, PriceKind.PUBLISHED, 15),
        ),
    )
    future = Future(
        tuple(
            Interval(
                instant(offset),
                0.25,
                999,
                999,
                load_kwh=0.3,
                pv_kwh=0.15,
                control_group=f"quarter-{offset}",
            )
            for offset in (0, 15, 30, 45)
        )
    )
    source = input_source(
        tmp_path, rules=replace(rules, periods=(first, second)), series=prices, future=future
    )

    result = source.current(configuration(), instant(7))

    intervals, tariffs = result.problem.intervals, result.tariff_evidence
    assert [(row.start, row.end) for row in tariffs] == [
        (instant(left), instant(right))
        for left, right in ((7, 15), (15, 18), (18, 20), (20, 30), (30, 35))
    ]
    assert [step.buy_price for step in intervals] == pytest.approx((-0.1, -0.1, 0.0, 0.4, 0.4))
    assert [step.load_kwh for step in intervals] == pytest.approx((0.16, 0.06, 0.04, 0.2, 0.1))
    assert [step.pv_sources[0][1] for step in intervals] == pytest.approx(
        (0.08, 0.03, 0.02, 0.1, 0.05)
    )
    assert [step.control_group for step in intervals] == [
        "quarter-0",
        "quarter-15",
        "quarter-15",
        "quarter-15",
        "quarter-30",
    ]
    assert [tariff.native_resolution_minutes for tariff in tariffs] == [60, 60, 60, 15, 15]
    assert [tariff.period_index for tariff in tariffs] == [0, 0, 1, 1, 1]
    assert all(tariff.source_version == prices.version for tariff in tariffs)


@pytest.mark.parametrize("expired", [False, True])
def test_terminal_valuation_uses_only_current_post_horizon_prices(tmp_path, expired):
    """Use the trailing command window when only expired forecasts extend the horizon."""
    source = input_source(tmp_path, future=Future(battery=Battery(1, 0)))
    prices = source.prices()
    forecast = price_series((0.2,) * 3, kind=PriceKind.FORECAST)
    prices.series = (
        price_series((0.1, 0.1)),
        replace(
            forecast,
            source_id="terminal-forecast",
            expires_at=NOW if expired else NOW + timedelta(hours=1),
            points=forecast.points[2:],
        ),
    )
    basis = source.current(configuration(), NOW)
    assert [row.market_price for row in basis.tariff_evidence] == [0.1, 0.1]
    (curve,) = basis.problem.terminal_valuations
    if expired:
        assert curve.price_basis == "trailing_window_proxy"
        assert curve.tariff_evidence == ()
    else:
        assert curve.price_basis == "post_horizon_prices"
        assert [row.market_price for row in curve.tariff_evidence] == [0.2]


def test_invalid_later_tariff_stops_terminal_evidence_without_blocking_commands(tmp_path):
    """After an invalid later tariff, retain the valid extension prefix and all command tariffs."""
    source = input_source(
        tmp_path,
        future=Future(battery=Battery(1, 0)),
        series=price_series((0.1, 0.1, 0.2, 0.4, 0.3)),
        rules=contract(buy="1 / (0.4 - market)", sell="market"),
    )

    basis = source.current(configuration(), NOW)

    assert [row.market_price for row in basis.tariff_evidence] == [0.1, 0.1]
    (curve,) = basis.problem.terminal_valuations
    assert curve.price_basis == "post_horizon_prices"
    assert curve.window_start == NOW + timedelta(minutes=30)
    assert curve.window_end == NOW + timedelta(minutes=45)
    assert [row.market_price for row in curve.tariff_evidence] == [0.2]


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("contract", "contract_not_configured"),
        ("prices", "market_prices_unavailable"),
        ("forecasts", "forecasts_not_configured"),
        ("expired", "tariff_coverage_gap"),
        ("forecast_starts_late", "tariff_coverage_gap"),
        ("forecast_too_long", "unsupported_forecast_horizon"),
        ("formula", "contract_or_market_prices_invalid"),
    ],
)
def test_missing_or_unusable_components_block_planning_without_defaults(tmp_path, fault, reason):
    """Remove a required pricing component. Expose the exact readiness reason and never use placeholder rates."""
    source = input_source(tmp_path)
    if fault == "contract":
        source.contract = lambda: None
    elif fault == "prices":
        source.prices = lambda: None
    elif fault == "forecasts":
        source.future = None
    elif fault == "forecast_starts_late":
        source.future = Future((Interval(NOW + timedelta(minutes=5), 0.25, 999, 999),))
    elif fault == "forecast_too_long":
        source.future = Future((Interval(NOW, 49, 999, 999),))
    elif fault == "formula":
        source.contract = lambda: contract(buy="1 / (market - 0.4)")
    else:
        prices = source.prices()
        prices.series = (
            replace(price_series(kind=PriceKind.FORECAST), expires_at=NOW - timedelta(days=1)),
        )
    with pytest.raises(InputsUnavailable, match=reason) as failure:
        source.current(configuration(), NOW)
    assert failure.value.retains_commands is (fault == "expired")


@pytest.mark.parametrize(
    ("recorded_at", "with_prices", "reason"),
    [
        (None, False, "contract_not_configured"),
        (NOW + timedelta(seconds=1), False, "market_prices_unavailable"),
        (NOW + timedelta(seconds=1), True, "contract_revision_from_future"),
    ],
)
def test_unready_tariff_inputs_reject_before_reading_forecasts(
    tmp_path, recorded_at, with_prices, reason
):
    """Report the first unavailable tariff input without asking the forecast for a planning basis."""
    source = input_source(tmp_path)
    rules = replace(contract(), recorded_at=recorded_at) if recorded_at else None
    source.contract = lambda: rules
    if not with_prices:
        source.prices = lambda: None

    def unexpected_forecast(*_arguments, **_options):
        """Detect a forecast read before both tariffs and prices are ready."""
        pytest.fail("Forecast must remain unread until contract and market prices are ready")

    source.future.current = unexpected_forecast

    with pytest.raises(InputsUnavailable, match=f"^{reason}$"):
        source.current(configuration(), NOW)


def test_rolling_reads_do_not_churn_effective_price_version(tmp_path):
    """Read the same source/rules a minute later. Clipping changes evidence times but not the semantic price revision."""
    source = input_source(tmp_path)
    first = source.current(configuration(), NOW)
    later = source.current(configuration(), NOW + timedelta(minutes=1))
    assert first.price_version == later.price_version
    assert first.tariff_evidence[0].start != later.tariff_evidence[0].start


def test_forecast_source_cannot_inject_an_unconfigured_bonus(tmp_path):
    """Only saved contract rules supply compensation, even when an injected forecast contains a bonus."""
    source = input_source(tmp_path)
    source.future.problem = replace(
        source.future.problem,
        export_bonuses=(ExportBonus("unconfigured", (0.1, 0.1), (1, 1), ("year", "year"), 0),),
    )
    with pytest.raises(InputsUnavailable, match="unsupported_contract_bonus"):
        source.current(configuration(), NOW)


@pytest.mark.parametrize("with_selection", [False, True])
def test_48_hour_grid_keeps_quarter_controls_with_mixed_price_resolutions(tmp_path, with_selection):
    """Keep exact tariffs across 192 quarters and a stable price revision as lead-bucket splits move."""
    intervals = tuple(
        Interval(start, duration, 999, 999, load_kwh=duration)
        for start, duration in planning_grid(NOW)
    )
    published = price_series((0.1,) * 96)
    forecast = price_series((0.2,) * 48, minutes=60, kind=PriceKind.FORECAST)
    points = published.points + forecast.points[24:]
    source = input_source(
        tmp_path,
        series=replace(published, points=points),
        future=Future(intervals),
    )
    prices = source.prices()
    if with_selection:
        from open_energy_planner.prices.selection import ForecastSelection
        from open_energy_planner.prices.storage.adapters.selection_store import (
            SqlAlchemySelectionStore,
        )

        prices.selection = ForecastSelection(
            SqlAlchemySelectionStore(prices.store.documents.engine),
            "NL",
            "price-fixture",
            "alternative",
        )
    result = source.current(configuration(), NOW)
    assert len(result.problem.intervals) == 192
    assert len({step.control_group for step in result.problem.intervals}) == 192
    assert sum(step.duration_h for step in result.problem.intervals) == 48
    assert sum(step.load_kwh for step in result.problem.intervals) == 48
    assert result.problem.intervals[95].buy_price == 0.242
    assert result.problem.intervals[96].buy_price == 0.363
    assert result.tariff_evidence[96].price_kind == "forecast"
    assert result.tariff_evidence[96].native_resolution_minutes == 60
    later = source.current(configuration(), NOW + timedelta(minutes=5))
    assert later.price_version == result.price_version
    assert later.tariff_evidence[0].start != result.tariff_evidence[0].start
    if with_selection:
        assert later.tariff_evidence[96].start == result.tariff_evidence[96].start
    original = prices.series[0]
    changed = list(original.points)
    changed[96] = replace(changed[96], value=0.3)
    prices.series = (replace(original, points=tuple(changed)),)
    corrected = source.current(configuration(), NOW + timedelta(minutes=5))
    assert corrected.price_version != later.price_version
    assert corrected.problem.intervals[96].buy_price == 0.484


@pytest.mark.planner_scenario
def test_effective_tariffs_change_optimal_battery_decision_and_independent_cost(tmp_path):
    """A 0.5 import surcharge makes 0.6/0.9 buys exceed 0.1/0.4 sales, so cycling an empty battery loses money and idle costs zero."""
    battery = Battery(1, 0, charge_limit_w=4000, discharge_limit_w=4000)
    future = Future(battery=battery)
    source = input_source(
        tmp_path, rules=contract(buy="market + 0.5", sell="market"), future=future
    )
    problem = source.current(configuration(), NOW).problem
    result = HighsSolver().solve(problem)
    costs = validate(problem, result.plan)
    assert costs.objective == pytest.approx(0)
    assert all(
        flow.batteries[0].charge_kwh == 0 and flow.batteries[0].discharge_kwh == 0
        for flow in result.plan.flows
    )


@pytest.mark.planner_scenario
def test_negative_effective_import_tariff_rewards_exactly_one_kwh(tmp_path):
    """A -0.2 wholesale quarter plus 0.1 surcharge pays 0.1 for one kWh. The next zero-revenue quarter preserves the zero-cost terminal stock."""
    battery = Battery(1, 0, charge_limit_w=4000, discharge_limit_w=0)
    source = input_source(
        tmp_path,
        rules=contract(buy="market + 0.1", sell="0"),
        series=price_series((-0.2, 0.4)),
        future=Future(battery=battery),
    )
    problem = source.current(configuration(), NOW).problem
    result = HighsSolver().solve(problem)
    costs = validate(problem, result.plan)
    assert costs.import_cost == pytest.approx(-0.1)
    assert result.plan.flows[0].batteries[0].charge_kwh == pytest.approx(1)
    assert result.plan.flows[-1].batteries[0].end_kwh == pytest.approx(1)


@pytest.mark.parametrize("fault", ["expiry", "gap", "same_start"])
def test_price_rules_cannot_expire_or_leave_a_gap_after_the_first_start(fault):
    """A new start replaces the old tariff. A separate final expiry, gap or equal start cannot leave ambiguous coverage."""
    current = contract()
    first = replace(current.periods[0], effective_until=NOW)
    second = replace(current.periods[0], effective_from=NOW)
    periods = (first, second)
    if fault == "expiry":
        periods = (first,)
    elif fault == "gap":
        periods = (first, replace(second, effective_from=NOW + timedelta(minutes=15)))
    else:
        periods = (
            replace(first, effective_from=NOW, effective_until=NOW + timedelta(minutes=15)),
            second,
        )
    with pytest.raises(ValueError):
        replace(current, periods=periods)


def test_hourly_prices_preserve_quarter_controls_for_an_unaligned_hour_start(tmp_path):
    """A :15 start keeps all 192 quarter controls and 48 kWh under native hourly prices."""
    start = NOW + timedelta(minutes=15)
    future = Future(
        tuple(
            Interval(begin, duration, 999, 999, load_kwh=duration)
            for begin, duration in planning_grid(start)
        )
    )
    source = input_source(tmp_path, series=price_series((0.1,) * 49, minutes=60), future=future)
    result = source.current(configuration(), start)
    steps = result.problem.intervals
    assert len(steps) == 192
    assert sum(step.duration_h for step in steps) == 48
    assert sum(step.load_kwh for step in steps) == 48
    assert steps[-1].start + timedelta(hours=steps[-1].duration_h) == start + timedelta(hours=48)
    assert len({step.control_group for step in steps}) == 192
    assert all(step.duration_h == 0.25 for step in steps)
    assert all(evidence.native_resolution_minutes == 60 for evidence in result.tariff_evidence)


@pytest.mark.planner_scenario
def test_second_day_battery_uses_one_cheap_quarter_at_the_grid_import_limit(tmp_path):
    """At 1 kW, exactly 0.25 kWh fits in one negative-priced quarter on day two."""
    late_quarter = 101
    battery = Battery(1, 0, charge_limit_w=4000, discharge_limit_w=0)
    future = Future(
        tuple(Interval(start, duration, 0, 0) for start, duration in planning_grid(NOW)),
        battery=battery,
    )
    future.problem = replace(future.problem, grid_import_limit_w=1000)
    rates = [0.4] * 192
    rates[late_quarter] = -0.2
    source = input_source(
        tmp_path, rules=contract(buy="market", sell="0"), series=price_series(rates), future=future
    )
    prepared = source.current(configuration(), NOW).problem
    result = HighsSolver().solve(prepared)
    costs = validate(prepared, result.plan)
    assert costs.import_cost == pytest.approx(-0.05)
    assert result.plan.flows[late_quarter].grid_import == pytest.approx(0.25)
    assert sum(flow.grid_import for flow in result.plan.flows) == pytest.approx(0.25)


def test_price_preview_uses_exact_paid_window_and_price_condition_without_volume():
    """At .10 market the .012 bonus pays only 12:15-12:20 UTC. Negative market and other times keep the base rate, even with a zero cap."""
    from decimal import Decimal

    from open_energy_planner.contracts.bonus import BonusRule
    from open_energy_planner.contracts.calculation.condition import (
        ComparisonCondition,
        ComparisonOperator,
    )
    from open_energy_planner.contracts.compilation import BonusCompiler

    bonus = BonusRule(
        "preview",
        NOW - timedelta(days=1),
        Formula("0.10 * (market + 0.02)"),
        0,
        timezone="UTC",
        window="clock",
        start_time="12:10",
        end_time="12:20",
        price_condition=ComparisonCondition(
            Formula("market + 0.02"), ComparisonOperator.GREATER_THAN, Decimal(0)
        ),
    )
    schedule = replace(contract(), bonuses=(bonus,))
    timeline = combine((price_series((-0.05, 0.10)),), NOW, market_area="NL", hours=0.5)
    tariffs = TariffCalculator().calculate(timeline, schedule)
    preview = BonusCompiler().preview(schedule, tariffs)
    assert [(row.tariff.start.minute, row.tariff.end.minute) for row in preview] == [
        (0, 10),
        (10, 15),
        (15, 20),
        (20, 30),
    ]
    assert [row.bonus_rate for row in preview] == pytest.approx([0, 0, 0.012, 0])
    assert [row.tariff.sell_price + row.bonus_rate for row in preview] == pytest.approx(
        [-0.07, -0.07, 0.092, 0.08]
    )
    assert all(row.issue is None for row in preview)


def test_price_preview_retains_base_prices_when_daylight_location_is_missing():
    """Unknown daylight leaves an unknown bonus. It cannot erase a known .08 export tariff or masquerade as a zero bonus."""
    from open_energy_planner.contracts.bonus import BonusRule
    from open_energy_planner.contracts.compilation import BonusCompiler

    schedule = replace(
        contract(),
        bonuses=(
            BonusRule("preview", NOW - timedelta(days=1), Formula("0.03"), 7500, window="daylight"),
        ),
    )
    timeline = combine((price_series((0.1,)),), NOW, market_area="NL", hours=0.25)
    preview = BonusCompiler().preview(schedule, TariffCalculator().calculate(timeline, schedule))
    assert len(preview) == 1
    assert preview[0].tariff.sell_price == pytest.approx(0.08)
    assert preview[0].bonus_rate is None
    assert preview[0].issue == "bonus_window_unavailable"


def test_unknown_future_bonus_window_does_not_hide_known_current_bonus():
    """The first quarter pays a known .03. A later daylight rule without location is unknown only after its own effective boundary."""
    from open_energy_planner.contracts.bonus import BonusRule
    from open_energy_planner.contracts.compilation import BonusCompiler

    schedule = replace(
        contract(),
        bonuses=(
            BonusRule("old", NOW - timedelta(days=1), Formula("0.03"), 7500),
            BonusRule("new", NOW + timedelta(minutes=15), Formula("0.04"), 7500, window="daylight"),
        ),
    )
    timeline = combine((price_series((0.1, 0.1)),), NOW, market_area="NL", hours=0.5)
    preview = BonusCompiler().preview(schedule, TariffCalculator().calculate(timeline, schedule))
    assert [row.bonus_rate for row in preview] == [0.03, None]
    assert preview[0].issue is None
    assert preview[1].issue == "bonus_window_unavailable"


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    ("prices", "remaining_kwh", "expected_cost"),
    [
        pytest.param((0.3,), (0.2,), 0.06, id="partial-only"),
        pytest.param((0.3, 0.5), (0.2, 0.4), 0.26, id="one-extra-quarter"),
    ],
)
def test_truncated_tariffs_limit_real_worker_coverage_and_command_expiry(
    tmp_path, prices, remaining_kwh, expected_cost
):
    """Retain the covered fraction of demand and never execute past the forecast's expiry.

    Use the partial-quarter costs in design/PLANNER-SCENARIOS.md X13.
    """
    import asyncio

    from custom_components.open_energy_planner.protocol import Plan
    from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
    from open_energy_planner.planning import PlanningService

    now = NOW + timedelta(minutes=7, seconds=30)
    expiry = NOW + timedelta(minutes=12)
    full_forecast = Future(
        tuple(
            Interval(NOW + timedelta(minutes=15 * interval_index), 0.25, 999, 999, load_kwh=0.4)
            for interval_index in range(192)
        )
    )
    tariffs = replace(price_series(prices, kind=PriceKind.FORECAST), expires_at=expiry)
    config = configuration(battery=False)
    report = parse_report(report_body(config, now=now), config, now)
    source = input_source(
        tmp_path, rules=contract(buy="market"), series=tariffs, future=full_forecast
    )
    basis = source.current(config, now, report=report)
    snapshot = SnapshotAssembler().build(config, report, basis, now)
    outcome = asyncio.run(PlanningService(ProcessSolver(), clock=lambda: now).calculate(snapshot))

    assert outcome.reason == "validated"
    document = outcome.document
    assert [row["grid_import"] for row in document["expected_flows"]] == pytest.approx(
        remaining_kwh
    )
    assert document["independent_costs"]["cash_cost"] == pytest.approx(expected_cost, abs=1e-6)
    plan = Plan.parse(execution_document(document), config.revision)
    assert plan.steps[0].start == now
    assert len(plan.steps) == len(prices)
    assert plan.steps[-1].end == NOW + timedelta(minutes=15 * len(prices))
    assert plan.valid_until == expiry
