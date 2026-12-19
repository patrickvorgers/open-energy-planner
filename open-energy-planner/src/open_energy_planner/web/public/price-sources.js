import {money, when} from "./display.js";
import {message} from "./app-language.js";

const names = {energy_price_forecast_eu: "EnergyPriceForecast EU", epex_predictor: "EpexPredictor", jeroen_nl: "Jeroen.nl", nord_pool: "Nord Pool"};
const name = source => names[source] || source;
export {name as priceSourceName};
const reasons = {
    insufficient_evidence: "Collecting comparable forecast history",
    retained_within_threshold: "Preference retained: Improvement threshold not met",
    challenger_pending: "A better challenger must qualify on consecutive daily assessments",
    switched_after_three_days: "Changed after qualifying daily assessments",
    available_source_fallback: "Preferred coverage unavailable: Using another available forecast",
    published_prices: "Published market prices used",
    available_forecast: "Available forecast used",
    no_forecast_coverage: "Forecast coverage unavailable",
    manual_preference: "Manual forecast preference applied",
};
const CENTS_PER_EURO = 100;
const RETAIN_SAVED_SOURCE = "__retain_saved_source__";

/** Keep provider text out of HTML parsing, including diagnostics and source names. */
function text(tag, value, parent) {
    const node = document.createElement(tag);
    node.textContent = value;
    parent.append(node);
    return node;
}

/** Own only the price-source draft. The page's shared SaveBar owns persistence actions. */
export class PriceSourceSettings {
    constructor(changed) {
        this.changed = changed;
        this.controls = [];
        this.baseline = null;
        this.version = null;
        this.area = null;
        this.latest = null;
    }
    get values() { return this.controls.map(control => control.value === RETAIN_SAVED_SOURCE ? control.dataset.retainedSource : control.value || null); }
    get dirty() { return this.baseline !== null && JSON.stringify(this.values) !== this.baseline; }
    get ready() { return this.controls.length > 0; }
    /** Preserve focus and unsaved choices while read-only polling refreshes quality evidence.
     * Disable refreshStatus only for draft restoration, which must not revive cached status
     * after a failed poll. Confirmed saves and fresh reads always render their own status.
     */
    update(prices, discard = false, refreshStatus = true) {
        this.latest = prices;
        if (refreshStatus) renderQuality(prices);
        const settings = prices.source_preferences;
        const container = document.getElementById("price-source-controls");
        if (!container) return;
        if (this.dirty && !discard) return;
        if (!settings?.available_sources?.length) {
            this.#clearPreferences(container);
            return;
        }
        this.#adoptPreferences(container, prices, settings);
    }

    /** Replace the editable baseline only after accepting the server response. */
    #adoptPreferences(container, prices, settings) {
        const changedArea = this.area !== prices.market_area;
        this.area = prices.market_area;
        this.version = settings.configuration_version;
        const inactive = inactivePreferences(settings);
        this.#refreshControls(container, prices.forecast_selection || [], settings, inactive, changedArea);
        this.controls.forEach((control, index) => {
            control.value = inactive[index] ? RETAIN_SAVED_SOURCE : settings.preferences[index] || "";
        });
        this.baseline = JSON.stringify(this.values);
    }

    #clearPreferences(container) {
        container.replaceChildren();
        this.controls = [];
        this.baseline = null;
        this.area = null;
        this.version = null;
    }

    #refreshControls(container, rows, settings, inactive, changedArea) {
        const choices = JSON.stringify([settings.available_sources, settings.source_horizons_hours, inactive]);
        if (this.ready && !changedArea && this.choices === choices) return;

        container.replaceChildren();
        this.controls = [];
        this.choices = choices;
        for (const row of rows) {
            this.#appendControl(container, row, settings, inactive[this.controls.length]);
        }
    }

    /** Build one bucket, preserving inactive stored choices and source horizon limits. */
    #appendControl(container, row, settings, retained) {
        const label = text("label", message("Forecast preference: {0}–{1} hours ahead", row.lead_start_hours, row.lead_end_hours), container);
        const select = document.createElement("select");
        select.id = `price-source-${this.controls.length}`;
        select.setAttribute("aria-label", label.textContent);
        select.setAttribute("form", "wizard");
        select.dataset.pricePreference = "true";
        select.setAttribute("data-view-control", "");
        if (retained) {
            const option = text("option", message("Automatic: Keep saved preference"), select);
            option.value = RETAIN_SAVED_SOURCE;
            option.disabled = true;
            select.dataset.retainedSource = retained;
        }
        for (const [value, title] of [["", message("Automatic")], ...settings.available_sources.map(source => [source, name(source)])]) {
            const horizon = settings.source_horizons_hours?.[value];
            const unsupported = value && horizon != null && row.lead_end_hours > horizon;
            const option = text("option", unsupported ? message("{0}: Up to {1} hours", title, horizon) : title, select);
            option.value = value;
            option.disabled = Boolean(unsupported);
        }
        select.onchange = () => this.changed();
        label.append(select);
        this.controls.push(select);
        if (retained) {
            text("small", message("The saved source {0} is not supported in this market. Automatic applies until replaced.", name(retained)), label);
        }
    }

    /** Write against the captured area and version, then confirm only the server response. */
    async save(api) {
        const result = await api("/v1/prices/preferences", "PUT", {preferences: this.values, configuration_version: this.version, market_area: this.area});
        this.update(result, true);
    }
    /** Restore only source preferences. Cached status must not replace a later polling failure. */
    discard() { if (this.latest) this.update(this.latest, true, false); }
}

