#!/usr/bin/env bash
set -eu
exec python3 -B - "$@" <<'PY'
"""Read-only Skill inventory by scope, for the 2026-12-20 pool model.

Public pool model: ~/.agents/skills holds only external/, general/, scenario/,
learned/ and AGENTS.md. There are no top-level skill aliases any more, so this
script no longer requires or checks them. What it checks instead:

  * every skill folder under a category directory has a readable SKILL.md
  * a skill name maps to exactly one body inside the pool
  * SKILL.md `name` matches the folder name
  * client projections (~/.claude/skills, ~/.codex/skills, ...) point into a
    category directory, not at the pool root or a retired top-level path
  * DSH profiles register the three category dirs through customSkillDirs

Machines still on the older layout (top-level links under the pool root) are
only *noted* with INFO, never failed: the goal is portability across machines.
The one known exception is `ego-browser`: ego lite recreates that top-level
link on every launch/upgrade, so it is reported separately as `known exception`
(owner decision 2026-12-21) and never counts as a violation.
"""

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

CATEGORIES = ('general', 'scenario', 'external')
CLIENTS = (
    '.claude/skills',
    '.codex/skills',
    '.pi/agent/skills',
    '.dsh/skills',
    '.config/opencode/skills',
)
# Profiles that are expected to register the category dirs. desktop/web are
# accepted as-is by an owner decision, so a missing registration there is INFO.
DSH_EXPECTED = ('acp', 'dsh-tui', 'headless')
DSH_ACCEPTED_GAP = ('desktop', 'web')
IGNORED_TOPLEVEL = {'learned', 'AGENTS.md', 'CLAUDE.md', 'README.md'}
# ego lite recreates ~/.agents/skills/ego-browser on launch/upgrade; owner
# 2026-12-21 accepted it as a known exception instead of a rule violation.
KNOWN_TOPLEVEL_EXCEPTIONS = {'ego-browser'}

parser = argparse.ArgumentParser(description='Read-only Skill inventory by scope')
parser.add_argument('--project', action='append', type=Path, default=[], help='project root')
parser.add_argument('--source', action='append', type=Path, default=[], help='source skills directory')
options = parser.parse_args()

home = Path.home()
pool = home / '.agents/skills'
pool_real = pool.resolve() if pool.exists() else pool
defaults = home / '.agents/skill-audit.json'
if not options.project and not options.source and defaults.is_file():
    settings = json.loads(defaults.read_text(encoding='utf-8'))
    options.project = [Path(value) for value in settings.get('projects', [])]
    options.source = [Path(value) for value in settings.get('sources', [])]
projects = sorted({root.expanduser().resolve() for root in options.project})
sources = sorted({root.expanduser().resolve() for root in options.source})

entries = defaultdict(list)
counts = Counter()
issues = []
notes = []


def frontmatter_name(entry_file):
    try:
        text = entry_file.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    if not text.startswith('---'):
        return None
    body = text.split('\n---', 1)[0]
    match = re.search(r'^name:[ \t]*(.+)$', body, re.MULTILINE)
    if not match:
        return None
    return match.group(1).strip().strip('"\'')


def inspect(scope, folder):
    try:
        target = folder.resolve(strict=True)
        entry = target / 'SKILL.md'
        if not entry.is_file():
            if folder.is_symlink():
                issues.append(f'no entry: {folder}')
            elif scope == 'public':
                issues.append(f'missing SKILL.md: {folder}')
            return
        digest = hashlib.sha256(entry.read_bytes()).hexdigest()
    except (OSError, RuntimeError):
        # client projections are reported once by the projection check below
        if scope != 'client':
            issues.append(f'unresolved: {folder}')
        return
    kind = 'link' if folder.is_symlink() else 'body'
    counts[scope, kind] += 1
    print(scope, kind, folder.name, digest[:12], folder, '->', target, sep='\t')
    entries[folder.name].append((scope, target, digest))
    if scope == 'public':
        declared = frontmatter_name(entry)
        if declared and declared != folder.name:
            issues.append(f'name mismatch: {folder} declares {declared!r}')
    if scope in ('public', 'alias', 'client') and any(
        root in target.parents for root in [*sources, home / '.orca/bots', *(root / '.agents/skills' for root in projects)]
    ):
        issues.append(f'global exposure: {folder}')
    if scope == 'project' and any(root in target.parents for root in sources):
        issues.append(f'source linked into project: {folder}')


def scan(scope, root):
    root = root.expanduser()
    if root.is_symlink() and not root.is_dir():
        issues.append(f'unresolved root: {root}')
    if not root.is_dir():
        return
    for folder in sorted(root.iterdir()):
        if folder.name.startswith('.'):
            continue
        if folder.is_dir() or folder.is_symlink():
            inspect(scope, folder)


