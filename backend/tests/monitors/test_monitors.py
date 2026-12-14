from tests.helpers.query import query_url
from copy import deepcopy
from datetime import date, datetime, timezone
import types

import pytest

from tracker import state
from tracker.monitors import eol as monitor_eol, model as monitor_model, registry as monitor_registry, runner as monitor
from tracker.monitors.security import monitor as monitor_security


class FixtureIO:
    today = date(2026, 9, 20)

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def for_hosts(self, hosts, *, max_age=None):
        return self

    def json(self, method, url, body=None):
        self.calls.append((method, url, body))
        for key, response in self.responses.items():
            if key in url:
                if isinstance(response, Exception):
                    raise response
                return deepcopy(response)
        raise AssertionError(url)


def test_eol_current_cycle_not_active_support():
    io = FixtureIO({'endoflife': {'result': {'releases': [
        {'name': '3.6', 'isEol': False, 'isMaintained': False, 'eolFrom': '2027-01-01'},
        {'name': '1.0', 'isEol': True, 'eolFrom': '2020-01-01'}]}}})
    settings = {'product': 'fixture', 'cycle_parts': 2}
    assert monitor_eol.check({'version': '3.6.3'}, settings, io)['findings'] == []
    result = monitor_eol.check({'version': '1.0.9'}, settings, io)
    assert result['findings'][0]['label'] == 'EOL'
    assert monitor_eol.check({'version': '9.9.1'}, settings, io)['status'] == 'unsupported'
    assert monitor_eol.check({'version': 'git123'}, settings, io)['status'] == 'unsupported'


def test_security_identity_is_not_guessed(config, snapshot):
    config['native']['python-foo'] = {'source': 'regex', 'url': 'https://example.org'}
    assert monitor_security.inputs({'identity': config['native']['python-foo']}, None) is None
    config['native']['python-foo'] = {'source': 'pypi', 'pypi': 'actual-name'}
    assert monitor_security.inputs({'identity': config['native']['python-foo']}, None) == {'ecosystem': 'PyPI', 'name': 'actual-name'}


def test_security_alias_dedup_and_attributed_kev_epss():
    item = {"id": "GHSA-fixture", "aliases": ["CVE-2026-12345"], "affected": []}
    io = FixtureIO(
        {
            "/v1/query": {
                "vulns": [
                    item,
                    {**item, "id": "CVE-2026-12345"},
                    {"id": "withdrawn", "affected": [], "withdrawn": "2026-01-01"},
                ]
            },
            "cisa.gov": {"vulnerabilities": [{"cveID": "CVE-2026-12345"}]},
            "first.org": {"data": [{"cve": "CVE-2026-12345", "epss": "0.92", "date": "2026-09-20"}]},
        }
    )
    result = monitor_security.check({"version": "1.0"}, {"ecosystem": "PyPI", "name": "fixture"}, io)
    assert result["status"] == "ok" and len(result["findings"]) == 1
    f = result["findings"][0]
    assert f["label"] == "Advisory" and f["tags"] == ["KEV"]
    facts = {fact["key"]: fact["value"] for fact in f["facts"]}
    assert facts["EPSS probability · CVE-2026-12345"] == 0.92
    assert facts["EPSS model date · CVE-2026-12345"] == "2026-09-20"
    assert facts["Query version"] == "1.0"
    assert not {"severity", "resolution", "detail"} & f.keys()
    assert f["evidence_url"].endswith("CVE-2026-12345")
    assert monitor_model.summarize([{**f, "stale": False}])[1]["label"] == "KEV"


def test_enrichment_failure_keeps_security_candidate():
    io = FixtureIO({'/v1/query': {'vulns': [{'id': 'CVE-2026-12345', 'affected': []}]},
                    'cisa.gov': ValueError('offline'), 'first.org': ValueError('offline')})
    result = monitor_security.check({'version': '1.0'}, {'ecosystem': 'PyPI', 'name': 'fixture'}, io)
    assert result['status'] == 'partial' and len(result['findings']) == 1
    assert result['findings'][0]['tags'] == []


