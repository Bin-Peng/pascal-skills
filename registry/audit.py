#!/usr/bin/env python3
"""Audit a portable capability registry against explicit observations only."""
from __future__ import annotations
import argparse, json, re, sys
from pathlib import Path
from typing import Any

EXIT_OK, EXIT_FINDINGS, EXIT_INPUT_ERROR = 0, 1, 2
MAX_DOCUMENT_BYTES, MAX_STRING_LENGTH = 128 * 1024, 128
IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
OBSERVATION_KEYS = {"name", "client", "profile", "source", "state", "scope"}
STATES = {"registered", "discovered", "connected", "called"}
STATE_RANK = {"registered": 0, "discovered": 1, "connected": 2, "called": 3}
SCOPES = {"shared", "project"}
COMPONENT_SCOPES = {"shared", "project", "none"}
ADAPTER_STATES = {"declared_only", "prohibited"}
FROZEN_DISABLED = {"startlux"}
REQUIRED_COMPONENT_KEYS = {"id", "kind", "description", "aliases", "status", "backend", "transport", "scope", "default_exposure", "depends_on", "risk", "adapter_status"}

class AuditInputError(ValueError):
    """Malformed or unsafe registry/observation input."""

def _error() -> AuditInputError:
    return AuditInputError("invalid input")

def _string(value: Any, identifier: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_STRING_LENGTH or (identifier and not IDENTIFIER.fullmatch(value)):
        raise _error()
    return value

def _strings(value: Any, identifiers: bool = False) -> list[str]:
    if not isinstance(value, list) or len(value) > 32:
        raise _error()
    result = [_string(item, identifiers) for item in value]
    if len(result) != len(set(result)):
        raise _error()
    return result

def _scalar(value: str) -> Any:
    value = value.strip()
    if value in {"[]", "{}"}:
        return [] if value == "[]" else {}
    if value.startswith("[") and value.endswith("]"):
        body = value[1:-1].strip()
        return [] if not body else [_scalar(item) for item in body.split(",")]
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return value[1:-1]
    if value in {"true", "false"}:
        return value == "true"
    return value

def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = path.read_bytes()
        text = data.decode("utf-8")
    except (OSError, UnicodeError):
        raise _error()
    if len(data) > MAX_DOCUMENT_BYTES:
        raise _error()
    components, current, in_components = [], None, False
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip():
            continue
        if line == "components:":
            in_components = True
            continue
        if not in_components:
            continue
        if line.startswith("  - "):
            if current is not None:
                components.append(current)
            current, pair = {}, line[4:]
        elif line.startswith("    ") and current is not None:
            pair = line.strip()
        else:
            continue
        if ":" not in pair:
            raise _error()
        key, value = pair.split(":", 1)
        key = key.strip()
        if key in current:
            raise _error()
        current[key] = _scalar(value)
    if current is not None:
        components.append(current)
    if not components:
        raise _error()
    return {"components": components}

def load_document(path: Path) -> dict[str, Any]:
    try:
        if path.suffix.lower() in {".json", ".jsn"}:
            if path.stat().st_size > MAX_DOCUMENT_BYTES:
                raise _error()
            with path.open(encoding="utf-8") as stream:
                document = json.load(stream)
        else:
            document = _load_yaml(path)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise _error()
    if not isinstance(document, dict):
        raise _error()
    return document

def _validate_registry(document: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, str], set[str]]:
    components = document.get("components")
    if not isinstance(components, list) or not components:
        raise _error()
    by_id, aliases, names, disabled = {}, {}, set(), set()
    for component in components:
        if not isinstance(component, dict) or set(component) != REQUIRED_COMPONENT_KEYS:
            raise _error()
        component_id = _string(component["id"], True)
        if component_id in names:
            raise _error()
        names.add(component_id)
        aliases_for_component = _strings(component["aliases"], True)
        if any(alias in names or alias in aliases for alias in aliases_for_component):
            raise _error()
        for alias in aliases_for_component:
            names.add(alias)
            aliases[alias] = component_id
        _string(component["description"])
        for key in ("kind", "status", "backend", "transport", "scope", "default_exposure", "risk", "adapter_status"):
            _string(component[key], True)
        dependencies = _strings(component["depends_on"], True)
        if component["status"] not in {"active", "disabled"} or component["default_exposure"] not in {"opt_in", "never"}:
            raise _error()
        if component["scope"] not in COMPONENT_SCOPES or component["adapter_status"] not in ADAPTER_STATES:
            raise _error()
        if component["status"] == "disabled":
            disabled.add(component_id)
            if component["default_exposure"] != "never" or component["adapter_status"] != "prohibited":
                raise _error()
        if component["scope"] == "none" and component["status"] != "disabled":
            raise _error()
        if component_id in FROZEN_DISABLED and (
            component["status"] != "disabled"
            or component["default_exposure"] != "never"
            or component["adapter_status"] != "prohibited"
            or component["scope"] != "none"
        ):
            raise _error()
        by_id[component_id] = {**component, "depends_on": dependencies}
    if not FROZEN_DISABLED <= set(by_id):
        raise _error()
    for component in by_id.values():
        if component["id"] in component["depends_on"]:
            raise _error()
        for dependency in component["depends_on"]:
            if dependency not in by_id or by_id[dependency]["status"] == "disabled":
                raise _error()
        if component["scope"] == "project" and component["id"] != "dbx-vm":
            raise _error()
    return by_id, aliases, disabled