/** Mark saved preferences that cannot be offered as active choices in this market. */
function inactivePreferences(settings) {
    const stored = settings.stored_preferences || settings.preferences || [];
    return stored.map(source => source && !settings.available_sources.includes(source) ? source : null);
}

/** Present recommendations separately from actual/manual use and pair-specific quality evidence.
 * Read chronological entries from now and stop published Nord Pool coverage at the first
 * forecast, other source or gap. Update coverage, replace source rows while preserving open
 * details, then replace provenance. Without #price-source-list, skip rows and provenance.
 */
function renderPublishedSource(prices) {
    const source = document.getElementById("price-published-source");
    if (source) {
        const route = prices.published_source;
        source.hidden = !route;
        const routeReasons = {
            discovering: "Checking Home Assistant configuration",
            ready: "Compatible Home Assistant integration available",
            not_configured: "No Home Assistant Nord Pool integration configured",
            not_loaded: "Home Assistant Nord Pool integration unavailable",
            incompatible: "Home Assistant prices do not match the contract area and currency",
            ambiguous: "More than one compatible Home Assistant Nord Pool integration",
            connection_stale: "Home Assistant connection unavailable",
            waiting_for_publication: "Waiting for Home Assistant to receive published prices",
            request_failed: "Price request failed: Retrying automatically with cached prices retained",
        };
        const selected = route?.selected === "home_assistant_nord_pool" ? message("Home Assistant Nord Pool")
            : route?.selected === "nord_pool_direct" ? message("Nord Pool directly") : message("Checking Home Assistant");
        if (route) {
            const status = message("Published source: Automatic: {0}: {1}", selected, message(routeReasons[route.reason] || "Checking source availability"));
            if (source.textContent !== status) source.textContent = status;
        }
    }
}

function renderPublishedCoverage(prices) {
    const coverage = document.getElementById("price-published-coverage");
    if (!coverage) return;
    const publishedUntil = contiguousPublishedUntil(prices.entries || []);
    coverage.textContent = publishedUntil
        ? message("Known prices from now until {0}. Forecasts fill only unpublished hours.", when(publishedUntil))
        : message("No published Nord Pool prices available from now. Forecasts fill unpublished hours.");
}

function contiguousPublishedUntil(entries) {
    let publishedUntil = null;
    for (const entry of entries) {
        if (entry.kind !== "published" || entry.source_id !== "nord_pool") break;
        if (publishedUntil !== null && Date.parse(entry.start) !== Date.parse(publishedUntil)) break;
        publishedUntil = entry.end;
    }
    return publishedUntil;
}

function renderForecastComparisons(prices) {
    const container = document.getElementById("price-source-list");
    if (!container) return;
    const expanded = [...container.children].map(item => item.querySelector("details")?.open);
    container.replaceChildren();
    for (const row of prices.forecast_selection || []) {
        const item = document.createElement("li");
        text("h3", message("{0}–{1} hours ahead", row.lead_start_hours, row.lead_end_hours), item);
        renderForecastUse(item, row);
        text("p", message("Automatic recommendation: {0}", name(row.recommended_source || row.preferred_source) || message("Collecting evidence")), item);
        renderForecastAssessment(item, row, prices.selection_policy);
        item.append(renderMatchedPredictions(row, expanded[container.children.length] || false));
        if (row.selection_issue) text("p", message("Forecast comparison storage unavailable: The preference may be defaulted after restart"), item);
        container.append(item);
    }
}