def test_error_retains_only_matching_inputs(config, snapshot, monkeypatch):
    config["packages"]["binutils"] = {"monitors": {"eol": {"product": "fixture", "cycle_parts": 1}}}
    proposed = monitor.plan(config, snapshot, "binutils", "eol")
    previous = {
        **proposed,
        "checked_at": state.utcnow(),
        "findings": [monitor_model.finding("test", "EOL", "Test", [], "https://example.org/")],
    }
    out = monitor.execute("eol", proposed, FixtureIO({"endoflife": ValueError("offline")}), previous)
    assert out["status"] == "error" and out["findings"] == previous["findings"]
    assert out["checked_at"] == previous["checked_at"]
    out = monitor.execute(
        "eol", {**proposed, "fingerprint": "different"}, FixtureIO({"endoflife": ValueError()}), previous
    )
    assert out["findings"] == [] and out["checked_at"] is None


def test_new_monitor_uses_existing_runner_projection_and_api(config, snapshot, monkeypatch, tmp_path):
    # Actual third adapter registration, not a mock frontend branch. A new label
    # must flow through the unchanged generic storage/projection/API/filter path.
    fixture = types.SimpleNamespace(
        VERSION=1,
        HOSTS={"example.org"},
        inputs=lambda package, configured: {"identity": package["name"]},
        check=lambda subject, inputs, io: {
            "status": "ok",
            "note": "fixture",
            "findings": [monitor_model.finding("one", "NewSignal", "New observation", [], "https://example.org/")],
        },
    )
    monkeypatch.setitem(monitor_registry.REGISTRY, "newsignal", fixture)
    config["monitors"] = {"enabled": ["newsignal"]}
    fact = monitor.check(config, snapshot, "binutils", "newsignal", FixtureIO({}))
    assert fact["status"] == "ok"
    snapshot["monitors"] = {"binutils": {"newsignal": fact}}
    snapshot["monitor_catalog"] = {"newsignal": {"title": "New signal"}}
    from tracker.api import create_app
    from tests.conftest import ProjectedClient

    db = tmp_path / "state.db"
    state.commit(db, snapshot, previous=state.read_cached(db))
    client = ProjectedClient(create_app(db))
    response = client.get(query_url('/api/v2/packages', {'maintenance': 'NewSignal'}))
    assert response.status_code == 200
    out = response.json()
    assert out["total"] == 1 and out["items"][0]["name"] == "binutils"
    expected = {'NewSignal': {'binutils'}, 'Outdated': {'binutils', 'foo4'},
                'Untracked': {'unknown', 'untracked'}}
    assert {k: v for k, v in out['maintenance_labels'].items() if v} == {
        label: len(names) for label, names in expected.items()}
    for label, names in expected.items():
        response = client.get(query_url('/api/v2/packages', {'maintenance': label}))
        assert response.status_code == 200
        alternative = response.json()
        assert alternative['total'] == out['maintenance_labels'][label]
        assert {row['name'] for row in alternative['items']} == names
    response = client.get('/api/v2/packages/binutils')
    assert response.status_code == 200
    detail = response.json()
    assert detail["monitors"]["newsignal"]["data"]["findings"][0]["title"] == "New observation"


