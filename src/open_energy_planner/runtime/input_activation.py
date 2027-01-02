"""Activate durable app-owned inputs without changing their domain writers."""

from __future__ import annotations

import logging
from asyncio import CancelledError
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from open_energy_planner.contracts.planning_basis import ContractBasisSource

if TYPE_CHECKING:
    from open_energy_planner.contracts.storage import ContractStore
    from open_energy_planner.home_assistant.observations import BasisSource
    from open_energy_planner.installation.storage import InstallationStore
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.prices.service import PriceService
    from open_energy_planner.storage.counters import CounterStore


@dataclass(frozen=True, kw_only=True)
class ContractInputBinding:
    """Borrow the inputs needed to add tariff evidence to the current future basis."""

    basis_source: BasisSource
    get_prices: Callable[[], PriceService | None]
    contracts: ContractStore
    bonus_counters: CounterStore
    owns_market_prices: bool
    tariff_scripts: object | None = None

    def prepare(self, live, installation):
        """Build the contract basis and select it only for a configured app."""
        basis = ContractBasisSource(
            self.basis_source,
            self.get_prices,
            lambda: self.contracts.current,
            lambda: self.bonus_counters.current,
            effective_prices=self.tariff_scripts.prices if self.tariff_scripts else None,
            effective_price_problem=self.tariff_scripts.problem if self.tariff_scripts else None,
            price_publication_deadline=live.price_publication_deadline if live else None,
        )
        if live and self._contract_authority_available(installation):
            live.basis_source = basis
        return basis

    def _contract_authority_available(self, installation: InstallationStore):
        """A configuration, price source or blocked tariff authority selects contract inputs."""
        return (
            installation.current is not None
            or self.owns_market_prices
            or self.contracts.current is not None
            or self.contracts.issue
        )


@dataclass(frozen=True, kw_only=True)
class InputActivation:
    """Apply installed settings and wake their dependent planning inputs."""

    write: Callable[..., Awaitable[CancelledError | None]]
    wake_prices: Callable[[], None]
    live: LiveInputs | None
    contract_basis: ContractBasisSource
    logger: logging.Logger

    async def persist_then_install(
        self,
        save,
        candidate,
        install=None,
        *,
        contract_input=True,
        force_replan=True,
        defer_refresh=False,
    ):
        """Save under the caller-held app lock, then install before propagating cancellation.

        Drain repeated request cancellations while the storage thread owns its
        write. Writer failures propagate without installation or refresh. A
        successful save becomes authoritative before cancellation is re-raised.
        Contract-related writes activate contract inputs. Unrelated settings must
        pass contract_input=False to retain the existing future-input adapter.
        Explicit contract writes also wake the price owner to admit a newly configured area.
        Background evidence writes use the next planning boundary with force_replan=False.
        Command-affecting writes that defer refresh must revoke obsolete commands in
        their install callback before the next planning boundary, as setup does.
        """
        cancellation = await self.write(save, candidate)
        if install is not None:
            install(candidate)
        if contract_input and force_replan:
            self.wake_prices()
        await self._refresh_live_inputs(contract_input, force_replan, defer_refresh)
        self.logger.info(
            "Configuration saved (%s). Updated settings are now active%s.",
            type(candidate).__name__,
            ". Planning prerequisites have been rechecked"
            if self.live and not defer_refresh
            else "",
        )
        if cancellation is not None:
            raise cancellation

    async def _refresh_live_inputs(self, contract_input, force_replan, defer_refresh):
        """Keep unrelated changes on their original basis and defer refresh when authorized."""
        live = self.live
        if not live:
            return
        if contract_input:
            live.basis_source = self.contract_basis
        if defer_refresh:
            live.replan_requested = True
        else:
            await live.refresh_async(force=force_replan)
