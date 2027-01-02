"""Authenticated contract, bonus-counter and annual history HTTP boundaries."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from re import fullmatch

from aiohttp import web

from open_energy_planner.contracts.bonus import CounterBook
from open_energy_planner.contracts.bonus_statistics import (
    MAX_STATISTICS_REPORT_BYTES,
    derive_statistics,
    invalidate_statistics,
    parse_statistics,
)
from open_energy_planner.contracts.compilation import BonusCompiler
from open_energy_planner.contracts.export_meter import export_reading, export_sources
from open_energy_planner.contracts.model import PRICE_RULE_NAME_ERROR
from open_energy_planner.contracts.notifications import (
    contract_notifications,
    explain_contract_problem,
    negative_export_notifications,
)
from open_energy_planner.contracts.wire import (
    ContractFieldError,
    bonus_document,
    contract_document,
    counter_document,
    parse_contract,
    parse_counters,
)
from open_energy_planner.home_assistant.catalogue import COUNTRY_MARKET_AREA_OPTIONS
from open_energy_planner.home_assistant.plan_status_watch import PlanStatusWatch
from open_energy_planner.home_assistant.routes import (
    TARIFF_SCRIPTS_PATH,
    TARIFF_TEST_WATCH_PATH,
    authorized_recorder_peer,
)
from open_energy_planner.notifications.api import NOTIFICATIONS
from open_energy_planner.prices.adapters.home_assistant_tariffs import catalogue_document
from open_energy_planner.runtime.diagnostics.logging import request_error_message

SAVED_CONTRACT = web.AppKey("saved_contract", Callable)

MAX_HISTORY_DIAGNOSTIC_CHARACTERS = 256
_LOGGER = logging.getLogger(__name__)


def _contract_validation_error(error):
    """Return only owned input guidance and keep unexpected failures private."""
    safe_messages = (
        PRICE_RULE_NAME_ERROR,
        "The contract start cannot be later than its price rule",
        "Contract period must be positive",
        "Price rules require increasing unique starts and continuous coverage",
        "The last price rule must remain active until replaced",
        "Bonus rules require unique effective dates. Only one rule can be active",
        "Bonus versions must retain a unique date and the same counter period",
    )
    if type(error) is ContractFieldError:
        safe_messages = (*safe_messages, error.public_message)
    return web.HTTPBadRequest(
        text=request_error_message(
            error,
            logger=_LOGGER,
            operation="Contract validation",
            safe_messages=safe_messages,
            fallback="Contract settings could not be validated. Check the rules and try again.",
        )
    )


def _unconfirmed_statistics(seed):
    """Return the usable fixed statistics reference only while its opening is missing."""
    basis = seed.statistics if seed else None
    if basis and basis.prefix_kwh is None and not basis.issue:
        return basis
    return None


def _budget_period(contract, rule, now):
    """Retain the original family boundary and distinguish the two kinds of future rule."""
    if rule.contract_start is not None and now < rule.contract_start:
        return rule.contract_start, "bonus_contract_not_started"
    policy = BonusCompiler().families(contract)[rule.rule_id][0]
    if now < policy.effective_from:
        return policy.effective_from, "bonus_not_started"
    return policy.period_start(now), None


def _budget_seed(book, rule_id, period_start):
    """Find the opening saved for exactly this rule family and reset instant."""
    if book is None:
        return None
    return next(
        (
            seed
            for seed in book.seeds
            if (seed.rule_id, seed.period_start) == (rule_id, period_start)
        ),
        None,
    )


def _add_saved_budget_opening(row, seed):
    """Retain the original opening basis even when current meter evidence is unavailable."""
    row["opening"] = {
        "used_kwh": seed.used_kwh,
        "measured_at": seed.observed_at.isoformat(),
        "meter_kwh": seed.meter_kwh,
        "source": "unknown",
    }
    basis = seed.statistics
    if not basis:
        return
    row["statistics"] = basis.document()
    row["opening"].update(
        used_kwh=basis.prefix_kwh,
        measured_at=basis.reference_at.isoformat(),
        meter_kwh=sum(item.reference_sum for item in basis.series),
        history_digest=basis.history_digest,
        source="manual_confirmation" if basis.confirmed_at else "home_assistant_history",
    )


def _budget_live_sources(api):
    """Require the current configured export sources before reading measured usage."""
    if api.contracts.issue or api.bonus_counters.issue:
        raise ValueError("bonus_configuration_or_evidence_unavailable")
    live = api.live
    if live is None or live.configuration is None:
        raise ValueError("bonus_configuration_or_evidence_unavailable")
    return live


def _effective_price_fields(period):
    """Expose the exact scheduled formula and effective limits."""
    if period is None:
        return None
    return {
        "effective_from": period.effective_from.isoformat(),
        "effective_until": period.effective_until.isoformat() if period.effective_until else None,
        "import_formula": period.import_formula.text,
        "export_formula": period.export_formula.text,
    }


def _negative_recorder_meters(seeds, evidence):
    """Select the original Recorder members below their fixed active references."""
    active_periods = {(item.rule_id, item.period_start) for item in evidence}
    names = {
        meter.statistic_id
        for seed in seeds
        if (seed.rule_id, seed.period_start) in active_periods and seed.statistics
        for meter in seed.statistics.series
        if meter.latest_sum < meter.reference_sum
    }
    return tuple(sorted(names))


def _confirmation_seed(book, rule_id, period_start):
    """Match the current saved book to the exact opening shown in the budget row."""
    if book is None:
        return None
    return next(
        (
            seed
            for seed in book.seeds
            if seed.rule_id == rule_id and seed.period_start.isoformat() == period_start
        ),
        None,
    )


def _price_period_at(contract, instant):
    """Select exactly the half-open saved supplier period containing this UTC instant."""
    return next(
        (
            version
            for version in contract.periods
            if version.effective_from <= instant
            and (version.effective_until is None or instant < version.effective_until)
        ),
        None,
    )


def _effective_bonus_version(versions, now):
    """Show the current revision, or the earliest scheduled revision for a future supplier."""
    return next((rule for rule in reversed(versions) if rule.effective_from <= now), versions[0])


async def _bonus_confirmation_body(request):
    """Decode the single optimistic statistics-confirmation wire contract."""
    try:
        body = await request.json()
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="Invalid bonus confirmation") from None
    if not isinstance(body, dict) or set(body) != {
        "rule_id",
        "used_kwh",
        "contract_version",
        "reference_version",
        "config_revision",
    }:
        raise web.HTTPBadRequest(text="Invalid bonus confirmation")
    return body


async def _history_report_body(request):
    """Use the statistics-only request bound and reject any non-object body."""
    try:
        body = await request.clone(client_max_size=MAX_STATISTICS_REPORT_BYTES).json()
        if not isinstance(body, dict):
            raise TypeError("Invalid history report")
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="Invalid history report") from None
    return body


def _unavailable_history_report(body):
    """Distinguish a known transport outcome from actual submitted Recorder rows."""
    return set(body) == {"request_version", "error"} and body["error"] in (
        "recorder_unavailable",
        "history_unavailable",
        "history_missing",
        "unsupported_statistics",
    )


class ContractAPI:
    """Own contract editing, explicit bonus seeds and bounded statistics requests under the shared app lock."""

    def __init__(
        self,
        app,
        contracts,
        bonus_counters,
        bonus_history,
        bonus_preview,
        live,
        setup_catalogue,
        prices,
        lock,
        persist_then_install,
        snapshot,
        pending_contract_id,
        *,
        planning_status,
        tariff_scripts=None,
        can_manage_tariff_script=lambda _request: False,
    ):
        """Borrow the app-owned stores and lifecycle callbacks while retaining request-local bonus history faults."""
        self.contracts = contracts
        self.bonus_counters = bonus_counters
        self.bonus_history = bonus_history
        self.bonus_preview = bonus_preview
        self.live = live
        self.setup_catalogue = setup_catalogue
        self.prices = prices
        self.lock = lock
        self.persist_then_install = persist_then_install
        self.snapshot = snapshot
        self.pending_contract_id = pending_contract_id
        self.planning_status = planning_status
        self.tariff_scripts = tariff_scripts
        self.tariff_test_watch = PlanStatusWatch()
        self.can_manage_tariff_script = can_manage_tariff_script
        self.history_issue = None
        self.history_diagnostic = None
        app[NOTIFICATIONS].register("contract-statistics", self.current_statistics_notifications)
        app[NOTIFICATIONS].register(
            "contracts", self.current_notifications, explain=explain_contract_problem
        )
        app[SAVED_CONTRACT] = self.read_saved_contract
        app.router.add_get("/v1/contracts", self.contract_settings)
        app.router.add_post("/v1/contracts/preview", self.preview_contract)
        app.router.add_post("/v1/contracts/script-test", self.start_script_test)
        app.router.add_get("/v1/contracts/script-test/{request_id}", self.read_script_test)
        app.router.add_post(TARIFF_SCRIPTS_PATH, self.receive_tariff_scripts)
        app.router.add_get(TARIFF_TEST_WATCH_PATH, self.watch_script_test)
        app.on_shutdown.append(self.tariff_test_watch.shutdown)
        app.router.add_put("/v1/contracts", self.configure_contract)
        app.router.add_get("/v1/bonus-counters", self.counter_settings)
        app.router.add_put("/v1/bonus-counters", self.configure_counters)
        app.router.add_get("/v1/contracts/budgets", self.bonus_budgets)
        app.router.add_post("/v1/contracts/budgets", self.confirm_bonus_budget)
        app.router.add_post("/v1/history", self.receive_history)

    @property
    def external_tariff_script(self):
        """Return the sole saved script allowed to supply operational tariffs."""
        contract = self.contracts.current
        return contract.tariff_script if contract else None

    def tariff_script_request(self, now):
        """Return test or current-script work for the authenticated HA peer."""
        if self.tariff_scripts is None:
            return None
        return self.tariff_scripts.request(now, self.external_tariff_script)

    async def start_script_test(self, request):
        """Queue a bounded test only from the administrator's contract editor."""
        if self.tariff_scripts is None or not self.can_manage_tariff_script(request):
            raise web.HTTPForbidden(text="Home Assistant script tests require an administrator")
        try:
            request_id = self._queue_script_test(await request.json())
        except (ValueError, KeyError) as error:
            raise web.HTTPBadRequest(
                text=request_error_message(
                    error,
                    logger=_LOGGER,
                    operation="Tariff script test",
                    safe_messages=(
                        "Invalid script test request",
                        "Use the currency received from Home Assistant",
                        "Contract changed. Reload before testing",
                        "The selected script is unavailable in Home Assistant",
                        "A script test is already running",
                    ),
                    fallback="The Home Assistant script test could not be started.",
                )
            ) from None
        self.tariff_test_watch.publish((request_id,))
        return web.json_response({"request_id": request_id})

    async def watch_script_test(self, request):
        """Offer queued manual script work only to the paired Home Assistant peer."""
        if self.tariff_scripts is None or not authorized_recorder_peer(request):
            raise web.HTTPForbidden()
        response = await self.tariff_test_watch.response(request, fields=self._script_test_work)
        if not authorized_recorder_peer(request):
            raise web.HTTPForbidden()
        return response

    def _script_test_work(self):
        """Expose only the still-pending explicit test after each wake."""
        job = self.tariff_scripts.test
        return {"jobs": [job.document()] if job and job.pending(datetime.now(UTC)) else []}

    def _queue_script_test(self, body):
        """Bind the test to the saved revision and current Home Assistant currency."""
        if not isinstance(body, dict) or set(body) != {"entity_id", "currency", "expected_version"}:
            raise ValueError("Invalid script test request")
        currency = self.tariff_scripts.currency
        if currency is None or body["currency"] != currency:
            raise ValueError("Use the currency received from Home Assistant")
        current = self.contracts.current
        version = current.version if current else None
        if body["expected_version"] != version:
            raise ValueError("Contract changed. Reload before testing")
        return self.tariff_scripts.start_test(
            body["entity_id"], currency, datetime.now(UTC), version
        )

    async def read_script_test(self, request):
        """Read only the correlated, validated preview; discard late peer replies."""
        if self.tariff_scripts is None or not self.can_manage_tariff_script(request):
            raise web.HTTPForbidden()
        job = self.tariff_scripts.test
        if not job or request.match_info["request_id"] != job.request_id:
            raise web.HTTPNotFound()
        return web.json_response(job.test_document(datetime.now(UTC)))

    async def receive_tariff_scripts(self, request):
        """Admit catalogue or rates from the paired integration, never a browser request."""
        if self.tariff_scripts is None or not authorized_recorder_peer(request):
            raise web.HTTPForbidden()
        try:
            body = await request.json()
            now = datetime.now(UTC)
            if set(body) == {"scripts", "currency"}:
                self._accept_script_catalogue(body["scripts"], body["currency"], now)
            elif set(body) == {"request_id", "response"}:
                previous = self.tariff_scripts.accepted
                self.tariff_scripts.complete(
                    body["request_id"], body["response"], now, self.external_tariff_script
                )
                if self.tariff_scripts.accepted is not previous and self.live:
                    self.live.replan_requested = True
            else:
                raise ValueError("Invalid script response envelope")
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(text="Invalid Home Assistant tariff script response") from None
        return web.json_response({"accepted": True})

    def _accept_script_catalogue(self, rows, currency, now):
        """Validate all peer metadata before replacing the current catalogue."""
        if not isinstance(currency, str) or not fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("Invalid Home Assistant currency")
        scripts = catalogue_document(rows)
        self.tariff_scripts.currency = currency
        self.tariff_scripts.catalogue = scripts
        self.tariff_scripts.catalogue_at = now

    def current_notifications(self):
        """Read contract-owned explanations from accepted state without refreshing or persisting inputs."""
        return contract_notifications(
            self.planning_status(),
            self.history_issue,
            export_meters=tuple(spec.entity_id for spec in export_sources(self.live.configuration))
            if self.live and self.live.configuration
            else (),
        )

    def current_statistics_notifications(self):
        """Read accepted statistics evidence independently of coordinator readiness or failure."""
        meters = self.negative_export_meters(datetime.now(UTC))
        return None if meters is None else negative_export_notifications(meters)

    def negative_export_meters(self, now):
        """Report active-rule meters below their references, retaining unknown evidence as unavailable."""
        if self.contracts.issue or self.bonus_counters.issue:
            return None
        contract = self.contracts.current
        active_bonus = contract.bonus_at(now) if contract else None
        if active_bonus is None:
            return ()
        book = self.bonus_counters.current
        configuration = getattr(self.live, "configuration", None)
        if not book or not configuration:
            return None
        try:
            evidence = BonusCompiler().current_evidence(
                contract, now, book, configuration, identities={active_bonus.rule_id}
            )
        except ValueError:
            # A separate blocker cannot confirm recovery of this statistics advisory.
            return None
        return _negative_recorder_meters(book.seeds, evidence)

    async def read_saved_contract(self, at):
        """Read the effective contract and measured bonus budget without requesting history."""
        async with self.lock:
            if self.contracts.issue:
                return {"status": "configuration_unavailable"}
            contract = self.contracts.current
            if contract is None:
                return {"status": "not_configured"}
            return self._saved_contract_view(contract, at, datetime.now(UTC))

    def _saved_contract_view(self, contract, instant, now):
        """Keep queried tariff and current measured budget as independent projections."""
        period = _price_period_at(contract, instant)
        bonus = contract.bonus_at(instant)
        active = contract.bonus_at(now)
        budget = (
            self.bonus_budget_row(contract, active, self.bonus_counters.current, now)
            if active is not None
            else None
        )
        return {
            "status": "configured" if period is not None else "outside_contract_period",
            "version": contract.version,
            "currency": contract.currency,
            "market_area": contract.market_area,
            "price_rule": _effective_price_fields(period),
            "bonus_rule": bonus_document(bonus) if bonus is not None else None,
            "current_bonus_budget": budget,
        }

    async def contract_settings(self, _request):
        """Read current app-owned rules and cache diagnostics without changing any history."""
        async with self.lock:
            return web.json_response(
                {
                    **contract_document(self.contracts.current),
                    "contract_id": self.contracts.current.contract_id
                    if self.contracts.current
                    else self.pending_contract_id,
                    "issue": self.contracts.issue,
                    **(
                        {
                            "home_assistant_currency": self.tariff_scripts.currency,
                            "market_currency": self.market_currency(),
                            "tariff_scripts": [
                                {"entity_id": entity_id, "name": name}
                                for entity_id, name in sorted(
                                    (self.tariff_scripts.catalogue or {}).items(),
                                    key=lambda item: (item[1].casefold(), item[0]),
                                )
                            ],
                        }
                        if self.tariff_scripts is not None
                        else {}
                    ),
                }
            )

    async def preview_contract(self, request):
        """Validate rates and preview current export budgets without publishing rules.

        The latest valid draft may request HA history through a bounded temporary
        cache. Only saved rules and confirmed counters can affect planning.
        """
        try:
            body = await request.json()
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise _contract_validation_error(error) from None
        async with self.lock:
            try:
                candidate = await asyncio.to_thread(
                    parse_contract,
                    body,
                    datetime.now(UTC),
                    installation_timezone=(self.setup_catalogue.value or {}).get("timezone"),
                )
            except (ValueError, TypeError, KeyError, OverflowError) as error:
                raise _contract_validation_error(error) from None
            self.validate_contract_identity(candidate)
            now = datetime.now(UTC)
            self.bonus_preview.update(candidate, now)
            result = await asyncio.to_thread(contract_document, candidate)
            result["bonus_budget_preview"] = [
                self.bonus_budget_row(
                    candidate,
                    rule,
                    self.bonus_preview.baselines(self.bonus_counters.current, now),
                    now,
                )
                for rule in candidate.bonuses
            ]
            if self.bonus_preview.issue:
                for row in result["bonus_budget_preview"]:
                    if row["issue"]:
                        row["issue"] = self.bonus_preview.issue
            result["bonus_history_pending"] = self.preview_history_request(now) is not None
        return web.json_response(result)

    def market_currency(self):
        """Use the Home Assistant preference only if the built-in source supports it."""
        prices = self.prices()
        preferred = self.tariff_scripts.currency if self.tariff_scripts else None
        if prices and preferred and prices.supports_identity(prices.market_area, preferred):
            return preferred
        return "EUR"

    def validate_contract_identity(self, candidate):
        """Reject a contract outside the configured normalized market identity before preview or persistence."""
        country = (self.setup_catalogue.value or {}).get("country")
        options = COUNTRY_MARKET_AREA_OPTIONS.get(country)
        if candidate.tariff_script:
            self._validate_script_identity(candidate, country, options)
            return
        if country and candidate.market_area not in (options or ()):
            raise web.HTTPBadRequest(
                text="Choose a market area belonging to the Home Assistant country"
            )
        if self.prices() is not None and not self.prices().supports_identity(
            candidate.market_area, candidate.currency
        ):
            raise web.HTTPBadRequest(
                text="Contract does not match the active market-price area/currency"
            )

    def _validate_script_identity(self, candidate, country, options):
        """Allow local scripts where there is no corresponding market-price feed."""
        if self.tariff_scripts is None or candidate.currency != self.tariff_scripts.currency:
            raise web.HTTPBadRequest(text="Use the currency received from Home Assistant")
        if country and candidate.market_area not in (country, *(options or ())):
            raise web.HTTPBadRequest(
                text="The script contract must match the Home Assistant country"
            )

    async def configure_contract(self, request):
        """Persist a validated rule revision before using it for new planning. Preserve original plans."""
        try:
            body = await request.json()
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise _contract_validation_error(error) from None
        async with self.lock:
            try:
                candidate = await asyncio.to_thread(
                    parse_contract,
                    body,
                    datetime.now(UTC),
                    installation_timezone=(self.setup_catalogue.value or {}).get("timezone"),
                )
            except (ValueError, TypeError, KeyError, OverflowError) as error:
                raise _contract_validation_error(error) from None
            self.validate_contract_identity(candidate)
            if self.contracts.issue:
                raise web.HTTPConflict(text="Recover stored contract evidence before saving")
            current_version = self.contracts.current.version if self.contracts.current else None
            if body.get("expected_version") != current_version:
                raise web.HTTPConflict(text="Contract changed. Reload before saving")
            self._validate_script_change(request, candidate, current_version)
            await self.persist_then_install(self.contracts.save, candidate)
        return await self.contract_settings(request)

    def _validate_script_change(self, request, candidate, current_version):
        """Require one current administrator test when choosing a script or changing its currency."""
        current = self.contracts.current
        changed_script = candidate.tariff_script != self.external_tariff_script
        changed_currency = current and candidate.currency != current.currency
        if not changed_script and not (candidate.tariff_script and changed_currency):
            return
        if not self.can_manage_tariff_script(request):
            raise web.HTTPForbidden(text="Changing the tariff script requires an administrator")
        if candidate.tariff_script and not self.tariff_scripts.proved(
            candidate.tariff_script, candidate.currency, current_version, datetime.now(UTC)
        ):
            raise web.HTTPBadRequest(text="Test the selected Home Assistant script before saving")

    async def counter_settings(self, _request):
        """Read confirmed bonus-counter baselines independently from proposed plan volumes."""
        async with self.lock:
            return web.json_response(
                {
                    **counter_document(self.bonus_counters.current),
                    "issue": self.bonus_counters.issue,
                }
            )

    async def configure_counters(self, request):
        """Commit an explicit confirmed seed revision. Replanning never writes this actual state."""
        try:
            body = await request.json()
            seeds = body.get("seeds") if isinstance(body, dict) else None
            if isinstance(seeds, list) and any(
                isinstance(seed, dict) and "statistics" in seed for seed in seeds
            ):
                raise ValueError("Statistics references require Home Assistant history")
            candidate = parse_counters(body, datetime.now(UTC))
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid confirmed bonus counter baseline") from None
        async with self.lock:
            current_version = (
                self.bonus_counters.current.version if self.bonus_counters.current else None
            )
            if body.get("expected_version") != current_version:
                raise web.HTTPConflict(text="Bonus counter changed. Reload before saving")
            await self.persist_then_install(self.bonus_counters.save, candidate)
        return await self.counter_settings(request)

    def bonus_budget_row(self, contract, rule, book, now):
        """Read one rule's current reset period from every required export meter. Missing evidence stays unknown."""
        row = {
            "rule_id": rule.rule_id,
            "effective_from": rule.effective_from.isoformat(),
            "period_start": None,
            "cap_kwh": rule.cap_kwh,
            "measured_at": None,
            "opening": None,
            "export_since_opening_kwh": None,
        }
        try:
            period_start, issue = _budget_period(contract, rule, now)
            row["period_start"] = period_start.isoformat()
            if issue:
                raise ValueError(issue)
            seed = _budget_seed(book, rule.rule_id, period_start)
            if seed is not None:
                _add_saved_budget_opening(row, seed)
            live = _budget_live_sources(self)
            evidence = BonusCompiler().current_evidence(
                contract, now, book, live.configuration, identities={rule.rule_id}
            )[0]
            row.update(
                used_kwh=evidence.initial_kwh,
                remaining_kwh=max(0, rule.cap_kwh - evidence.initial_kwh),
                measured_at=evidence.meter_observed_at.isoformat(),
                issue=None,
            )
            row["export_since_opening_kwh"] = evidence.initial_kwh - row["opening"]["used_kwh"]
        except ValueError as error:
            row.update(used_kwh=None, remaining_kwh=None, issue=str(error))
        return row

    async def bonus_budgets(self, _request):
        """Expose saved annual volume and pending history so the editor follows arriving evidence.

        Keep the same continuity checks as draft preview and planning. A known
        history failure requires recovery rather than repeated editor polling.
        """
        async with self.lock:
            now = datetime.now(UTC)
            rows = await self._budget_rows(now)
            try:
                history_pending = (
                    self.history_issue is None and self.saved_history_request(now) is not None
                )
            except ValueError:
                # Invalid annual boundaries are already explained by their budget rows.
                history_pending = False
            return web.json_response(
                {
                    "contract_version": self.contracts.current.version
                    if self.contracts.current
                    else None,
                    "counter_version": self.bonus_counters.current.version
                    if self.bonus_counters.current
                    else None,
                    "budgets": rows,
                    "history_pending": history_pending,
                }
            )

    async def _budget_rows(self, now):
        """Build one row per supplier family under the caller's current budget lock."""
        contract = self.contracts.current
        if not contract:
            return []
        rows = []
        active = contract.bonus_at(now)
        for versions in BonusCompiler().families(contract).values():
            chosen = _effective_bonus_version(versions, now)
            row = self.bonus_budget_row(contract, chosen, self.bonus_counters.current, now)
            row["active"] = active is not None and chosen.rule_id == active.rule_id
            self._add_budget_confirmation(row, chosen)
            self._add_budget_meters(row, now)
            await self._add_budget_opening_evidence(row, chosen)
            rows.append(row)
        return rows

    def _add_budget_confirmation(self, row, chosen):
        """Offer a confirmation only for the current opening with an unresolved prefix."""
        row["confirmation"] = None
        if not row["active"] or row["issue"] != "bonus_statistics_prefix_required":
            return
        if not self.live or not self.live.configuration:
            return
        seed = _confirmation_seed(self.bonus_counters.current, chosen.rule_id, row["period_start"])
        basis = _unconfirmed_statistics(seed)
        if basis is not None:
            row["confirmation"] = {
                "reference_version": basis.reference_version,
                "config_revision": self.live.configuration.revision,
            }

    def _add_budget_meters(self, row, now):
        """Attach current physical export meters when their complete capture is valid."""
        try:
            _reading, components = export_reading(self.live.configuration, self.live.report, now)
            row["meters"] = [
                {
                    "entity_id": item.entity_id,
                    "meter_kwh": item.value,
                    "measured_at": item.observed_at.isoformat(),
                }
                for item in components
            ]
        except (ValueError, AttributeError):
            row["meters"] = []

    async def _add_budget_opening_evidence(self, row, chosen):
        """Read original provenance and expose the exact saved opening meter members."""
        if row["opening"]:
            seed = next(
                seed
                for seed in self.bonus_counters.current.seeds
                if seed.rule_id == chosen.rule_id
                and seed.period_start.isoformat() == row["period_start"]
            )
            origin = await asyncio.to_thread(self.bonus_counters.provenance, seed)
            if origin:
                row["opening"].update(
                    {key: value for key, value in origin.items() if key != "seed"}
                )
            row["opening"]["meters"] = [
                {"entity_id": entity, "meter_kwh": value}
                for entity, value in (seed.component_meters or ((seed.entity_id, seed.meter_kwh),))
            ]

    async def confirm_bonus_budget(self, request):
        """Confirm only the missing prefix bound to an immutable statistics reference."""
        body = await _bonus_confirmation_body(request)
        async with self.lock:
            contract = self.contracts.current
            book = self.bonus_counters.current
            if contract is None or body["contract_version"] != contract.version:
                raise web.HTTPConflict(text="Contract or counters changed. Refresh budgets")
            if (
                self.contracts.issue
                or self.bonus_counters.issue
                or self.live is None
                or self.live.configuration is None
            ):
                raise web.HTTPConflict(
                    text="Recover configuration and measured evidence before confirming"
                )
            now = datetime.now(UTC)
            candidate = self._confirmed_budget(body, contract, book, now)
            await self.persist_then_install(self.bonus_counters.save_statistics, candidate)
        return await self.bonus_budgets(request)

    def _confirmed_budget(self, body, contract, book, now):
        """Bind an opening to its active annual period and current immutable reference."""
        try:
            previous, basis = self._eligible_budget_opening(contract, book, body["rule_id"], now)
            if (
                body["reference_version"] != basis.reference_version
                or body["config_revision"] != self.live.configuration.revision
            ):
                raise web.HTTPConflict(
                    text="Export statistics reference or configuration changed. Refresh budgets"
                )
            confirmed = replace(basis, prefix_kwh=body["used_kwh"], confirmed_at=now)
            seed = replace(previous, used_kwh=confirmed.used(now), statistics=confirmed)
            return CounterBook(
                now,
                tuple(
                    item
                    for item in book.seeds
                    if (item.rule_id, item.period_start) != (seed.rule_id, seed.period_start)
                )
                + (seed,),
            )
        except (ValueError, TypeError, KeyError, StopIteration):
            raise web.HTTPBadRequest(
                text="A valid missing-period volume and fresh export statistics are required"
            ) from None

    def _eligible_budget_opening(self, contract, book, rule_id, now):
        """Require one active prefix that is still eligible for manual confirmation."""
        versions = BonusCompiler().families(contract)[rule_id]
        chosen = _effective_bonus_version(versions, now)
        active = contract.bonus_at(now)
        previous = next(
            item
            for item in (book.seeds if book else ())
            if item.rule_id == chosen.rule_id and item.period_start == versions[0].period_start(now)
        )
        basis = _unconfirmed_statistics(previous)
        if (
            active is None
            or active.rule_id != chosen.rule_id
            or basis is None
            or self.bonus_budget_row(contract, chosen, book, now)["issue"]
            != "bonus_statistics_prefix_required"
        ):
            raise web.HTTPConflict(text="Only an unavailable eligible budget can be confirmed")
        return previous, basis

    def preview_history_request(self, now):
        """Borrow the existing integration history route without persisting or activating draft rules."""
        if self.bonus_counters.issue or self.contracts.issue:
            return None
        return self.bonus_preview.request(
            self.live.configuration if self.live else None, self.bonus_counters.current, now
        )

    def saved_history_request(self, now):
        """Select authoritative saved-rule history independently of any preview with an equal version."""
        if self.bonus_counters.issue:
            return None
        return self.bonus_history.request(
            self.contracts.current,
            self.live.configuration if self.live else None,
            self.bonus_counters.current,
            now,
        )

    def history_request(self, now=None):
        """Prioritize saved-rule evidence. Only then service the latest bounded editor draft."""
        now = now or datetime.now(UTC)
        return self.saved_history_request(now) or self.preview_history_request(now)

    def report_history_issue(self, issue, detail=None):
        """Retain public status and log changed history failures without repeating reports or payloads."""

        diagnostic = (issue, detail)
        if diagnostic != self.history_diagnostic:
            if issue:
                _LOGGER.info(
                    "Export bonus history unavailable: %s%s. %s",
                    issue,
                    f" ({detail})" if detail else "",
                    explain_contract_problem("bonus_counter_baseline_required", issue).message,
                )
            elif self.history_issue:
                _LOGGER.info("Export bonus history is usable again")
            self.history_diagnostic = diagnostic
        self.history_issue = issue

    async def receive_history(self, request):
        """Validate annual history against the exact saved or temporary draft request.

        Saved-rule baselines are persisted. Draft baselines stay in memory and
        cannot activate planning or replace confirmed evidence.
        This authenticated route uses the shared statistics report body limit
        for bounded series. Other routes retain their existing limits. Immutable references,
        checkpoints and history digests retain evidence without copying raw rows.
        """
        body = await _history_report_body(request)
        async with self.lock:
            now = datetime.now(UTC)
            pending = self.history_request(now)
            if pending is None or body.get("request_version") != pending.version:
                raise web.HTTPConflict(text="History request changed. Reload before importing")
            is_preview = self.saved_history_request(now) is None
            if _unavailable_history_report(body):
                await self._receive_unavailable_history(pending, body, now, is_preview)
            else:
                await self._receive_statistics(pending, body, now, is_preview)
            if request.headers.get("X-OEP-View") == "commands":
                return web.json_response(
                    {
                        "accepted": True,
                        "issue": self.bonus_counters.issue
                        or (None if is_preview else self.history_issue),
                    }
                )
        return await self.snapshot(request)

    async def _receive_unavailable_history(self, pending, body, now, is_preview):
        """Record an expected Recorder failure for the admitted saved or draft request."""
        if is_preview:
            self.bonus_preview.issue = body["error"]
        else:
            self.report_history_issue(body["error"])
            if body["error"] in ("history_missing", "unsupported_statistics"):
                await self._retain_rejected_history(pending, body, now)

    async def _receive_statistics(self, pending, body, now, is_preview):
        """Validate and accept a report under the caller's lock."""
        try:
            channels = parse_statistics(body, pending)
            if is_preview:
                self.bonus_preview.receive(pending, channels, self.bonus_counters.current, now)
            else:
                candidate = derive_statistics(pending, channels, self.bonus_counters.current, now)
        except (ValueError, TypeError, KeyError, OverflowError, OSError) as error:
            if is_preview:
                self.bonus_preview.issue = "incomplete_or_invalid_history"
            else:
                self.report_history_issue(
                    "incomplete_or_invalid_history",
                    f"{type(error).__name__}: {str(error)[:MAX_HISTORY_DIAGNOSTIC_CHARACTERS]}",
                )
                await self._retain_rejected_history(pending, body, now)
            raise web.HTTPBadRequest(
                text="Export statistics are incomplete or invalid. Check Recorder continuity"
            ) from None
        if not is_preview:
            if candidate is not self.bonus_counters.current:
                await self.persist_then_install(
                    self.bonus_counters.save_statistics, candidate, force_replan=False
                )
            self.report_history_issue(
                next(
                    (
                        seed.statistics.issue
                        for seed in candidate.seeds
                        if seed.statistics and seed.statistics.issue
                    ),
                    None,
                )
            )

    async def _retain_rejected_history(self, pending, body, now):
        """Keep the original checkpoint when a saved report invalidates its use."""
        invalid = invalidate_statistics(self.bonus_counters.current, pending, body, now)
        if invalid is not None and invalid is not self.bonus_counters.current:
            await self.persist_then_install(
                self.bonus_counters.save_statistics, invalid, force_replan=False
            )