def test_upgrade_monitor_never_runs_without_upgrade(config, snapshot, monkeypatch):
    fixture = types.SimpleNamespace(
        VERSION=1,
        SCOPE="upgrade",
        HOSTS={"example.org"},
        inputs=lambda package, configured: {"identity": package["name"]},
        check=lambda *args: pytest.fail("not an upgrade"),
    )
    monkeypatch.setitem(monitor_registry.REGISTRY, "license", fixture)
    monkeypatch.setattr(state, "compare", lambda *args: "current")
    fact = monitor.check(config, snapshot, "binutils", "license", FixtureIO({}))
    assert fact["status"] == "not_applicable"
    monkeypatch.setattr(state, "compare", lambda *args: "outdated")
    fixture.check = lambda s, p, io: {
        "status": "ok",
        "note": "fixture",
        "findings": [
            monitor_model.finding(
                "license",
                "LicenseDiff",
                "License changed",
                [],
                "https://example.org/",
                scope="upgrade",
                target_version=s["target_version"],
            )
        ],
    }
    fact = monitor.check(config, snapshot, "binutils", "license", FixtureIO({}))
    snapshot["monitors"] = {"binutils": {"license": fact}}
    now = datetime.now(timezone.utc)
    assert monitor_model.project(snapshot, "binutils", now)["summary"][0]["label"] == "LicenseDiff"
    snapshot['tracks']['binutils']['error'] = 'timeout'
    assert monitor_model.project(snapshot, "binutils", now)["summary"] == [
        {'label': 'LicenseDiff', 'count': 1, 'stale': True}]
    snapshot['tracks']['binutils']['error'] = None
    snapshot['tracks']['binutils']['version'] = '3.11.0'
    assert monitor_model.project(snapshot, "binutils", now)["summary"] == []


def test_source_patch_revision_invalidates_finding(config, snapshot):
    config["packages"]["binutils"] = {"monitors": {"eol": {"product": "fixture", "cycle_parts": 1}}}
    proposed = monitor.plan(config, snapshot, "binutils", "eol")
    proposed.update(
        status="ok",
        checked_at=state.utcnow(),
        findings=[monitor_model.finding("id", "EOL", "EOL", [], "https://example.org/")],
    )
    snapshot["monitors"] = {"binutils": {"eol": proposed}}
    snapshot["sources"]["binutils"]["srcmd5"] = "patch-changed"
    assert monitor_model.project(snapshot, "binutils", datetime.now(timezone.utc))["findings"] == []


def test_monitor_contract_rejects_unsafe_and_redundant_identifiers():
    with pytest.raises(ValueError):
        monitor_model.finding("id", "two words", "x", [], "https://example.org/")
    with pytest.raises(ValueError):
        monitor_model.finding("id", "Signal", "x", [], "javascript:alert(1)")
    with pytest.raises(ValueError):
        monitor_model.finding("id", "Signal", "x", [], "https://example.org/", scope="upgrade")


def test_buildsystem_configuration_not_frontend_categories(snapshot, tmp_path):
    from tests.conftest import ProjectedClient
    from tracker.api import create_app
    snapshot['specs']['binutils'] = {'metadata': {'name': 'binutils', 'buildsystem': 'new-buildsystem'}}
    snapshot['specs']['foo3'] = {'metadata': {'name': 'foo3', 'buildsystem': None}}
    snapshot['presentation'] = {'buildsystems': {'new-buildsystem': {'background': '#123456', 'foreground': '#ffffff'}}}
    db = tmp_path/'state.db';state.commit(db, snapshot, previous=state.read_cached(db));client = ProjectedClient(create_app(db))
    result = client.get(query_url('/api/v2/packages', {'buildsystem': 'new-buildsystem'})).json()
    assert result['total'] == 1 and result['items'][0]['monitors']['source']['data']['buildsystem'] == 'new-buildsystem'
    assert result['presentation'] == {'buildsystems': {
        name: {**style, 'icon': None} for name, style in snapshot['presentation']['buildsystems'].items()}}
    missing = client.get(query_url('/api/v2/packages', {'buildsystem': '_not_detected'})).json()
    assert missing['total'] == 4
    assert missing['buildsystems']['_not_detected'] == 4
    assert {p['monitors']['source']['data']['buildsystem_status'] for p in missing['items']} == {'not_declared', 'unknown'}


def test_monitor_phase_cannot_overwrite_other_observations(snapshot):
    with pytest.raises(ValueError): state.merge(snapshot, 'monitors', {'tracks': {}})
    with pytest.raises(ValueError): state.merge(snapshot, 'monitors', {}, {'spec_git': {}})
    new = state.merge(snapshot, 'monitors', {'monitors': {'x': {}}})
    assert new['tracks'] == snapshot['tracks'] and new['specs'] == snapshot['specs']


