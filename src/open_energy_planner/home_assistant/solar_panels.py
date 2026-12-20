"""Follow confirmed HA panel geometry without owning physical inverter settings."""

from dataclasses import dataclass, replace
from enum import StrEnum

from open_energy_planner.solar.calculation.model import SolarImport, SolarSource
from open_energy_planner.solar.wire import parse_import


class PanelState(StrEnum):
    """Separate confirmed manual ownership from available or temporarily missing HA settings."""

    MANUAL = "manual"
    MANUAL_FALLBACK = "manual_fallback"
    MANUAL_OVERRIDE = "manual_override"
    FOLLOWING = "following"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class PanelSettings:
    """Carry validated provider geometry or the last accepted provider snapshot."""

    state: PanelState
    imports: tuple[SolarImport, ...] = ()

    @property
    def managed(self):
        """Keep HA ownership during outages instead of silently enabling manual overrides."""
        return self.state in (PanelState.FOLLOWING, PanelState.UNAVAILABLE)

    def document(self):
        """Expose ownership and availability without making provider data another editable draft."""
        return {"state": self.state.value, "managed": self.managed}


def _fresh_panel_proposal(catalogue, entity_id):
    """Return only explicit panel evidence from a current, ready Energy catalogue."""
    body = catalogue.get("data")
    if not body or catalogue["stale"] or body["suggestions"]["energy_status"] != "ready":
        return None
    return next(
        (
            group
            for group in body["suggestions"].get("solar_configurations", ())
            if group["entity_id"] == entity_id
        ),
        None,
    )


def automatic_panel_settings(catalogue, entity_id, previous=None):
    """Resolve manual fallback and preserve accepted HA ownership through outages.

    A fresh explicit provider failure permits manual entry when no accepted imports exist.
    An absent group, unreadable provider or stale catalogue never proves removal.
    Persisted imports preserve ownership through restart until HA confirms otherwise.
    """
    retained = previous.ha_imports if previous is not None else ()
    unknown = PanelSettings(PanelState.UNAVAILABLE, retained)
    proposal = _fresh_panel_proposal(catalogue, entity_id)
    if proposal is None:
        return unknown
    if proposal["issue"] == "solar_configuration_not_available":
        return PanelSettings(PanelState.MANUAL)
    if proposal["issue"] is not None:
        return unknown if retained else PanelSettings(PanelState.MANUAL_FALLBACK)
    return PanelSettings(
        PanelState.FOLLOWING, tuple(parse_import(provider) for provider in proposal["providers"])
    )


def panel_settings(catalogue, entity_id, previous=None):
    """Respect explicit manual ownership before resolving fresh automatic metadata."""
    if previous is not None and previous.manual_panel_settings:
        return PanelSettings(PanelState.MANUAL_OVERRIDE)
    return automatic_panel_settings(catalogue, entity_id, previous)


def follow_panels(source: SolarSource, settings: PanelSettings):
    """Replace complete linked planes, retain outage geometry, or release confirmed manual ownership.

    Converter identity, AC rating, efficiency, hybrid status and curtailment settings
    remain independently configured. Forecast-model inverter limits are provenance only.
    """
    if settings.state == PanelState.FOLLOWING:
        panels = tuple(panel for provider in settings.imports for panel in provider.panels)
        return replace(
            source,
            panels=panels,
            capacity_w=sum(panel.capacity_w for panel in panels),
            ha_imports=settings.imports,
        )
    if not settings.managed:
        return replace(source, ha_imports=())
    return source


def _validate_managed_panels(source, retained, settings):
    """Require the latest authorized geometry or the retained geometry during an outage."""
    if settings.state == PanelState.UNAVAILABLE and (
        retained is None or retained.manual_panel_settings
    ):
        raise ValueError("Wait for complete Home Assistant panel settings")
    baseline = replace(retained, manual_panel_settings=False) if retained else source
    expected = follow_panels(baseline, settings)
    if (source.capacity_w, source.geometry, source.ha_imports) != (
        expected.capacity_w,
        expected.geometry,
        expected.ha_imports,
    ):
        raise ValueError("Panel settings are managed in Home Assistant. Reload before saving")


def validate_panel_settings(candidate, current, catalogue):
    """Require exact automatic geometry or an explicit manual choice without provider provenance."""
    previous = {source.entity_id: source for source in current.sources} if current else {}
    for source in candidate.sources:
        if source.manual_panel_settings:
            continue
        retained = previous.get(source.entity_id)
        settings = automatic_panel_settings(catalogue, source.entity_id, retained)
        if settings.managed:
            _validate_managed_panels(source, retained, settings)
        elif source.ha_imports:
            raise ValueError("The solar forecast link changed. Reload before saving")
