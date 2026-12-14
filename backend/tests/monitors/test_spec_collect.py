# SPDX-FileCopyrightText: (C) 2026 Institute of Software, Chinese Academy of Sciences (ISCAS)
# SPDX-FileCopyrightText: (C) 2026 openRuyi Project Contributors
# SPDX-License-Identifier: MulanPSL-2.0
"""Pinned SPEC input caching and failure preservation. Fakes, no repo."""
import hashlib

import pytest

from tracker import collector, state
from tracker.monitors.source import git as spec_git, rpm as native_spec


@pytest.fixture
def config():
    return {'spec': {'repo': '/r', 'macro_package': None,
                     'changelog_limit': 20, 'fetch_timeout_seconds': 300}}


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    monkeypatch.setattr(spec_git, 'read_spec', lambda repo, name, git='git', **kwargs: b'spec-' + name.encode())
    monkeypatch.setattr(spec_git, 'read_macros', lambda repo, pkg, git='git', **kwargs: [])


def cl(commit, subject='s'):
    return {'commit': commit, 'date': '2026-01-01T00:00:00+00:00', 'author': 'A',
            'subject': subject, 'signed_off_by': []}


def test_first_run_parses_all(config):
    logs = {'bash': [cl('cB')], 'gcc': [cl('cG')]}
    calls = []
    def describe(spec, macros=()):
        calls.append(spec); return {'metadata': {'name': spec.decode()}, 'metadata_error': None}
    specs = collector.refresh_specs(config, {}, ['bash', 'gcc'], logs, 'now', describe)
    assert sorted(calls) == [b'spec-bash', b'spec-gcc']
    assert specs['bash']['head'] == 'cB' and specs['gcc']['head'] == 'cG'


def test_unchanged_head_skips_parse_but_refreshes_changelog(config):
    logs = {'bash': [cl('cB2', 'newer'), cl('cB1')]}
    calls = []
    def describe(spec, macros=()):
        calls.append(spec); return {'metadata': {'name': 'x'}, 'metadata_error': None}
    old = collector.refresh_specs(config, {}, ['bash'], {'bash': [cl('cB2')]}, 'before', describe)
    calls.clear()
    specs = collector.refresh_specs(config, old, ['bash'], logs, 'now', describe)
    assert calls == []
    assert specs['bash']['metadata'] == old['bash']['metadata']
    assert len(specs['bash']['changelog']) == 2


def test_changed_head_reparses(config):
    logs = {'bash': [cl('cB2', 'bump')]}
    calls = []
    def describe(spec, macros=()):
        calls.append(spec); return {'metadata': {'name': 'bash', 'version': '9'}, 'metadata_error': None}
    old = {'bash': {'head': 'cB1', 'metadata': {'name': 'bash'}, 'changelog': [], 'error': None}}
    specs = collector.refresh_specs(config, old, ['bash'], logs, 'now', describe)
    assert calls == [b'spec-bash'] and specs['bash']['metadata']['version'] == '9'
    assert specs['bash']['head'] == 'cB2'


def test_prior_error_retried_even_if_head_unchanged(config):
    logs = {'bash': [cl('cB')]}
    calls = []
    def describe(spec, macros=()):
        calls.append(spec); return {'metadata': {'name': 'bash'}, 'metadata_error': None}
    old = {'bash': {'head': 'cB', 'metadata': None, 'error': 'prior failure'}}
    specs = collector.refresh_specs(config, old, ['bash'], logs, 'now', describe)
    assert calls == [b'spec-bash'] and specs['bash']['error'] is None


def test_parse_failure_keeps_changelog_and_marks(config):
    logs = {'bad': [cl('c9', 'x')]}
    describe = lambda spec, macros=(): {'metadata': None, 'metadata_error': 'cannot parse'}
    specs = collector.refresh_specs(config, {}, ['bad'], logs, 'now', describe)
    assert specs['bad']['head'] == 'c9'
    assert specs['bad']['changelog'][0]['commit'] == 'c9'
    assert specs['bad']['error'] == 'cannot parse'
    assert 'fetched_at' not in specs['bad']


def test_package_without_history_has_none_head(config):
    describe = lambda spec, macros=(): {'metadata': {'name': 'x'}, 'metadata_error': None}
    specs = collector.refresh_specs(config, {}, ['nohist'], {}, 'now', describe)
    assert specs['nohist']['head'] is None


def test_disabled_source_returns_unchanged():
    cfg = {'spec': {'repo': None, 'macro_package': None, 'changelog_limit': 20, 'fetch_timeout_seconds': 300}}
    old = {'bash': {'head': 'c'}}
    assert collector.refresh_specs(cfg, old, ['bash'], {}, 'now') is old