def test_real_license_adapter_compares_same_pair_and_requires_spdx():
    from tracker.monitors import license as monitor_license
    subject = {'version': '1.0', 'target_version': '2.0'}
    io = FixtureIO({'/1.0/': {'info': {'name': 'fixture', 'version': '1.0', 'license_expression': 'MIT'}},
                    '/2.0/': {'info': {'name': 'fixture', 'version': '2.0', 'license_expression': 'Apache-2.0'}}})
    result = monitor_license.check(subject, {'pypi': 'fixture'}, io)
    assert result['findings'][0]['label'] == 'LicenseDiff'
    assert result['findings'][0]['target_version'] == '2.0'
    io.responses['/2.0/']['info']['license_expression'] = 'mit'
    assert monitor_license.check(subject, {'pypi': 'fixture'}, io)['findings'] == []
    io.responses['/2.0/']['info'] = {'name': 'fixture', 'version': '2.0', 'license': 'MIT'}
    assert monitor_license.check(subject, {'pypi': 'fixture'}, io)['status'] == 'ok'
    io.responses['/2.0/']['info']['license'] = 'See COPYING for license terms'
    assert monitor_license.check(subject, {'pypi': 'fixture'}, io)['status'] == 'unsupported'


def test_maintenance_tags_follow_same_single_word_contract():
    with pytest.raises(ValueError):
        monitor_model.finding("test", "Review", "Review", [], "https://example.org/", tags=["two words"])


def test_io_host_boundary_and_shared_cache(tmp_path):
    import httpx
    from tracker.providers.client import IO
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={'ok': True})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        owner = IO(tmp_path, client=client)
        io = owner.for_hosts({'example.org'})
        assert io.json('GET', 'https://example.org/fact') == {'ok': True}
        assert io.json('GET', 'https://example.org/fact') == {'ok': True}
        assert len(calls) == 1
        for url in ['http://example.org/fact', 'https://elsewhere.org/fact', 'https://user@example.org/fact', 'https://example.org:444/fact']:
            with pytest.raises(ValueError): io.json('GET', url)
        second = IO(tmp_path, client=client).for_hosts({'example.org'})
        assert second.json('GET', 'https://example.org/fact') == {'ok': True}
        assert len(calls) == 1


def test_monitor_batch_fairness_and_partial_publication(config, snapshot, monkeypatch, tmp_path):
    from collections import Counter
    calls, published = [], []
    for provider in ('first', 'second'):
        def check(subject, inputs, io, provider=provider):
            calls.append(provider)
            return {'status': 'ok', 'findings': [], 'note': 'fixture'}
        monkeypatch.setitem(monitor_registry.REGISTRY, provider, types.SimpleNamespace(
            VERSION=1, HOSTS=set(), inputs=lambda package, configured: {}, check=check))
    config.update(monitors={'enabled':['first','second'], 'batch_size':2, 'workers':1}, config_digest='fixture', nv_digest='fixture')
    monkeypatch.setattr(monitor.cfg, 'require_unchanged', lambda config, path: None)
    db = tmp_path/'state.db';state.commit(db, snapshot, previous=state.read_cached(db))
    commit = state.commit_monitors
    def capture(path, fields, **kwargs):
        result = commit(path, fields, **kwargs)
        published.append(state.read(path))
        return result
    monkeypatch.setattr(state, 'commit_monitors', capture)
    result = monitor.collect(config, 'unused', db, io=FixtureIO({}))
    assert Counter(calls) == {'first': 1, 'second': 1}
    assert len(published) >= 3
    assert any(f['status'] == 'pending' for ps in published[0]['monitors'].values() for f in ps.values())
    assert sum(f['status'] == 'ok' for ps in result['monitors'].values() for f in ps.values()) == 2
    assert result['sources'] == snapshot['sources'] and result['tracks'] == snapshot['tracks']


