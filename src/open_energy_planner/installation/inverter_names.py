"""Keep inverter display names independent of physical revisions and saved plans."""

from open_energy_planner.solar.calculation.model import identity, version

DOCUMENT = "inverter-display-names.json"
GENERATED_DOCUMENT = "inverter-generated-names.json"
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


def parse_generated_names(value, names):
    """Validate the generated identity subset and give it a canonical order."""
    if not isinstance(value, list) or len(value) > len(names):
        raise ValueError("Invalid generated inverter names")
    if any(not isinstance(key, str) or key not in names for key in value):
        raise ValueError("Invalid generated inverter name identity")
    if len(set(value)) != len(value):
        raise ValueError("Duplicate generated inverter name identity")
    return sorted(value)


def next_inverter_name_state(edit, saved, inverter_ids):
    """Keep provenance for retained legacy aliases and validate the edited name map."""
    names = parse_inverter_names(edit["names"])
    if not names.keys() <= inverter_ids:
        raise ValueError("Inverter name has no configured inverter")
    inherited = [key for key in saved["generated"] if names.get(key) == saved["names"][key]]
    generated = parse_generated_names(edit.get("generated", inherited), names)
    updated = {"names": names, "generated": generated}
    previous = {"names": saved["names"], "generated": saved["generated"]}
    return None if updated == previous else updated


def inverter_name_state(documents):
    """Read aliases, matching generated-name provenance and their independent revision."""
    try:
        labels = parse_inverter_names(documents.read(DOCUMENT))
    except FileNotFoundError:
        labels = {}
    try:
        automatic = parse_inverter_names(documents.read(GENERATED_DOCUMENT))
    except FileNotFoundError:
        automatic = {}
    # Older writers can change an alias while leaving the optional document intact.
    generated = sorted(key for key, name in automatic.items() if labels.get(key) == name)
    state = {"names": labels, "generated": generated}
    return {**state, "version": version(state if generated else labels)}


def write_inverter_names(documents, state):
    """Write aliases and provenance together within the caller's setup transaction."""
    names = state["names"]
    documents.write(DOCUMENT, names)
    documents.write(GENERATED_DOCUMENT, {key: names[key] for key in state["generated"]})