for category in CATEGORIES:
    scan('public', pool / category)
scan('alias', pool)
for client in CLIENTS:
    scan('client', home / client)
for root in sorted((home / '.orca/bots').glob('*/skills')):
    scan('bot', root)
for root in sources:
    if not root.is_dir():
        issues.append(f'missing source: {root}')
    scan('source', root)
for root in projects:
    if not (root / '.agents/skills').is_dir():
        issues.append(f'missing project skill directory: {root}')
    for subdir in ('.agents/skills', '.claude/skills', 'skills'):
        directory = root / subdir
        if directory not in sources:
            scan('project', directory)


# --- pool shape: no top-level aliases, no second body -----------------------
bodies = defaultdict(set)
for name, records in entries.items():
    paths = {target for scope, target, digest in records if scope == 'public'}
    if len(paths) > 1:
        issues.append(f'duplicate body in pool: {name} -> {sorted(map(str, paths))}')

if pool.is_dir():
    for child in sorted(pool.iterdir()):
        name = child.name
        if name.startswith('.') or name in IGNORED_TOPLEVEL or name in CATEGORIES:
            continue
        if child.is_symlink():
            if name in KNOWN_TOPLEVEL_EXCEPTIONS:
                notes.append(
                    f'known exception: top-level link {name} -> {child.readlink()}'
                    ' (ego lite recreates it; owner 2026-12-21)'
                )
                continue
            target = child.resolve()
            try:
                inside = target.relative_to(pool_real).parts
            except ValueError:
                inside = ()
            if inside and inside[0] in CATEGORIES:
                notes.append(f'legacy top-level alias (retired, harmless): {name} -> {child.readlink()}')
            else:
                notes.append(f'top-level link outside categories: {name} -> {child.readlink()}')
        elif child.is_dir() and (child / 'SKILL.md').is_file():
            issues.append(f'top-level skill body not allowed: {child}')
        elif child.is_dir():
            notes.append(f'unexpected top-level directory: {child}')
else:
    notes.append(f'no public pool at {pool}')


# --- client projections must land in a category dir ------------------------
for client in CLIENTS:
    root = home / client
    if not root.is_dir():
        continue
    for link in sorted(root.iterdir()):
        if not link.is_symlink() or link.name.startswith('.'):
            continue
        try:
            target = link.resolve(strict=True)
        except (OSError, RuntimeError):
            issues.append(f'broken projection: {link} -> {link.readlink()}')
            continue
        try:
            rel = target.relative_to(pool_real)
        except ValueError:
            continue  # upstream or unrelated absolute target: not ours to judge
        if not rel.parts:
            issues.append(f'projection points at pool root: {link}')
        elif rel.parts[0] not in CATEGORIES:
            issues.append(f'projection points at pool top level: {link} -> {link.readlink()}')


# --- DSH customSkillDirs coverage -----------------------------------------
dsh = home / '.dsh'
profiles = dsh / 'profiles'
if not profiles.is_dir():
    notes.append('no dsh profiles on this machine; customSkillDirs check skipped')
else:
    for profile_dir in sorted(p for p in profiles.iterdir() if p.is_dir()):
        profile = profile_dir.name
        patch = profile_dir / 'cordis.patch.yml'
        if not patch.is_file():
            if profile in DSH_EXPECTED:
                issues.append(f'dsh {profile}: no cordis.patch.yml to register customSkillDirs')
            continue
        text = patch.read_text(encoding='utf-8', errors='replace')
        missing = [c for c in CATEGORIES if f'.agents/skills/{c}' not in text]
        if not missing:
            print('dsh', 'ok', profile, 'customSkillDirs covers general/scenario/external', sep='\t')
        elif profile in DSH_EXPECTED:
            issues.append(f'dsh {profile}: customSkillDirs missing {",".join(missing)}')
        else:
            note = 'owner-accepted gap' if profile in DSH_ACCEPTED_GAP else 'not registered'
            notes.append(f'dsh {profile}: customSkillDirs missing {",".join(missing)} ({note})')


for name, records in sorted(entries.items()):
    locations = {target for scope, target, digest in records if scope != 'source'}
    if len(locations) > 1:
        print('review same name', name, len(locations), sep='\t')
    if any(scope == 'source' for scope, target, digest in records) and locations:
        state = 'same' if len({digest for scope, target, digest in records}) == 1 else 'different'
        print('source vs runtime SKILL.md', name, state, sep='\t')
for (scope, kind), count in sorted(counts.items()):
    print('total', scope, kind, count, sep='\t')
for note in notes:
    print('INFO', note, sep='\t')
for issue in issues:
    print('CHECK', issue, sep='\t')
raise SystemExit(int(bool(issues)))
PY