def test_monitor_proxy_is_operator_scoped(monkeypatch):
    from tracker.providers import client as monitor_io
    calls = []
    monkeypatch.setenv('TRACKER_MONITOR_PROXY', 'http://127.0.0.1:7890')
    monkeypatch.setattr(monitor_io.httpx, 'Client', lambda **kwargs: calls.append(kwargs) or types.SimpleNamespace(close=lambda: None))
    owner = monitor_io.IO()
    with owner.connection():
        pass
    owner.close()
    assert len(calls) == 1
    options = calls[0]
    assert options['proxy'] == 'http://127.0.0.1:7890'


@pytest.mark.parametrize('entry,expected', [
    ({'source':'regex','url':'https://index.crates.io/se/rd/serde'}, {'ecosystem':'crates.io','name':'serde'}),
    ({'source':'regex','url':'https://index.crates.io/3/s/syn'}, {'ecosystem':'crates.io','name':'syn'}),
    ({'source':'regex','url':'https://index.crates.io/wrong/serde'}, None),
    ({'source':'jq','url':'https://proxy.golang.com.cn/github.com/!burnt!sushi/toml/@latest'}, {'ecosystem':'Go','name':'github.com/BurntSushi/toml'}),
    ({'source':'jq','url':'https://example.org/github.com/name/project/@latest'}, None),
    ({'source':'github','github':'name/project'}, None),
])
def test_native_registry_identity_without_package_name_guess(entry, expected):
    from tracker.identity import from_native
    assert from_native(entry) == expected
    assert monitor_security.inputs({'identity':entry}, None) == expected


def test_security_snapshot_version_is_not_silently_coerced():
    assert monitor_security.osv({'version':'0.0.0^git20260920'}, {'ecosystem':'Go','name':'example.org/module'}, FixtureIO({})) is None


def test_facets_follow_search_other_filter_and_view_not_pagination(snapshot, tmp_path):
    from tracker.api import create_app
    from tests.conftest import ProjectedClient

    snapshot["monitor_catalog"] = {"fixture": {"title": "Fixture"}}
    for name, buildsystem, labels in [
        ("binutils", "cmake", ["EOL"]),
        ("foo3", "cmake", ["Advisory"]),
        ("foo4", "meson", ["EOL", "Advisory"]),
    ]:
        snapshot["specs"][name] = state.success({}, {"head": "spec-" + name, "metadata": {"name": name, "buildsystem": buildsystem, "version": snapshot["sources"][name]["version"]}}, state.utcnow())
        snapshot.setdefault("monitors", {})[name] = {
            "fixture": {
                "subject": monitor_model.subject(snapshot, name),
                "scope": "current",
                "status": "ok",
                "checked_at": state.utcnow(),
                "findings": [
                    monitor_model.finding(label, label, label, [], "https://example.org/") for label in labels
                ],
            }
        }
    db = tmp_path / "state.db"
    state.commit(db, snapshot, previous=state.read_cached(db))
    client = ProjectedClient(create_app(db))
    def listing(filters, **parameters):
        response = client.get(query_url('/api/v2/packages', filters, **parameters))
        assert response.status_code == 200
        return response.json()

    filters = {'maintenance': 'EOL', 'buildsystem': 'cmake'}
    out = listing(filters, per_page='1', page='2')
    assert out["total"] == 1 and out["items"][0]["name"] == "binutils"
    assert {k: v for k, v in out['maintenance_labels'].items() if v} == {'EOL': 1, 'Outdated': 1, 'Advisory': 1}
    assert out['buildsystems']['cmake'] == out['buildsystems']['meson'] == 1
    assert out["counts"]["all"] == out["counts"]["updates"] == 1 and out["counts"]["problems"] == 0
    assert {row['name'] for row in listing({**filters, 'maintenance': 'Advisory'})['items']} == {'foo3'}
    assert {row['name'] for row in listing({**filters, 'buildsystem': 'meson'})['items']} == {'foo4'}
    union = {**filters, 'buildsystem': ['cmake', 'meson']}
    first, second = (listing(union, per_page='1', page=str(page)) for page in (1, 2))
    assert first['total'] == second['total'] == 2
    assert [row['name'] for row in first['items'] + second['items']] == ['binutils', 'foo4']
    for key in ('maintenance_labels', 'buildsystems', 'counts'):
        assert first[key] == second[key]
    out = listing({'buildsystem': 'cmake', 'view': 'updates'})
    assert {k: v for k, v in out["maintenance_labels"].items() if v} == {"EOL": 1, "Outdated": 1}
    assert out["counts"]["all"] == out["total"] == 1
    out = listing(filters, q='foo')
    assert out["total"] == 0
    assert {k: v for k, v in out['maintenance_labels'].items() if v} == {'Advisory': 1}
    assert {k: v for k, v in out['buildsystems'].items() if v} == {'meson': 1}
    assert [row['name'] for row in listing({**filters, 'maintenance': 'Advisory'}, q='foo')['items']] == ['foo3']
    assert [row['name'] for row in listing({**filters, 'buildsystem': 'meson'}, q='foo')['items']] == ['foo4']
    assert all(v == 0 for v in out["counts"].values())