function renderForecastUse(item, row) {
    const active = (row.active_sources || []).map(name);
    if (row.published_prices_used) active.unshift(message("Nord Pool (published)"));
    const mode = message(row.selection_mode === "manual" ? "Manual" : "Automatic");
    text("p", message("Active: {0}", active.join(", ") || message("Unavailable")), item);
    text("p", message("Mode: {0}: Preference: {1}", mode, name(row.preferred_source) || message("Unavailable")), item);
}

function renderForecastAssessment(item, row, policy) {
    text("p", message(reasons[row.usage_reason] || "Waiting for prices"), item);
    if (row.reason && row.reason !== row.usage_reason) {
        text("p", message("Automatic assessment: {0}", message(reasons[row.reason] || row.reason)), item);
    }
    if (row.challenger) {
        text("p", message("Challenger: {0}: {1}/{2} daily assessments", name(row.challenger), row.streak, policy?.consecutive_days ?? "?"), item);
    }
}

function renderMatchedPredictions(row, open) {
    const comparisons = row.comparisons || [{
        primary_source: row.primary_source, alternative_source: row.alternative_source, ...row,
    }];
    const detail = document.createElement("details");
    text("summary", message("Forecast quality: Matched original predictions"), detail);
    detail.open = open;
    for (const pair of comparisons) {
        const group = text("dl", "", detail);
        group.className = "settings-summary";
        for (const [title, value] of [
            [name(pair.primary_source) || message("Primary"), formatComparisonError(pair.primary_mae)],
            [name(pair.alternative_source) || message("Alternative"), formatComparisonError(pair.alternative_mae)],
            [message("Matched hours"), pair.matched_hours ?? 0],
            [message("Settled days"), pair.settled_days ?? 0],
            [message("Assessed"), pair.assessed_on ? `${pair.assessed_on} UTC` : message("Not yet assessed")],
        ]) {
            const entry = text("div", "", group);
            text("dt", title, entry);
            text("dd", String(value), entry);
        }
    }
    return detail;
}

function formatComparisonError(mae) {
    return mae == null ? message("Not yet measured") : `${money(mae * CENTS_PER_EURO)} ct/kWh MAE`;
}

function renderForecastProvenance(prices) {
    const provenance = document.getElementById("price-source-provenance");
    if (!provenance) return;
    const expandedSources = new Set([...provenance.querySelectorAll("details[open]")].map(detail => detail.dataset.source));
    provenance.replaceChildren();
    text("p", message("Available forecasts can fill unpublished hours. Actual use is shown in the horizon blocks below."), provenance);
    const sources = text("ul", "", provenance);
    sources.className = "price-source-status";
    const statuses = forecastSources(prices);
    if (!statuses.length) text("p", message("No forecast source status available."), provenance);
    for (const source of statuses) {
        renderForecastSource(source, sources, expandedSources.has(source.source_id));
    }
    for (const [source, issue] of Object.entries(prices.issues || {})) text("p", message("{0}: {1}", name(source), message(issue)), provenance);
}

/** Keep configuration order and include reported sources no longer in the available choices. */
function forecastSources(prices) {
    const statuses = new Map((prices.source_status || []).map(source => [source.source_id, source]));
    const sourceIds = new Set([...(prices.source_preferences?.available_sources || []), ...statuses.keys()]);
    return [...sourceIds].map(sourceId => statuses.get(sourceId) || {source_id: sourceId, available: false});
}

function renderForecastSource(source, sources, open) {
    const item = text("li", "", sources);
    const identity = text("div", "", item);
    text("strong", name(source.source_id), identity);
    text("small", message(source.available ? "Available" : "Unavailable"), identity);
    const dates = text("dl", "", item);
    for (const [label, value] of [
        [message("Forecast issued"), source.issued_at ? when(source.issued_at) : message("Not known")],
        [message("Last forecast interval ends"), source.covered_until ? when(source.covered_until) : message("Not known")],
    ]) {
        const field = text("div", "", dates);
        text("dt", label, field);
        text("dd", value, field);
    }
    const details = text("details", "", item);
    details.dataset.source = source.source_id;
    details.open = open;
    text("summary", message("Details"), details).setAttribute("aria-label", message("Details: {0}", name(source.source_id)));
    text("p", message("Received: {0}", source.received_at ? when(source.received_at) : message("Not known")), details);
    text("p", message("Received shows when the forecast was imported. The last interval does not guarantee uninterrupted coverage."), details);
    if (!source.issued_at) text("p", message("No forecast issue time is available from this source."), details);
}

function renderQuality(prices) {
    renderPublishedSource(prices);
    renderPublishedCoverage(prices);
    renderForecastComparisons(prices);
    renderForecastProvenance(prices);
}
