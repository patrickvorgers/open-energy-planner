"""Check effective script prices at the peer and planning boundaries."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web

from open_energy_planner.contracts.model import TariffCalculator
from open_energy_planner.contracts.planning_basis import ContractBasisSource
from open_energy_planner.contracts.wire import contract_document, parse_contract
from open_energy_planner.home_assistant.observations import InputsUnavailable
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval
from open_energy_planner.prices.adapters.home_assistant_tariffs import (
    REQUEST_TIMEOUT,
    TariffScripts,
    requested_slots,
    script_rates,
)
from open_energy_planner.prices.api import CURRENT_PRICE_INPUTS, EFFECTIVE_PRICE_INPUTS, register
from open_energy_planner.prices.model import PriceBasis, PriceKind, PricePoint, PriceSeries, combine
from tests.app.contract.support.http import running
from tests.app.contract.support.pricing import NOW, Future, contract
from tests.app.contract.support.settings import settings
from tests.ha_contract.support.observations import configuration


def wire_slots(job):
    """Expand the public period into fixture rows at 15-minute steps."""
    start, end = (datetime.fromisoformat(job[key]) for key in ("start", "end"))
    quarter = timedelta(minutes=15)
    return [
        {
            "start": (start + index * quarter).isoformat(),
            "end": (start + (index + 1) * quarter).isoformat(),
        }
        for index in range((end - start) // quarter)
    ]


def reply(slots, values=None):
    """Build a Home Assistant response with explicit boundaries and known signed rates."""
    return {
        "currency": "EUR",
        "prices": [
            {
                **slot,
                "import": values[index] if values else -0.02,
                "export": -0.08,
            }
            for index, slot in enumerate(slots)
        ],
    }


@pytest.mark.parametrize(
    ("start", "local_hours"),
    [
        (datetime(2027, 3, 28, 0, 45, tzinfo=UTC), (1, 3, 3, 3, 3, 4)),
        (datetime(2027, 10, 31, 0, 45, tzinfo=UTC), (2, 2, 2, 2, 2, 3)),
    ],
)
def test_requested_quarters_keep_elapsed_coverage_across_dst(start, local_hours):
    """Do not generate missing spring periods or collapse repeated autumn clock times."""
    slots = requested_slots(start, start + timedelta(minutes=90))
    assert (
        tuple(left.astimezone(ZoneInfo("Europe/Amsterdam")).hour for left, _ in slots)
        == local_hours
    )
    assert len({left for left, _ in slots}) == 6


def test_response_rejects_missing_interval_without_filling_it():
    """Name the first missing quarter and accept negative prices in a complete response."""
    slots = requested_slots(NOW, NOW + timedelta(minutes=45))
    documents = [{"start": start.isoformat(), "end": end.isoformat()} for start, end in slots]
    valid = reply(documents)
    assert script_rates(valid, slots, "EUR")[0].export_rate == -0.08
    valid["prices"].pop(1)
    with pytest.raises(
        ValueError, match=f"Missing script prices for {slots[1][0].isoformat()[:16]}"
    ):
        script_rates(valid, slots, "EUR")


@pytest.mark.parametrize("value", [True, "0.12", float("nan"), float("inf"), 1_000_001])
def test_script_price_row_rejects_values_outside_the_numeric_contract(value):
    """Reject invalid monetary values at the paired-response boundary."""
    slots = requested_slots(NOW, NOW + timedelta(minutes=15))
    documents = [{"start": start.isoformat(), "end": end.isoformat()} for start, end in slots]
    response = reply(documents, [value])
    with pytest.raises(ValueError, match="Invalid script price at"):
        script_rates(response, slots, "EUR")


def test_declared_script_coverage_shortens_the_plan_but_rejects_an_internal_gap():
    """Use only the contiguous part explicitly published by the script."""
    rules = replace(contract(), currency="GBP", tariff_script="script.oep_octopus")
    scripts = TariffScripts()
    scripts.currency = "GBP"
    quarter = timedelta(minutes=15)
    future = Future(tuple(Interval(NOW + index * quarter, 0.25, 99, 99) for index in range(4)))
    source = ContractBasisSource(
        future, lambda: None, lambda: rules, effective_prices=scripts.prices
    )
    with pytest.raises(InputsUnavailable, match="home_assistant_tariffs_unavailable"):
        source.current(configuration(), NOW)
    (job,) = scripts.request(NOW, rules.tariff_script)["jobs"]
    published = wire_slots(job)[:2]
    response = {"available_until": published[-1]["end"], "prices": reply(published)["prices"]}
    with pytest.raises(ValueError, match="Missing script prices"):
        script_rates(
            {**response, "prices": response["prices"][1:]},
            requested_slots(NOW, NOW + 4 * quarter),
            "GBP",
        )
    scripts.complete(job["request_id"], response, NOW, rules.tariff_script)
    basis = source.current(configuration(), NOW)
    assert len(basis.problem.intervals) == 2
    assert basis.problem.intervals[-1].start == NOW + quarter
    solved = HighsSolver().solve(basis.problem)
    assert solved.plan is not None
    validate(basis.problem, solved.plan)


def test_script_replaces_wholesale_formulas_and_produces_independent_tariff_evidence():
    """Feed effective rates into the actual planning basis without wholesale prices."""
    rules = replace(contract(), tariff_script="script.oep_night_tariffs")
    scripts = TariffScripts()
    scripts.currency = "EUR"
    future = Future(
        (Interval(NOW, 0.25, 99, 99), Interval(NOW + timedelta(minutes=15), 0.25, 99, 99))
    )
    source = ContractBasisSource(
        future, lambda: None, lambda: rules, effective_prices=scripts.prices
    )
    with pytest.raises(InputsUnavailable, match="home_assistant_tariffs_unavailable"):
        source.current(configuration(), NOW)
    (job,) = scripts.request(NOW, rules.tariff_script)["jobs"]
    scripts.complete(
        job["request_id"], reply(wire_slots(job), [0.18, 0.27, 0.27]), NOW, rules.tariff_script
    )
    basis = source.current(configuration(), NOW)
    assert [step.buy_price for step in basis.problem.intervals] == [0.18, 0.27]
    assert [step.sell_price for step in basis.problem.intervals] == [-0.08, -0.08]
    assert [item.market_price for item in basis.tariff_evidence] == [None, None]
    assert all(item.source_id == "home_assistant_script" for item in basis.tariff_evidence)


def test_failed_refresh_retains_accepted_rates_until_coverage_ends():
    """Refresh short coverage immediately while keeping bounded retries after failure."""
    start = NOW + timedelta(minutes=14)
    end = NOW + timedelta(hours=2)
    rules = replace(contract(), tariff_script="script.oep_rates")
    scripts = TariffScripts()
    scripts.currency = "EUR"
    assert scripts.prices(rules, start, end) is None
    (initial,) = scripts.request(start, rules.tariff_script)["jobs"]
    rows = wire_slots(initial)[:1]
    scripts.complete(
        initial["request_id"],
        {"available_until": rows[-1]["end"], "prices": reply(rows)["prices"]},
        start,
        rules.tariff_script,
    )

    boundary = NOW + timedelta(minutes=15)
    assert scripts.prices(rules, boundary, end) is None
    (refresh,) = scripts.request(boundary, rules.tariff_script)["jobs"]
    scripts.complete(
        refresh["request_id"], reply(wire_slots(refresh)), boundary, rules.tariff_script
    )
    accepted = scripts.accepted_prices(rules, boundary)
    assert accepted is not None

    retry = boundary + timedelta(minutes=5)
    assert scripts.prices(rules, retry, end) == accepted
    (failure,) = scripts.request(retry, rules.tariff_script)["jobs"]
    scripts.complete(failure["request_id"], None, retry, rules.tariff_script)
    assert scripts.prices(rules, retry, end) == accepted
    assert scripts.request(retry, rules.tariff_script)["jobs"] == []
    assert scripts.accepted_prices(rules, boundary + timedelta(minutes=15)) is None


def test_script_contract_preserves_inactive_legacy_formula():
    """Skip formula evaluation for a script while preserving normal market validation."""
    draft = settings()
    formula = "1 / (market - 0.2)"
    draft["periods"][0]["import_formula"] = formula
    parsed = parse_contract({**draft, "tariff_script": "script.oep_rates"}, NOW)
    document = contract_document(parsed)
    assert document["periods"][0]["import_formula"] == formula
    assert document["preview"] == []
    with pytest.raises(ValueError, match="Correct the import formula"):
        parse_contract(draft, NOW)


def test_late_test_response_does_not_authorize_saving():
    """Bind test evidence to the exact script, currency, revision and expiry."""
    scripts = TariffScripts()
    scripts.currency = "EUR"
    scripts.catalogue = {"script.oep_rates": "OEP rates"}
    request_id = scripts.start_test("script.oep_rates", "EUR", NOW, "base")
    (job,) = scripts.request(NOW, None)["jobs"]
    deadline = NOW + REQUEST_TIMEOUT
    scripts.complete(request_id, reply(wire_slots(job)), deadline, None)
    assert not scripts.proved("script.oep_rates", "EUR", "base", deadline)
    renewed = deadline + timedelta(seconds=1)
    request_id = scripts.start_test("script.oep_rates", "EUR", renewed, "base")
    (job,) = scripts.request(renewed, None)["jobs"]
    completion = renewed + timedelta(seconds=54)
    scripts.complete(request_id, reply(wire_slots(job)), completion, None)
    assert scripts.proved("script.oep_rates", "EUR", "base", completion)
    assert not scripts.proved("script.oep_rates", "EUR", "next", renewed)


def test_cached_price_preview_uses_only_effective_script_rates():
    """Expose accepted tariffs independently of market cache, bonuses or a selected plan."""

    async def scenario():
        current = replace(contract(), currency="GBP", tariff_script="script.uk_tariffs")
        scripts = TariffScripts()
        scripts.currency = "GBP"
        now = datetime.now(UTC)
        end = now + timedelta(minutes=15)
        app = web.Application()
        app[EFFECTIVE_PRICE_INPUTS] = scripts.accepted_prices
        register(
            app,
            lambda: None,
            SimpleNamespace(current=current, issue=None),
            None,
            asyncio.Lock(),
            None,
            lambda: None,
        )
        reader = app[CURRENT_PRICE_INPUTS]
        assert await reader() == {"issue": "home_assistant_tariffs_unavailable", "intervals": []}
        assert scripts.runtime is None
        scripts.prices(current, now, end)
        job = scripts.request(now, current.tariff_script)["jobs"][0]
        scripts.complete(
            job["request_id"],
            {"prices": reply(wire_slots(job))["prices"]},
            now,
            current.tariff_script,
        )
        result = await reader()
        assert result["currency"] == "GBP"
        assert not result["has_bonus"]
        assert result["intervals"][0]["market_price"] is None
        assert result["intervals"][0]["buy_price"] == -0.02
        assert result["intervals"][0]["sell_price"] == -0.08

    asyncio.run(scenario())


def test_script_failure_uses_owned_guidance_and_names_the_source():
    """Reject malformed timestamps without reflecting their text into a notice."""
    current = replace(contract(), tariff_script="script.test_rates")
    scripts = TariffScripts()
    scripts.currency = "EUR"
    scripts.prices(current, NOW, NOW + timedelta(minutes=15))
    job = scripts.request(NOW, current.tariff_script)["jobs"][0]
    rows = reply(wire_slots(job))
    rows["prices"][0]["start"] = "untrusted source text"
    scripts.complete(job["request_id"], rows, NOW, current.tariff_script)
    assert scripts.accepted is None
    status = scripts.problem(current)
    assert "script.test_rates" in status.message
    assert "invalid timestamp" in status.message
    assert "untrusted source text" not in scripts.runtime.error
    assert "untrusted source text" not in status.message


def test_optional_source_round_trips_without_changing_normal_contract_schema():
    """Keep the saved market document stable and preserve the selected script."""
    original = contract()
    assert "tariff_script" not in contract_document(original)
    expected = replace(original, tariff_script="script.oep_rates")
    document = contract_document(expected)
    archive = {
        key: value
        for key, value in document.items()
        if key
        not in {
            "status",
            "version",
            "preview",
            "recorded_at",
        }
    }
    assert parse_contract(archive, expected.recorded_at).version == expected.version


@pytest.mark.planner_scenario
@pytest.mark.parametrize(("rates", "charges_early"), [((0.18, 0.27), True), ((0.27, 0.18), False)])
def test_effective_script_rates_change_the_battery_plan(rates, charges_early):
    """Use identical forecasts to show that only the effective rates move charging."""
    rules = replace(contract(), tariff_script="script.oep_night_tariffs")
    scripts = TariffScripts()
    scripts.currency = "EUR"
    future = Future(
        (
            Interval(NOW, 0.25, 99, 99),
            Interval(NOW + timedelta(minutes=15), 0.25, 99, 99, load_kwh=1),
        ),
        battery=Battery(1, 0, charge_limit_w=4000, discharge_limit_w=4000),
    )
    source = ContractBasisSource(
        future, lambda: None, lambda: rules, effective_prices=scripts.prices
    )
    with pytest.raises(InputsUnavailable):
        source.current(configuration(), NOW)
    (job,) = scripts.request(NOW, rules.tariff_script)["jobs"]
    scripts.complete(
        job["request_id"], reply(wire_slots(job), [*rates, rates[-1]]), NOW, rules.tariff_script
    )
    problem = source.current(configuration(), NOW).problem
    result = HighsSolver().solve(problem)
    assert result.plan is not None
    validate(problem, result.plan)
    assert (result.plan.flows[0].batteries[0].charge_kwh > 0.5) is charges_early


def test_generic_price_series_distinguishes_market_from_effective_prices():
    """Use a non-HA synthetic provider to exercise the shared timeline and contract calculator."""
    wholesale = PricePoint(NOW, NOW + timedelta(minutes=15), 0.1, PriceKind.PUBLISHED, 15)
    market = PriceSeries("wholesale_fixture", "NL", "EUR", NOW, NOW, None, (wholesale,))
    final_price = replace(wholesale, value=0.18, export_value=-0.08)
    effective = PriceSeries(
        "independent_tariff",
        "NL",
        "EUR",
        NOW,
        NOW,
        None,
        (final_price,),
        basis=PriceBasis.EFFECTIVE,
    )
    rules = contract(buy="market + 0.10", sell="market - 0.02")
    (wholesale_rate,) = TariffCalculator().calculate(
        market.timeline(NOW, market_area="NL", currency="EUR", hours=0.25), rules
    )
    (final_rate,) = TariffCalculator().calculate(
        effective.timeline(NOW, market_area="NL", currency="EUR", hours=0.25), rules
    )
    assert (wholesale_rate.buy_price, wholesale_rate.sell_price) == (0.20, 0.08)
    assert (final_rate.buy_price, final_rate.sell_price) == (0.18, -0.08)
    assert final_rate.market_price is None
    with pytest.raises(ValueError, match="cannot be mixed"):
        combine((market, effective), NOW, market_area="NL", hours=0.25)


@pytest.mark.parametrize(
    ("currency", "market_area"), [("EUR", "NL"), ("DKK", "DK1"), ("GBP", "GB")]
)
def test_http_script_source_requires_a_current_paired_preview(
    tmp_path, monkeypatch, currency, market_area
):
    """Admit only the paired reply after matching a test to an unsaved script choice."""
    from open_energy_planner import app as app_module

    def paired(request):
        """Represent a confirmed test peer separately from ordinary browser authentication."""
        return request.headers.get("X-Test-Peer") == "paired"

    monkeypatch.setattr(app_module, "_authorized_recorder_peer", paired)

    async def scenario():
        """Use real request routing and contract persistence with a synthetic peer response."""
        async with running(tmp_path) as (session, url):
            peer = {"X-Test-Peer": "paired"}
            async with session.get(url + "/v1/contracts") as response:
                current = await response.json()
            entity = "script.night_tariff"
            draft = {
                **settings(),
                "contract_id": current["contract_id"],
                "expected_version": current["version"],
                "tariff_script": entity,
                "currency": currency,
                "market_area": market_area,
            }
            async with session.put(url + "/v1/contracts", json=draft) as response:
                assert response.status == 400
            catalogue = {
                "scripts": [{"entity_id": entity, "name": "Night tariff"}],
                "currency": currency,
            }
            async with session.post(url + "/v1/ha/tariff-scripts", json=catalogue) as response:
                assert response.status == 403
            async with session.post(
                url + "/v1/ha/tariff-scripts", json=catalogue, headers=peer
            ) as response:
                assert response.status == 200
            for invalid_entity in ([], {}):
                async with session.post(
                    url + "/v1/contracts/script-test",
                    json={
                        "entity_id": invalid_entity,
                        "currency": currency,
                        "expected_version": current["version"],
                    },
                ) as response:
                    assert response.status == 400
            async with session.post(
                url + "/v1/contracts/script-test",
                json={
                    "entity_id": entity,
                    "currency": currency,
                    "expected_version": current["version"],
                },
            ) as response:
                assert response.status == 200, await response.text()
                test_id = (await response.json())["request_id"]
            async with session.get(url + "/v1/ha/requests") as response:
                assert (await response.json())["tariff_script_request"] is None
            async with session.get(url + "/v1/ha/requests", headers=peer) as response:
                (job,) = (await response.json())["tariff_script_request"]["jobs"]
                assert job["request_id"] == test_id
                assert set(job) == {"request_id", "entity_id", "currency", "start", "end"}
            async with session.post(
                url + "/v1/ha/tariff-scripts",
                headers=peer,
                json={
                    "request_id": test_id,
                    "response": {"prices": reply(wire_slots(job))["prices"]},
                },
            ) as response:
                assert response.status == 200
            async with session.get(url + "/v1/contracts/script-test/" + test_id) as response:
                assert (await response.json())["prices"][0]["import"] == -0.02
            async with session.put(url + "/v1/contracts", json=draft) as response:
                assert response.status == 200, await response.text()
                saved = await response.json()
                assert saved["tariff_script"] == entity
                assert saved["currency"] == saved["home_assistant_currency"] == currency
                assert saved["market_currency"] == "EUR"

    asyncio.run(scenario())


def test_tariff_watch_rechecks_peer_after_wait(tmp_path, monkeypatch):
    """A peer that loses authorization while waiting cannot receive script work."""
    from open_energy_planner import app as app_module
    from open_energy_planner.home_assistant.plan_status_watch import PlanStatusWatch

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        authorized = True

        async def hold(_watch, _cursor):
            entered.set()
            await release.wait()
            return "a" * 32

        monkeypatch.setattr(PlanStatusWatch, "wait", hold)
        monkeypatch.setattr(app_module, "_authorized_recorder_peer", lambda _request: authorized)
        async with running(tmp_path) as (session, url):
            pending = asyncio.create_task(session.get(url + "/v1/ha/tariff-scripts/test/watch"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                authorized = False
            finally:
                release.set()
            async with await pending as response:
                assert response.status == 403

    asyncio.run(scenario())