def security_result(aliases=(), kev=None, epss=None, affected=()):
    io = FixtureIO(
        {
            "/v1/query": {"vulns": [{"id": "GHSA-fixture", "aliases": list(aliases), "affected": list(affected)}]},
            "cisa.gov": kev if kev is not None else {"vulnerabilities": []},
            "first.org": epss if epss is not None else {"data": []},
        }
    )
    result = monitor_security.check({"version": "1.2.3"}, {"ecosystem": "PyPI", "name": "fixture"}, io)
    return result, io


def test_security_enrichment_absence_is_not_negative():
    result, io = security_result()
    facts = {f["key"]: f for f in result["findings"][0]["facts"]}
    assert facts["KEV (no CVE alias)"]["status"] == "not_applicable"
    assert len(io.calls) == 1
    result, _ = security_result(["CVE-2026-12345"], kev=ValueError("offline"))
    facts = {f["key"]: f for f in result["findings"][0]["facts"]}
    assert facts["KEV · CVE-2026-12345"]["status"] == "unavailable"
    assert facts["KEV · CVE-2026-12345"]["value"] is None
    assert facts["EPSS · CVE-2026-12345"]["status"] == "unavailable"
    result, _ = security_result(["CVE-2026-12345"])
    facts = {f["key"]: f for f in result["findings"][0]["facts"]}
    assert facts["KEV · CVE-2026-12345"]["status"] == "observed"
    assert facts["KEV · CVE-2026-12345"]["value"] is False


def test_osv_fixed_events_are_scoped_to_query_identity():
    def affected(name, ecosystem, fixed):
        return {
            "package": {"name": name, "ecosystem": ecosystem},
            "ranges": [{"events": [{"introduced": "0"}, {"fixed": fixed}]}],
        }

    result, _ = security_result(
        affected=[
            affected("fixture", "PyPI", "1.3"),
            affected("other", "PyPI", "9.0"),
            affected("fixture", "npm", "8.0"),
        ]
    )
    facts = {f["key"]: f for f in result["findings"][0]["facts"]}
    assert facts["Fixed events"]["value"] == ["1.3"]
    assert facts["Fixed events"]["source"] == "OSV"
    assert facts["Query version"]["value"] == "1.2.3"
    assert facts["Query name"]["value"] == "fixture"


def test_invalid_saved_schema_is_preserved_but_not_presented(snapshot):
    invalid = monitor_model.finding("fixture", "Advisory", "Fixture", [], "https://example.org/")
    invalid["facts"] = "not a fact list"
    snapshot["monitors"] = {
        "binutils": {
            "security": {
                "subject": monitor_model.subject(snapshot, "binutils"),
                "status": "ok",
                "checked_at": state.utcnow(),
                "findings": [invalid],
            }
        }
    }
    before = deepcopy(snapshot)
    out = monitor_model.project(snapshot, "binutils", datetime.now(timezone.utc))
    assert out["findings"] == []
    assert out["checks"][0]["status"] == "schema_changed"
    assert snapshot == before


