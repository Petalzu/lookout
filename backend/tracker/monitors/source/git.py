"""Per-package SPEC metadata and changelog from one managed full clone of openRuyi.

A single external source, peer to OBS and nvchecker. One full bare clone holds the
entire history (for changelogs) and every current SPEC blob (read via cat-file), so
all reads are offline and only `git fetch` touches the network. git performs history
simplification (`-- PATH`) and trailer extraction (`%(trailers)`) itself. After
bootstrap, only commits since the saved ancestor are traversed. Rewritten history
or a changed parser environment requires a full reconciliation.
Following nv.py, subprocess calls and pure parsing are separate for testability.
"""
import hashlib
import io
import re
import subprocess
import time
from itertools import batched
from pathlib import Path

from tracker.monitors.schedule import Schedule

FS, GS, RS = '\x1f', '\x1d', '\x1e'   # field / signed-off / record separators
_SIZE_LIMIT = 1024 * 1024
# Changes to history interpretation invalidate saved collection checkpoints.
HISTORY_VERSION = 1


class MacroReadError(ValueError):
    """The configured macro set could not be read completely."""


def polling(spec):
    interval = spec['interval_seconds']
    return Schedule(interval, min(interval * 2, 900), max(interval, 900))


def head(repo, git='git'):
    value, error = _git_text(['-C', repo, 'rev-parse', 'HEAD'], git)
    return value.strip() if value else None, error


def spec_catalogue(repo, revision='HEAD', git='git'):
    """Map each source package to its preferred regular blob, if present."""
    listing, error = _git_text(['-C', repo, 'ls-tree', '-r', '-z', '--full-tree',
                                revision, '--', 'SPECS'], git)
    if error or listing is None:
        return None, error
    catalogue = {}
    for record in listing.split('\0'):
        if not record:
            continue
        metadata, separator, path = record.partition('\t')
        fields = metadata.split()
        if not separator or len(fields) != 3:
            return None, 'SPEC package tree is malformed'
        parts = path.split('/')
        if (fields[0] in ('100644', '100755') and fields[1] == 'blob'
                and len(parts) == 3 and parts[0] == 'SPECS'
                and parts[1] and parts[2].endswith('.spec')):
            name = parts[1]
            catalogue.setdefault(name, None)
            if parts[2] == f'{name}.spec' and re.fullmatch(r'[A-Za-z0-9_.+-]+', name):
                catalogue[name] = fields[2]
    return catalogue, None


def is_ancestor(repo, previous, current, git='git'):
    if not previous:
        return False
    _, error = _git_text(['-C', repo, 'merge-base', '--is-ancestor', previous, current], git)
    return error is None


def changed_packages(repo, previous, current, git='git'):
    """Compare trees, including merge resolutions and both sides of renames."""
    paths, error = _git_text(['-C', repo, 'diff', '--name-only', '-z', '--no-renames',
                              previous, current, '--', 'SPECS'], git)
    if error or paths is None:
        return set(), error or 'SPEC tree comparison unavailable'
    return {path.split('/')[1] for path in paths.split('\0')
            if path.startswith('SPECS/') and len(path.split('/')) >= 3}, None


def _git_text(args, git='git', timeout: float = 300):
    """Run git and capture text stdout; return (stdout, error). Never surface URLs,
    credentials, or raw stderr."""
    operation = args[2] if len(args) > 2 and args[0] == '-C' else args[0] if args else 'command'
    if operation not in ('fetch', 'rev-parse', 'merge-base', 'log', 'ls-tree', 'diff'):
        operation = 'command'
    try:
        p = subprocess.run([git, *args], capture_output=True, text=True, timeout=timeout, check=False)
        if p.returncode != 0:
            categories = (
                ('authentication', r'Authentication failed|Permission denied \(publickey\)|could not read Username'),
                ('dns', r'Could not resolve (?:host|proxy)|Could not resolve hostname'),
                ('tls', r'SSL|TLS|certificate'),
                ('connection', r'Failed to connect|Connection (?:refused|timed out)|Connection reset'),
                ('http-server', r'requested URL returned error: 5[0-9]{2}'),
                ('http', r'requested URL returned error: 4[0-9]{2}'),
            )
            category = next((name for name, pattern in categories
                             if re.search(pattern, p.stderr[:16384], re.IGNORECASE)), None)
            suffix = f' ({category})' if category else ''
            return None, f'git {operation} exited {p.returncode}{suffix}'
        return p.stdout, None
    except subprocess.TimeoutExpired:
        return None, f'git {operation} timeout'
    except OSError:
        return None, 'git executable unavailable'


