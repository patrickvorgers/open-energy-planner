"""Keep inverter display names independent of physical revisions and saved plans."""

from open_energy_planner.solar.calculation.model import identity, version

DOCUMENT = "inverter-display-names.json"
MAX_NAME_LENGTH = 100
MAX_NAMES = 150


def parse_inverter_names(value):
    """Validate bounded, printable display names keyed by the stable installation identity."""
    if not isinstance(value, dict) or len(value) > MAX_NAMES:
        raise ValueError("Invalid inverter names")
    names = {}
    for key, name in value.items():
        identity(key)
        name = name.strip() if isinstance(name, str) else ""
        if not name or not name.isprintable():
            raise ValueError("Invalid inverter display name")
        if len(name) > MAX_NAME_LENGTH:
            raise ValueError("Inverter display name is too long")
        names[key] = name
    return names


def inverter_name_state(documents):
    """Read the independent rename revision. Older installations start with no aliases."""
    try:
        labels = parse_inverter_names(documents.read(DOCUMENT))
    except FileNotFoundError:
        labels = {}
    return {"names": labels, "version": version(labels)}


def write_inverter_names(documents, names):
    """Save only presentation data, leaving source bindings and physical revisions untouched."""
    documents.write(DOCUMENT, names)