def test_nvd_findings_do_not_claim_osv_query_or_fixed_events(monkeypatch):
    from tracker.monitors.security import nvd

    monkeypatch.setattr(
        nvd, "read", lambda subject, settings, io: [{"id": "CVE-2026-12345", "aliases": [], "affected": [], "cpe_matches": []}]
    )
    io = FixtureIO({"cisa.gov": {"vulnerabilities": []}, "first.org": {"data": []}})
    out = monitor_security.check({"version": "5.3"}, {"vendor": "gnu", "product": "bash"}, io)
    facts = out["findings"][0]["facts"]
    assert next(f for f in facts if f["key"] == "Query product")["value"] == "bash"
    assert next(f for f in facts if f["key"] == "Returned advisory")["source"] == "NVD"
    assert all(f["key"] != "Fixed events" and f["source"] != "OSV" for f in facts)


def test_unchanged_evidence_preserves_revision_and_changed_time(monkeypatch):
    facts = [monitor_model.evidence('Aliases', ['B', 'A'], 'fixture', 'https://example.org/'),
             monitor_model.evidence('KEV', False, 'fixture', 'https://example.org/')]
    item = monitor_model.finding('id', 'Advisory', 'id', facts, 'https://example.org/')
    adapter = types.SimpleNamespace(HOSTS=set(), check=lambda *args: {
        'status': 'ok', 'findings': [deepcopy(item)], 'note': 'fixture'})
    monkeypatch.setitem(monitor_registry.REGISTRY, 'fixture', adapter)
    times = iter(['2026-09-20T00:00:00+00:00', '2026-09-20T00:30:00+00:00', '2026-09-20T01:00:00+00:00'])
    monkeypatch.setattr(state, 'utcnow', lambda: next(times))
    proposed = {'status': 'pending', 'subject': {'version': '1'}, 'inputs': {}, 'scope': 'current', 'fingerprint': 'same'}
    first = monitor.execute('fixture', proposed, FixtureIO({}))
    item['facts'].reverse()
    item['facts'][1]['value'].reverse()
    second = monitor.execute('fixture', proposed, FixtureIO({}), first)
    assert second['checked_at'] != first['checked_at']
    assert second['changed_at'] == first['changed_at']
    assert second['evidence_revision'] == first['evidence_revision']
    assert second['findings'] == first['findings']
    item['facts'][0]['value'] = True
    third = monitor.execute('fixture', proposed, FixtureIO({}), second)
    assert third['evidence_revision'] != second['evidence_revision']
    assert third['changed_at'] == third['checked_at']


def test_heartbeat_drains_batches_then_does_not_write(config, snapshot, monkeypatch, tmp_path):
    calls = []
    def check(subject, inputs, io):
        calls.append(subject['name'])
        return {'status': 'ok', 'findings': [], 'note': None}
    monkeypatch.setitem(monitor_registry.REGISTRY, 'fixture', types.SimpleNamespace(
        VERSION=1, HOSTS=set(), inputs=lambda *args: {}, check=check))
    config.update(monitors={'enabled':['fixture'], 'batch_size':1, 'workers':1},
                  config_digest='fixture', nv_digest='fixture')
    monkeypatch.setattr(monitor.cfg, 'require_unchanged', lambda config, path: None)
    db=tmp_path/'state.db';state.commit(db,snapshot, previous=state.read_cached(db))
    for _ in snapshot['sources']:
        monitor.collect(config,'unused',db,io=FixtureIO({}))
    assert calls and len(calls)==len(set(calls))
    assert not any(p['fixture']['status']=='pending' for p in state.read(db)['monitors'].values())
    monkeypatch.setattr(state,'commit',lambda *args:pytest.fail('idle heartbeat must not publish'))
    monitor.collect(config,'unused',db,io=FixtureIO({}))


