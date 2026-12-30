"""Explicit addresses for document retention dependencies."""

import hashlib
from dataclasses import dataclass
from re import fullmatch


@dataclass(frozen=True)
class DocumentReference:
    """Address one whole document, including a target that does not exist yet."""

    namespace: str
    name: str

    def __post_init__(self):
        """Reject ambiguous addresses before storing them or using them for retention."""
        if not fullmatch(r"[a-z][a-z-]*", self.namespace) or (
            not self.name or any(char in self.name for char in ("/", "\\", "\0"))
        ):
            raise ValueError("Invalid archive document address")

    def index_key(self):
        """Use the compact dictionary key of the address, independent of document content."""
        return hashlib.sha256(f"{self.namespace}\0{self.name}".encode()).hexdigest()


def versioned_document(namespace, kind, version):
    """Address the immutable document with this domain-specific name."""
    return DocumentReference(namespace, f"{kind}-{version}.json")


def forecast_evidence_references(snapshot):
    """Protect the exact original forecasts opened by Forecast quality."""
    references = set()
    for namespace in ("demand", "solar"):
        for entry in snapshot.get(f"{namespace}_evidence", ()):
            kind = (
                "consumer-forecast"
                if namespace == "demand" and entry.get("model") == "consumer-composite-v1"
                else "forecast"
            )
            references.add(versioned_document(namespace, kind, entry["forecast_version"]))
    return references


def plan_value_references(field, rows):
    """Only original forecast evidence fields in a packed plan own these links."""
    if field in ("demand_evidence", "solar_evidence"):
        return forecast_evidence_references({field: rows})
    return ()


def versioned_references(namespace, kind, versions):
    """Protect whole versioned documents and ignore absent optional references."""
    references = set()
    for version in versions:
        if version is not None:
            if not isinstance(version, str) or not fullmatch(r"[0-9a-f]{64}", version):
                raise ValueError("Invalid explicit document reference")
            references.add(versioned_document(namespace, kind, version))
    return references


def accuracy_capture_references(body):
    """Preserve the original archived forecasts associated with a daily comparison."""
    return versioned_references(
        "demand",
        "forecast",
        (forecast.get("version") for forecast in body["capture"]["forecasts"].values()),
    )


def quality_candidate_references(namespace, body):
    """Name original candidate documents that Forecast quality actually opens."""
    versions = [row if isinstance(row, str) else row["version"] for row in body["forecasts"]]
    return versioned_references(namespace, "forecast", versions)


def selection_capture_references(body):
    """Keep the original forecast documents associated with the two frozen scenarios."""
    namespace = body["kind"]
    if namespace not in ("demand", "solar"):
        raise ValueError("Invalid forecast comparison kind")
    return versioned_references(
        namespace,
        "forecast",
        (body[role].get("forecast_version") for role in ("baseline", "candidate")),
    )


def solar_training_references(body):
    """Protect the latest reported and last usable solar training records."""
    return versioned_references("solar", "ml-training", (body["report"], body.get("usable")))


def solar_forecast_references(body):
    """The selected projection records training report references for learned sources."""
    forecast = body["forecast"]
    if forecast.get("model") != "solar-selected-v1":
        return ()
    return versioned_references("solar", "ml-training", forecast.get("calibration_versions", ()))


def demand_component_references(body):
    """Protect a composite document only when the component pointer reads it."""
    return versioned_references("demand", "consumer-forecast", (body.get("version"),))


def solar_day_references(body):
    """Keep the original solar projections associated with the frozen daily models."""
    return versioned_references(
        "solar", "forecast", (body["baseline_version"], body.get("ml_version"))
    )


def solar_assessment_references(body):
    """Keep the fits recorded by historical solar replay windows."""
    return versioned_references(
        "solar", "historical-fit", (window["training_reference"] for window in body["windows"])
    )


def solar_training_report_references(body):
    """Keep the historical fits included in an original training report."""
    assessment = body["summary"].get("historical_assessment")
    return solar_assessment_references(assessment) if assessment is not None else ()
