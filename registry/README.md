# Portable capability registry

`agent-capabilities.yaml` is a public, declarative inventory. It does not activate, synchronize, repair, discover, connect, or call a provider. It contains no host paths, usernames, addresses, credentials, or runtime observations.

## Scope and policy

- `exa` is the canonical provider name; `chatgpt-exa` is a compatibility alias and is not silently treated as a second connection.
- `magpie-settings` and `magpie-memory` are shared host-service declarations. Their entries do not grant read, write, or settings-change permission.
- `browse`, `dbx`, `dbx_http`, and `dbx-vm` are explicit opt-in adapter examples. `dbx` uses a stdio example, while `dbx_http` and `dbx-vm` deliberately remain distinct transports; they are not interchangeable. `dbx-vm` is project-scoped.
- `startlux` is retained as disabled and prohibited. The audit rejects a registry that flips it to active or exposes it, and an observation of it is a finding.
- Every component has a backend, transport, scope, dependency list, risk, default exposure, and adapter status. Shared definitions do not share bot identity or authorization.

## Audit input and use

The audit consumes only two explicitly supplied files:

```text
python3 registry/audit.py \
  --registry registry/agent-capabilities.yaml \
  --observations /path/to/redacted-observations.json
```

Observation JSON must have exactly one top-level key, `observations`, whose entries have exactly these fields:

`scope` is `shared` or `project`; a project-scoped declaration such as `dbx-vm` cannot be observed as shared. Dependencies are checked for the same client/profile/scope identity and must have at least the observed capability state. A `called` observation never promotes another profile, and `registered`, `discovered`, or `connected` never imply `called`.

```json
{"observations": [{"name": "exa", "client": "fixture-client", "profile": "fixture-profile", "source": "fixture", "state": "connected", "scope": "shared"}]}
```

`state` is one of `registered`, `discovered`, `connected`, or `called`. The name, client, and profile identify an exact observation identity; different profiles are never flattened. The source is descriptive evidence provenance, not a permission grant. No evidence means unknown; an observation at one state does not imply the next state.

The command exits `0` when the registry and observations have no findings, `1` when unknown names, disabled observations, missing active declarations, scope violations, or unmet dependencies are found, and `2` for malformed input. Data errors intentionally say only `invalid input`, and argument errors say `invalid arguments`; neither echoes file values or command-line tokens. The parser reads the specified files only; it does not inspect environment variables, local configuration, credentials, network services, or runtime clients.

## Validation coverage

The audit rejects malformed types, unexpected fields, duplicate component IDs, duplicate aliases (including an alias equal to another component ID), duplicate YAML component keys, self-dependencies, dependencies on disabled components, unknown dependencies, invalid scope/status combinations, disabled entries that are exposed, activation or removal of the frozen disabled entry, unknown observation names, disabled observations, cross-scope project observations, and unmet dependencies. It reports registration/discovery/connection/call states separately. A canonical name and its alias observed in the same client/profile are one identity, not two.

The implementation uses only Python's standard library and a deliberately restricted YAML reader for this checked-in registry. The observations format is JSON to avoid requiring a YAML package. This is not a general YAML parser: it consumes only the `components:` block, ignores other top-level keys, and tolerates the registry's simple scalar forms; do not use it as a validator for arbitrary YAML. It is not a substitute for a signed inventory or authorization system.

## Tests

```text
python3 -m unittest tests/registry/test_audit.py -v
```

Tests use synthetic fixtures only and cover unit validation, integration of registry plus observations, and CLI exit/output behavior. No real backend is contacted.

Executable-line coverage is measured without installing anything:

```text
python3 tests/registry/measure_coverage.py
```

The script uses the standard-library `trace` module, runs the unit/integration suite and `main()` in one process, and counts non-docstring statement lines in `audit.py`; CLI subprocess runs are not credited, so the number is conservative. Last measured on Python 3.14.6: 191/191 executable lines (100.00%). This is line coverage of the audit module only and does not imply the registry policy is complete or that any real backend was exercised.

## Public-source notes

The structure follows the YAML 1.2.2 mapping/sequence model (`https://yaml.org/spec/1.2.2/`) and uses Python standard-library `argparse`, `unittest`, and `subprocess` behavior (`https://docs.python.org/3/library/argparse.html`, `https://docs.python.org/3/library/unittest.html`, `https://docs.python.org/3/library/subprocess.html`). Public GitHub searches found capability-file examples but no directly reusable implementation that matched this registry's no-runtime-access and exact-profile audit boundary; no external code was copied.

## Rollback

Delete the newly added `registry/` and `tests/registry/` files from this branch. Existing skills, runtime configuration, and vault content are not modified.