def _git_bytes(args, git='git', timeout=60):
    """Run git and capture raw bytes stdout (for blob content), or None on failure."""
    deadline = time.monotonic() + timeout
    try:
        size = subprocess.run([git, *args[:-2], '-s', args[-1]], capture_output=True,
                              timeout=timeout, check=False)
        if size.returncode != 0 or not 0 <= int(size.stdout.strip()) <= _SIZE_LIMIT:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        p = subprocess.run([git, *args], capture_output=True, timeout=remaining, check=False)
        return p.stdout if p.returncode == 0 and len(p.stdout) <= _SIZE_LIMIT else None
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def fetch(repo, git='git', timeout=300, retries=2):
    """Advance the managed full clone to origin HEAD. The configured refspec moves the
    local branch; the clone is complete, so history and blobs remain local afterwards."""
    deadline = time.monotonic() + timeout
    error = 'git fetch timeout'
    for _ in range(max(1, retries + 1)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _, error = _git_text(['-C', repo, 'fetch', '--quiet', 'origin'], git, remaining)
        if error is None:
            return True, None
        # Authentication, configuration and backpressure need a later scheduled
        # attempt, not repeated requests within the same collection run.
        if not error.endswith((' (dns)', ' (connection)', ' (http-server)', ' timeout')):
            break
    return False, error


def _bucket_log(stdout, limit):
    """Pure parser: turn a `git log --name-status` stream into per-package changelogs,
    newest first, capped at `limit`. Separated from the subprocess for testability."""
    result = {}
    seen = set()
    for record in stdout.split(RS):
        if not record.strip('\n'):
            continue
        lines = record.split('\n')
        parts = lines[0].split(FS)
        if len(parts) != 5:
            continue                      # never guess on a malformed header
        commit, date, author, subject, sob = parts
        entry = {'commit': commit, 'date': date, 'author': author, 'subject': subject,
                 'signed_off_by': [s for s in sob.split(GS) if s]}
        touched = set()
        for line in lines[1:]:
            if not line.strip():
                continue
            # Renames affect both the removed directory and the new one.
            for path in line.split('\t')[1:]:
                seg = path.split('/', 2)
                if len(seg) >= 2 and seg[0] == 'SPECS':
                    touched.add(seg[1])
        for name in touched:
            bucket = result.setdefault(name, [])
            # Separate merge diffs may report one commit for several parents.
            if len(bucket) < limit and (name, commit) not in seen:
                bucket.append(entry)
                seen.add((name, commit))
    return result


def changelogs(repo, limit=20, git='git', *, since=None, names=None, revision='HEAD'):
    """Bucket one Git traversal by package; optionally restrict commits or paths.

    Bootstrap/reconciliation walks the full history once. `since` limits ordinary
    polling to new commits. `names` fills history for newly observed packages in one
    batch. History is display data; tree comparisons determine parser invalidation.
    """
    fmt = f'{RS}%H{FS}%aI{FS}%an{FS}%s{FS}%(trailers:key=Signed-off-by,valueonly,unfold,separator={GS})'
    paths = [f':(literal)SPECS/{name}' for name in names] if names is not None else ['SPECS']
    if not paths:
        return {}, None
    revisions = [f'{since}..{revision}' if since else revision]
    stdout, error = _git_text(['-C', repo, 'log', '--no-show-signature',
                              '--diff-merges=separate',
                              f'--format={fmt}', '--name-status', *revisions, '--', *paths], git)
    if error is not None or stdout is None:
        return {}, error
    return _bucket_log(stdout, limit), None


def read_spec(repo, name, git='git', *, revision='HEAD'):
    """SPEC bytes at the pinned revision, read from the bare clone (offline)."""
    listing, error = _git_text(['-C', repo, 'ls-tree', '--name-only', f'{revision}:SPECS/{name}'], git)
    if error is not None or listing is None:
        return None
    specs = sorted(f for f in listing.splitlines() if f.endswith('.spec'))
    if not specs:
        return None
    chosen = f'{name}.spec' if f'{name}.spec' in specs else specs[0]
    data = _git_bytes(['-C', repo, 'cat-file', '-p', f'{revision}:SPECS/{name}/{chosen}'], git)
    if data is None or len(data) > _SIZE_LIMIT:
        return None
    return data


def _batch_blobs(repo, oids, git):
    """Read immutable blobs; never request contents before admitting their sizes."""
    def run(mode, objects):
        return subprocess.run([git, '-C', repo, 'cat-file', mode],
                              input=b'\n'.join(objects) + b'\n', capture_output=True,
                              timeout=60, check=True).stdout

    result = {}
    try:
        sizes = {}
        for oid, header in zip(oids, run('--batch-check', oids).splitlines(), strict=True):
            fields = header.split()
            if len(fields) == 3 and fields[:2] == [oid, b'blob']:
                size = int(fields[2])
                if 0 <= size <= _SIZE_LIMIT:
                    sizes[oid] = size
        if sizes:
            stream = io.BytesIO(run('--batch', sizes))
            for oid, size in sizes.items():
                expected = oid + b' blob ' + str(size).encode() + b'\n'
                if stream.readline() != expected:
                    break
                data = stream.read(size)
                if len(data) != size or stream.read(1) != b'\n':
                    break
                result[oid] = data
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # Unconfirmed objects use the single-package reader.
    return result


def spec_contents(repo, names, catalogue, git, revision):
    # At most 16 MiB of admitted payload per Git response.
    for group in batched(names, 16):
        preferred = {name: oid.encode('ascii') for name in group
                     if (oid := catalogue.get(name))}
        contents = (_batch_blobs(repo, dict.fromkeys(preferred.values()), git)
                    if len(preferred) > 1 else {})
        for name in group:
            data = contents.get(preferred.get(name))
            yield name, data if data is not None else read_spec(repo, name, git=git, revision=revision)


def declared_checks(data):
    return sorted({m.decode() for m in re.findall(rb'^%buildsystem_([a-z0-9_-]+)_check\(', data, re.MULTILINE)})


def read_macros(repo, macro_package, git='git', *, revision='HEAD'):
    """Every macro file shipped at the pinned revision, as (provenance, bytes)
    pairs ready for native_spec's hash-checked parser. Never return a partial set."""
    if not macro_package:
        return []
    listing, error = _git_text(['-C', repo, 'ls-tree', '--name-only', f'{revision}:SPECS/{macro_package}'], git)
    if error is not None or listing is None:
        raise MacroReadError('SPEC macro directory unavailable')
    macros = []
    for filename in sorted(listing.splitlines()):
        if not filename.startswith('macros'):
            continue
        data = _git_bytes(['-C', repo, 'cat-file', '-p', f'{revision}:SPECS/{macro_package}/{filename}'], git)
        if data is None:
            raise MacroReadError('SPEC macro file unavailable')
        if len(data) > _SIZE_LIMIT:
            raise MacroReadError('SPEC macro file exceeds size limit')
        path = f'SPECS/{macro_package}/{filename}'
        provenance: dict[str, str | list[str]] = {'path': path, 'sha256': hashlib.sha256(data).hexdigest()}
        if systems := declared_checks(data):
            provenance = {**provenance, 'declares_checks': systems, 'source': f'{revision}:{path}'}
        macros.append((provenance, data))
    return macros


MACROSETS = Path(__file__).with_name('macrosets')


def provider_packages():
    return sorted(p.name for p in MACROSETS.iterdir() if p.is_dir())


def provider_macros(repo, *, revision, git):
    inputs = []
    for package in provider_packages():
        tree, error = _git_text(['-C', repo, 'rev-parse', '--verify', f'{revision}:SPECS/{package}'], git)
        if error or not tree or not re.fullmatch('[0-9a-f]{40,64}', tree.strip()):
            continue
        pinned = MACROSETS / package / tree.strip()
        files = {p.name: p.read_bytes() for p in sorted(pinned.glob('macros.*'))}
        if not files:
            continue
        origin = (pinned / 'SOURCE').read_text().strip()
        declarations = {name: declared_checks(data) for name, data in files.items()}
        systems = sorted({system for group in declarations.values() for system in group})
        for name, data in files.items():
            inputs.append(({'path': f'{package}/{tree.strip()}/{name}', 'check_systems': systems,
                            'declares_checks': declarations[name], 'source': origin,
                            'sha256': hashlib.sha256(data).hexdigest()}, data))
    return inputs


def macro_packages(spec):
    return ([spec['macro_package']] if spec.get('macro_package') else []) + spec.get('extra_macro_packages', [])


def read_local_sources(repo, package, names, git='git', *, revision='HEAD'):
    """Explicit auxiliary inputs from the same Git tree; no downloads or symlinks."""
    result = []
    for name in names:
        path = f'SPECS/{package}/{name}'
        listing, error = _git_text(['-C', repo, 'ls-tree', revision, '--', path], git)
        if error or not listing or not listing.startswith('100644 blob '):
            raise ValueError('configured local SPEC source is not a regular Git file')
        data = _git_bytes(['-C', repo, 'cat-file', '-p', revision + ':' + path], git)
        if data is None or len(data) > _SIZE_LIMIT:
            raise ValueError('configured local SPEC source unavailable or exceeds size limit')
        result.append(({'path': path, 'name': name, 'sha256': hashlib.sha256(data).hexdigest()}, data))
    return result