def _validate_observations(observations: Any) -> list[dict[str, str]]:
    if not isinstance(observations, dict) or set(observations) != {"observations"} or not isinstance(observations["observations"], list) or len(observations["observations"]) > 256:
        raise _error()
    result = []
    for item in observations["observations"]:
        if not isinstance(item, dict) or set(item) != OBSERVATION_KEYS:
            raise _error()
        validated = {key: _string(item[key], key not in {"state", "scope"}) for key in OBSERVATION_KEYS}
        if validated["state"] not in STATES or validated["scope"] not in SCOPES:
            raise _error()
        result.append(validated)
    return result

def audit(registry: dict[str, Any], observations: dict[str, Any]) -> dict[str, Any]:
    by_id, aliases, disabled = _validate_registry(registry)
    items = _validate_observations(observations)
    known_names, state_counts, resolved_counts, identities = set(by_id) | set(aliases), {state: 0 for state in STATES}, {}, set()
    unknown_count = disabled_count = scope_violation_count = dependency_unmet_count = 0
    observed_components = set()
    observations_by_identity: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for item in items:
        state_counts[item["state"]] += 1
        name = item["name"]
        if name not in known_names:
            unknown_count += 1
            continue
        component_id = aliases.get(name, name)
        component = by_id[component_id]
        observed_components.add(component_id)
        identity = (component_id, item["client"], item["profile"])
        identities.add(identity)
        observations_by_identity.setdefault((item["client"], item["profile"], item["scope"]), []).append({**item, "component_id": component_id})
        resolved_counts[component_id] = resolved_counts.get(component_id, 0) + 1
        if component["scope"] == "project" and item["scope"] != "project":
            scope_violation_count += 1
        if component_id in disabled:
            disabled_count += 1
    for (client, profile, scope), observed in observations_by_identity.items():
        states_by_component = {}
        for item in observed:
            states_by_component[item["component_id"]] = max(states_by_component.get(item["component_id"], -1), STATE_RANK[item["state"]])
        for item in observed:
            component = by_id[item["component_id"]]
            for dependency in component["depends_on"]:
                if states_by_component.get(dependency, -1) < STATE_RANK[item["state"]]:
                    dependency_unmet_count += 1
    missing = sorted({component_id for component_id, component in by_id.items() if component["status"] == "active"} - observed_components)
    called_identity_count = sum(1 for observed in observations_by_identity.values() if any(item["state"] == "called" for item in observed))
    findings = unknown_count + disabled_count + scope_violation_count + dependency_unmet_count + len(missing)
    return {"registry_valid": True, "exit_code": EXIT_OK if findings == 0 else EXIT_FINDINGS, "known_items": sorted(by_id), "known_aliases": sorted(aliases), "disabled_items": sorted(disabled), "resolved_counts": dict(sorted(resolved_counts.items())), "state_counts": {key: value for key, value in state_counts.items() if value}, "identity_count": len(identities), "called_identity_count": called_identity_count, "unknown_item_count": unknown_count, "disabled_observation_count": disabled_count, "scope_violation_count": scope_violation_count, "dependency_unmet_count": dependency_unmet_count, "missing_item_count": len(missing), "missing_items": missing}

class _Parser(argparse.ArgumentParser):
    """Report argument errors without echoing user-supplied tokens."""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_INPUT_ERROR, "invalid arguments\n")

def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description="Audit a declarative capability registry against explicit observations.")
    parser.add_argument("--registry", required=True)
    parser.add_argument("--observations", required=True)
    args = parser.parse_args(argv)
    try:
        result = audit(load_document(Path(args.registry)), load_document(Path(args.observations)))
    except AuditInputError:
        print("invalid input", file=sys.stderr)
        return EXIT_INPUT_ERROR
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return int(result["exit_code"])

if __name__ == "__main__":
    raise SystemExit(main())
