"""Keep every marked UI label and literal translation call covered by the Dutch catalogue."""

import ast
import json
import re
from html.parser import HTMLParser
from pathlib import Path

WEB = Path(__file__).resolve().parents[3] / "src/open_energy_planner/web"
MESSAGE_CALL = re.compile(r"\b(?:message|translate)\(")
STRING_LITERAL = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')


def _catalogue():
    """Read the same object literal the browser imports without executing JavaScript."""
    text = (WEB / "public/dutch.js").read_text(encoding="utf-8")
    marker = "export const dutch = "
    return json.loads(text[text.index(marker) + len(marker) :].strip().rstrip(";"))


def _balances(text, start, open_char, close_char):
    """Return the index after the matching delimiter outside strings."""
    depth = 1
    quote = None
    escaped = False
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise AssertionError("Unbalanced JavaScript expression")


def _first_argument(text, start):
    """Return the first argument of one call after its opening parenthesis."""
    depth = 1
    quote = None
    escaped = False
    index = start
    while index < len(text) and depth:
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 1:
            return text[start:index].strip()
        index += 1
    assert depth == 0, "Unbalanced message or translate call"
    return text[start : index - 1].strip()


def _top_level_operator(expression, operator):
    """Find a top-level operator while ignoring quoted and nested content."""
    depth = 0
    quote = None
    escaped = False
    index = 0
    while index < len(expression):
        char = expression[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif depth == 0 and expression.startswith(operator, index):
            return index
        index += 1
    return -1


def _message_keys(expression):
    """Extract string literals that are direct results of a message expression."""
    expression = expression.strip()
    if not expression:
        return []
    while expression.startswith("(") and _balances(expression, 1, "(", ")") == len(expression) - 1:
        expression = expression[1:-1].strip()
    match = STRING_LITERAL.fullmatch(expression)
    if match:
        literal = match.group()
        return [json.loads(literal) if literal.startswith('"') else ast.literal_eval(literal)]
    question = _top_level_operator(expression, "?")
    if question != -1:
        depth = 0
        quote = None
        escaped = False
        index = question + 1
        nested = 1
        colon = -1
        while index < len(expression):
            char = expression[index]
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
            elif char in "\"'`":
                quote = char
            elif char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
            elif depth == 0 and char == "?":
                nested += 1
            elif depth == 0 and char == ":":
                nested -= 1
                if nested == 0:
                    colon = index
                    break
            index += 1
        if colon != -1:
            return _message_keys(expression[question + 1 : colon]) + _message_keys(
                expression[colon + 1 :]
            )
    for operator in ("||", "??"):
        position = _top_level_operator(expression, operator)
        if position != -1:
            return _message_keys(expression[:position]) + _message_keys(
                expression[position + len(operator) :]
            )
    return []


def test_every_literal_message_and_html_marker_has_a_dutch_translation():
    """New static labels and interpolated messages cannot ship without catalogue entries."""
    catalogue = _catalogue()
    used = {}

    for path in sorted((WEB / "public").glob("*.js")):
        if path.name in {"dutch.js", "chart.umd.min.js", "schema-upgrade.js"}:
            continue
        source = path.read_text(encoding="utf-8")
        for match in MESSAGE_CALL.finditer(source):
            for key in _message_keys(_first_argument(source, match.end())):
                if key:
                    used.setdefault(key, set()).add(f"public/{path.name}")

    class MarkedPage(HTMLParser):
        """Collect marked text and attributes while rejecting nested replacement targets."""

        def __init__(self, relative):
            super().__init__(convert_charrefs=True)
            self.relative = relative
            self.stack = []
            self.nested = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if "data-i18n" in attrs:
                if any("data-i18n" in item[1] for item in self.stack):
                    self.nested.append((self.relative, tag))
                if attrs.get("data-i18n"):
                    used.setdefault(attrs["data-i18n"], set()).add(self.relative)
            if "data-i18n-label" in attrs and "aria-label" in attrs:
                used.setdefault(attrs["aria-label"], set()).add(self.relative)
            if "data-i18n-title" in attrs and "title" in attrs:
                used.setdefault(attrs["title"], set()).add(self.relative)
            self.stack.append([tag, attrs, []])

        def handle_data(self, data):
            if self.stack:
                self.stack[-1][2].append(data)

        def handle_endtag(self, tag):
            for index in range(len(self.stack) - 1, -1, -1):
                if self.stack[index][0] == tag:
                    item = self.stack.pop(index)
                    if "data-i18n" in item[1] and not item[1].get("data-i18n"):
                        value = re.sub(r"\s+", " ", "".join(item[2])).strip()
                        if value:
                            used.setdefault(value, set()).add(self.relative)
                    break

    nested = []
    for path in sorted(
        list((WEB / "pages").rglob("*.html")) + list((WEB / "partials").glob("*.html"))
    ):
        if path.name == "schema-upgrade.html":
            continue
        page = MarkedPage(str(path.relative_to(WEB).as_posix()))
        page.feed(path.read_text(encoding="utf-8"))
        nested.extend(page.nested)

    assert not nested, f"Nested data-i18n targets would discard markup: {nested}"
    missing = {key: sorted(files) for key, files in used.items() if key not in catalogue}
    assert not missing, f"Missing Dutch translations: {missing}"


def test_ev_request_and_charge_point_statuses_are_in_the_dutch_catalogue():
    """Every emitted request and charge-point status has a Dutch label."""
    catalogue = _catalogue()
    statuses = (
        "Planned",
        "Completed",
        "Cancelled",
        "Expired",
        "Disconnected",
        "Energy source unavailable",
        "Telemetry unavailable",
        "Connection unknown",
        "Vehicle unknown",
        "Measurement only",
        "Request missing",
        "Ready",
        "Soc or limits unavailable",
        "Request finished",
    )
    missing = [status for status in statuses if status not in catalogue]
    assert not missing, f"Missing Dutch EV statuses: {missing}"


def test_evidence_values_forecast_models_and_ev_advice_are_in_dutch_catalogue():
    """Server-owned evidence values, model descriptions and EV advice use Dutch entries."""
    from open_energy_planner.appliances.ev.notifications import EXECUTION_DEVIATION_ADVICE
    from open_energy_planner.forecast_quality.policy import FORECAST_MODELS

    catalogue = _catalogue()
    required = {
        "Yes",
        "No",
        "Currency",
        EXECUTION_DEVIATION_ADVICE,
        *FORECAST_MODELS.values(),
    }
    missing = sorted(key for key in required if key not in catalogue)
    assert not missing, f"Missing Dutch evidence translations: {missing}"


def test_dutch_catalogue_preserves_placeholders_and_plain_prose():
    """Placeholders must survive translation and Dutch values use plain punctuation."""
    for source, dutch in _catalogue().items():
        assert sorted(re.findall(r"\{\d+\}", source)) == sorted(re.findall(r"\{\d+\}", dutch)), (
            f"Placeholder mismatch for {source!r}"
        )
        assert "—" not in dutch and ";" not in dutch, f"Disallowed punctuation for {source!r}"


def test_dutch_catalogue_uses_market_area_terminology():
    """Market-area labels use Dutch wording and obsolete source keys are removed."""
    catalogue = _catalogue()
    assert not [source for source in catalogue if "bidding" in source.lower()]
    assert catalogue["Market area"] == "Marktgebied"
    assert catalogue["Choose market area"] == "Kies een marktgebied"