def test_configured_inputs_are_loaded_without_package_specific_code(config, monkeypatch):
    config['spec'].update(macro_package='base', extra_macro_packages=['extra'], local_sources={'bash': ['series']})
    macro = ({'path': 'extra/macros', 'sha256': hashlib.sha256(b'macro').hexdigest()}, b'macro')
    source = ({'path': 'bash/series', 'name': 'series', 'sha256': 'fixture'}, b'include')
    seen = []
    monkeypatch.setattr(spec_git, 'read_macros', lambda repo, package, git, **kwargs: [macro] if package == 'extra' else [])
    monkeypatch.setattr(spec_git, 'read_local_sources', lambda *args, **kwargs: [source])
    def describe(data, macros=(), local_sources=()):
        seen.append((data, macros, local_sources))
        return {'metadata': {'version': '1'}, 'metadata_error': None}
    collector.refresh_specs(config, {}, ['bash', 'gcc'], {}, 'now', describe)
    assert seen == [(b'spec-bash', [macro], [source]), (b'spec-gcc', [macro], ())]


def test_missing_configured_source_fails_only_its_package(config, monkeypatch):
    config['spec']['local_sources'] = {'bash': ['series']}
    def missing(*args, **kwargs):
        raise ValueError('missing')
    monkeypatch.setattr(spec_git, 'read_local_sources', missing)
    result = collector.refresh_specs(config, {}, ['bash', 'gcc'], {}, 'now',
        lambda data, macros: {'metadata': {'version': '1'}, 'metadata_error': None})
    assert result['bash']['metadata'] is None and result['bash']['error']
    assert result['gcc']['metadata']['version'] == '1' and result['gcc']['error'] is None


@pytest.mark.parametrize('context', [None, {}, {'resolver': -1, 'additional_macros': []},
    {'resolver': native_spec.RESOLVER, 'additional_macros': [{'sha256': 'old'}]}])
def test_parser_or_macro_change_invalidates_same_head(config, context):
    calls = []
    provenance = {'context': {'resolver': native_spec.RESOLVER, 'additional_macros': []}}
    def describe(spec, macros=()):
        calls.append(spec)
        return {'metadata': {'name': 'bash'}, 'metadata_error': None, 'native_query': provenance}
    old = {'bash': {'head': 'same', 'metadata': {'name': 'bash'}, 'error': None}}
    if context is not None:
        old['bash']['native_query'] = {'context': context}
    result = collector.refresh_specs(config, old, ['bash'], {'bash': [cl('same')]}, 'now', describe)
    assert calls == [b'spec-bash']
    assert result['bash']['native_query'] == provenance


def test_spec_phase_publishes_interval_without_rewriting_other_freshness(config):
    config['spec']['interval_seconds'] = 7200
    old = state.empty()
    old.update(obs_stale_after_seconds=300, stale_after_seconds=86400)
    merged = collector.merge_specs(config, old, {}, None, 'now')
    assert merged['spec_interval_seconds'] == 7200
    assert merged['obs_stale_after_seconds'] == 300
    assert merged['stale_after_seconds'] == 86400


@pytest.mark.parametrize('failure', ['SPEC macro directory unavailable',
                                   'SPEC macro file unavailable',
                                   'SPEC macro file exceeds size limit'])
def test_macro_failure_retains_prior_evidence_and_success_times(config, tmp_path, monkeypatch, failure):
    config['spec']['macro_package'] = 'package'
    config['collector'] = {}
    old = state.empty()
    old['sources']['bash'] = {'version': '1.0'}
    old['specs']['bash'] = state.success({}, {
        'head': 'old-head', 'metadata': {'version': '1.0'}, 'changelog': [cl('old-head')]}, 'old-time')
    old['components']['spec_git'] = state.success({}, {'head': 'old-head'}, 'old-time')
    db = tmp_path / 'snapshot.db'
    state.commit(db, old, previous=state.read_cached(db))
    monkeypatch.setattr(spec_git, 'fetch', lambda *_a, **_kw: (True, None))
    monkeypatch.setattr(spec_git, 'head', lambda *_a, **_kw: ('new-head', None))
    monkeypatch.setattr(spec_git, 'spec_catalogue', lambda *_a, **_kw: ({'bash': None}, None))
    monkeypatch.setattr(spec_git, 'changelogs', lambda *_a, **_kw: ({'bash': [cl('new-head')]}, None))
    def broken_macros(*_a, **_kw):
        raise spec_git.MacroReadError(failure)
    monkeypatch.setattr(spec_git, 'read_macros', broken_macros)
    monkeypatch.setattr(spec_git, 'read_spec', lambda *_a, **_kw: pytest.fail('incomplete parser environment'))
    actual = collector.check_specs(config, db,
                                   lambda *_a, **_kw: pytest.fail('worker must not run with incomplete macros'))
    assert actual['specs'] == old['specs']
    component = actual['components']['spec_git']
    assert component['error'] == failure
    assert component['head'] == 'old-head'
    assert component['fetched_at'] == 'old-time'
    assert component['attempted_at'] != 'old-time'
    assert actual['sources'] == old['sources']