def test_failed_check_uses_attempt_backoff(config, snapshot, monkeypatch, tmp_path):
    calls=[]
    def check(*args):
        calls.append(1)
        raise ValueError('offline')
    monkeypatch.setitem(monitor_registry.REGISTRY,'fixture',types.SimpleNamespace(
        VERSION=1,HOSTS=set(),inputs=lambda *args:{},check=check))
    config.update(monitors={'enabled':['fixture'],'batch_size':100},config_digest='fixture',nv_digest='fixture')
    monkeypatch.setattr(monitor.cfg, 'require_unchanged', lambda config, path: None)
    db=tmp_path/'state.db';state.commit(db,snapshot, previous=state.read_cached(db))
    monitor.collect(config,'unused',db,io=FixtureIO({}));count=len(calls)
    monitor.collect(config,'unused',db,io=FixtureIO({}))
    assert count>0 and len(calls)==count


def test_eol_official_purl_mapping_requires_unique_product_and_cycle():
    from datetime import date
    from types import SimpleNamespace

    purl = 'pkg:pypi/widget'
    rows = [{'identifier': purl, 'product': {'name': 'widget'}}]
    releases = [{'name': '1.2', 'latest': {'name': '1.2.9'}, 'eolFrom': '2025-01-01'}]
    requests = []

    def get(method, url):
        requests.append(url)
        return {'result': rows if url == monitor_eol.MAPPING_URL else {'releases': releases}}

    io = SimpleNamespace(today=date(2026, 1, 1), json=get)
    settings = monitor_eol.inputs({'identity': {'source': 'pypi', 'pypi': 'Widget'}}, None)
    assert settings == {'purl': purl}
    result = monitor_eol.check({'version': '1.2.1'}, settings, io)
    assert result['status'] == 'ok'
    assert result['findings'][0]['id'] == 'cycle:1.2'
    releases.append({'name': '1', 'latest': {'name': '1.2.9'}})
    assert monitor_eol.check({'version': '1.2.1'}, settings, io)['status'] == 'unsupported'
    explicit = {'product': 'widget', 'cycle_parts': 2}
    assert monitor_eol.check({'version': '1.2.1'}, explicit, io)['status'] == 'ok'
    rows.append({'identifier': purl, 'product': {'name': 'another-widget'}})
    requests.clear()
    assert monitor_eol.check({'version': '1.2.1'}, settings, io)['status'] == 'unsupported'
    assert requests == [monitor_eol.MAPPING_URL]


def test_tests_disabled_facet_and_source_evidence(snapshot, tmp_path):
    from tests.conftest import ProjectedClient
    from tracker.api import create_app

    excerpt = '  # <test>\n'
    snapshot['specs']['binutils'] = {'metadata': {'name': 'binutils', 'target_checks': {
        'riscv64': {'state': 'comments', 'excerpt': excerpt, 'disabled_by': {'line': 42}}, 'x86_64': {'state': 'nonempty'}}}}
    for name, reference in [('foo3', 'empty'), ('foo4', 'unresolved'), ('unknown', 'nonempty')]:
        snapshot['specs'][name] = {'metadata': {'name': name, 'target_checks': {
            'riscv64': {'state': 'empty'}, 'x86_64': {'state': reference}}}}
    db = tmp_path / 'state.db'
    state.commit(db, snapshot, previous=state.read_cached(db))
    client = ProjectedClient(create_app(db))
    rows = client.get(query_url('/api/v2/packages', {'maintenance': 'TestsDisabled'})).json()
    assert rows['total'] == rows['maintenance_labels']['TestsDisabled'] == 1
    assert rows['items'][0]['name'] == 'binutils'
    assert excerpt not in str(rows['items'])
    reference = client.get('/api/v2/packages/foo4').json()['monitors']['source']
    assert 'x86_64 %check: final BuildSystem macro unavailable' in reference['check']['note']
    assert not reference['data'].get('tests_disabled')
    doc = client.get('/api/ui/packages/binutils').json()
    tag, = (signal for signal in doc['signals'] if signal['text'] == 'TestsDisabled')
    section, = (s for s in doc['sections'] if '#' + s['id'] == tag['href'])
    assert section['excerpt'] == excerpt
    assert section['notes'] == ['The riscv64 %check section contains only comments. The %check replacement at SPEC line 42 suppresses the BuildSystem check. The x86_64 section contains commands.']