def test_macro_failure_precedes_individual_spec_processing(config, monkeypatch):
    config['spec']['macro_package'] = 'package'
    def broken_macros(*_a, **_kw):
        raise spec_git.MacroReadError('SPEC macro file unavailable')
    monkeypatch.setattr(spec_git, 'read_macros', broken_macros)
    monkeypatch.setattr(spec_git, 'read_spec', lambda *_a, **_kw: pytest.fail('no partial parser input'))
    with pytest.raises(spec_git.MacroReadError):
        collector.refresh_specs(config, {}, ['bash'], {}, 'now',
                                lambda *_a, **_kw: pytest.fail('worker must not run'))


def test_macro_admission_failure_retains_the_entire_batch(config, tmp_path, monkeypatch):
    config['collector'] = {}
    config['spec']['macro_package'] = 'base'
    old = state.empty()
    old['specs'] = {'bash': state.success({}, {'metadata': {'version': '1'}}, 'old-time')}
    old['components']['spec_git'] = state.success({}, {'head': 'old-head'}, 'old-time')
    db = tmp_path / 'snapshot.db'
    state.commit(db, old, previous=state.read_cached(db))
    monkeypatch.setattr(spec_git, 'fetch', lambda *a, **k: (True, None))
    monkeypatch.setattr(spec_git, 'head', lambda *a, **k: ('new-head', None))
    monkeypatch.setattr(spec_git, 'spec_catalogue', lambda *a, **k: ({'bash': None, 'gcc': None}, None))
    monkeypatch.setattr(spec_git, 'changelogs', lambda *a, **k: ({}, None))
    data = b'%fixture 1\n'
    macro = ({'sha256': hashlib.sha256(data).hexdigest()}, data)
    monkeypatch.setattr(spec_git, 'read_macros', lambda *a, **k: [macro] * (native_spec.MACRO_FILE_LIMIT + 1))
    actual = collector.check_specs(config, db, lambda *a, **k: pytest.fail('invalid shared inputs'))
    assert actual['specs'] == old['specs']
    assert actual['components']['spec_git']['fetched_at'] == 'old-time'
    assert actual['components']['spec_git']['head'] == 'old-head'
    assert actual['components']['spec_git']['error'] == 'too many native macro files'


def test_failed_parse_retains_success_provenance_until_recovery(config):
    previous = state.success({}, {'head': 'old-head', 'changelog': [cl('old-head')],
        'metadata': {'version': '1'}, 'native_query': {'spec_sha256': 'old-hash'}}, 'old-time')
    failed = collector.refresh_specs(config, {'bash': previous}, ['bash'], {'bash': [cl('new-head')]},
        'failed-time', lambda *a, **k: {'metadata': None, 'metadata_error': 'native SPEC parse failed'})['bash']
    attempt = failed['parse_attempt']
    assert attempt['fingerprint'] and attempt['failures'] == 1
    assert attempt['attempted_at'] == 'failed-time'
    assert {key: value for key, value in failed.items() if key != 'parse_attempt'} == {
        **previous, 'attempted_at': 'failed-time',
                      'error': 'native SPEC parse failed'}
    recovered = collector.refresh_specs(config, {'bash': failed}, ['bash'], {'bash': [cl('new-head')]},
        'recovered-time', lambda *a, **k: {'metadata': {'version': '2'}, 'metadata_error': None})['bash']
    assert recovered['head'] == 'new-head' and recovered['metadata']['version'] == '2'
    assert recovered['fetched_at'] == 'recovered-time' and recovered['error'] is None


def test_parser_programming_error_is_not_mislabeled_as_local_input(config):
    def broken(*a, **k):
        raise ValueError('unexpected parser state')
    with pytest.raises(ValueError, match='unexpected parser state'):
        collector.refresh_specs(config, {}, ['bash'], {}, 'now', broken)


def test_package_input_error_keeps_its_safe_reason(config):
    def oversized(*a, **k):
        raise native_spec.SpecInputError('SPEC exceeds size limit')
    result = collector.refresh_specs(config, {}, ['bash'], {}, 'now', oversized)
    assert result['bash']['error'] == 'SPEC exceeds size limit'
