"""Exercise the v3 readiness transition with genuine Git modes and mounted files."""

import hashlib
import importlib
import json
from pathlib import Path

import pytest
from test_deploy_release import commit, git, plan_args
from test_deploy_release import repository as repository_fixture

repository = repository_fixture
ROOT = Path(__file__).resolve().parents[3]
RULES = "docker/prometheus/alert_rules.yml"
FIXTURE = "docker/prometheus/tests/bisq_readiness.test.yml"
VALIDATOR = "scripts/validate-monitoring-config.sh"
TOOLS = ("scripts/deploy_release.py", "scripts/lib/deployment_host.py")
pytestmark = pytest.mark.unit


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("deploy_release"), importlib.import_module(
        "lib.deployment_host"
    )


@pytest.fixture
def revisions(repository, modules, monkeypatch):
    planner, _ = modules
    root, _ = repository
    (root / "scripts").mkdir()
    (root / VALIDATOR).touch(mode=0o755)
    before = commit(root, {RULES: "old rule", VALIDATOR: "old validator"})
    candidate = commit(
        root,
        {
            **{p: "new " + p for p in (RULES, VALIDATOR, FIXTURE, *TOOLS)},
            "api/app/main.py": "live = True\n",
        },
    )
    pins = {
        path.decode(): header
        for header, path in planner._raw_changes(
            root, before, candidate, RULES, FIXTURE, VALIDATOR
        )
    }
    monkeypatch.setattr(planner, "READINESS_MONITORING_TRANSITIONS", pins)
    return root, before, candidate


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "candidate_rule",
        "earlier_rule",
        "missing_fixture",
        "executable_fixture",
        "validator_mode",
        "extra_dashboard",
        "extra_tool",
        "web",
        "v2",
    ],
)
def test_readiness_scope(revisions, modules, fault, tmp_path, monkeypatch):
    import sys

    planner, backend = modules
    root, previous, candidate = revisions
    if fault == "earlier_rule":
        git(root, "checkout", "--quiet", previous)
        earlier = commit(root, {RULES: "unreviewed base"})
        candidate = commit(
            root,
            {
                path: git(root, "show", candidate + ":" + path).decode()
                for path in (RULES, VALIDATOR, FIXTURE, *TOOLS, "api/app/main.py")
            },
        )
        previous = earlier
    elif fault in (
        "candidate_rule",
        "missing_fixture",
        "extra_dashboard",
        "extra_tool",
        "web",
    ):
        changes = {
            "candidate_rule": {RULES: "unreviewed rule"},
            "missing_fixture": {FIXTURE: None},
            "extra_dashboard": {
                "docker/grafana/dashboards/operational_health.json": "{}"
            },
            "extra_tool": {"scripts/lib/deployment_protocol.py": "change"},
            "web": {"web/src/page.tsx": "change"},
        }
        candidate = commit(root, changes[fault])
    elif fault in ("executable_fixture", "validator_mode"):
        (root / (FIXTURE if fault == "executable_fixture" else VALIDATOR)).chmod(
            0o755 if fault == "executable_fixture" else 0o644
        )
        candidate = commit(root, {})
    op = tmp_path / "op"
    args = plan_args(root, previous, candidate, op)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "deploy_release",
            *args,
            *([] if fault == "v2" else ["--include-deployment-tooling"]),
        ],
    )
    if fault:
        assert planner.main() != 0 and not op.exists()
        return
    assert planner.main() == 0
    plan = json.loads((op / "plan.json").read_text())
    assert (
        plan["schema"] == "deployment-plan-v3"
        and plan["services"] == ["api"]
        and set(plan["tooling_sha256"]) == set(TOOLS)
    )
    install = tmp_path / "install"
    git(root, "clone", "--quiet", str(root), str(install))
    host = backend.DeploymentHost.__new__(backend.DeploymentHost)
    host.plan, host.install, host.candidate = plan, install, root
    host._git = lambda p, *args: git(p, *args).decode().strip()
    host.approval = {"tooling_sha256": dict(plan["tooling_sha256"])}
    git(install, "checkout", "--quiet", previous)
    host._source()
    assert host.readiness_monitoring_transition and not host.wiki_monitoring_transition
    git(install, "checkout", "--quiet", candidate)
    host._source(published=True)
    assert host.readiness_monitoring_transition
    host.approval["tooling_sha256"][TOOLS[1]] = "0" * 64
    with pytest.raises(backend.JournalError, match="approval_tooling"):
        host._source(published=True)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "already_loaded",
        "duplicate",
        "unhealthy",
        "wrong_query",
        "wrong_labels",
        "wrong_duration",
        "mount",
        "config",
        "missing_reload",
        "ineligible_file",
    ],
)
def test_publication_checks_actual_readiness_rule_only(
    modules, monkeypatch, tmp_path, fault
):
    _, backend = modules
    host = backend.DeploymentHost.__new__(backend.DeploymentHost)
    host.install, host.candidate, host.root = (
        tmp_path / "install",
        tmp_path / "candidate",
        tmp_path,
    )
    host.host = {"readiness_timeout_seconds": 0 if fault == "missing_reload" else 20}
    host.plan = {
        "schema": "deployment-plan-v3",
        "source": {"previous_commit": "0" * 40},
    }
    name = "BisqReadinessChecksStale"
    old = "      - alert: " + name + "\n        expr: old_metric\n"
    new = old.replace(
        "old_metric", "|\n          new_metric and\n          enabled_metric"
    )
    for path in (host.install / RULES, host.candidate / RULES):
        path.parent.mkdir(parents=True)
        path.write_text(new)
        path.chmod(0o600)
    file = host.install / RULES
    if fault == "ineligible_file":
        file.chmod(0o666)
    dashboard = host.install / "docker/grafana/dashboards/operational_health.json"
    dashboard.parent.mkdir(parents=True)
    dashboard.write_text("leave unchanged")
    dashboard.chmod(0o600)
    host._git = lambda *args: old.rstrip()
    host._inspect = lambda: {"prometheus": {"Id": "prom"}}
    calls = []

    def run(argv, label):
        calls.append(label)
        if "sha256sum" in argv:
            h = (
                hashlib.sha256(file.read_bytes()).hexdigest()
                if fault != "mount"
                else "0" * 64
            )
            return (h + "  " + argv[-1]).encode()
        if "/bin/promtool" in argv and "format" in argv:
            return " ".join(argv[-1].split()).encode()
        if label == "monitoring-config-check" and fault == "config":
            raise backend.JournalError("bad_config")
        if label == "monitoring-loaded-rules":
            query = (
                "new_metric and enabled_metric"
                if fault == "already_loaded" or "monitoring-reload" in calls
                else "old_metric"
            )
            rule = {
                "name": name,
                "health": "err" if fault == "unhealthy" else "ok",
                "type": "alerting",
                "labels": {
                    "component": "bisq",
                    "severity": "critical" if fault == "wrong_labels" else "warning",
                },
                "duration": 0 if fault == "wrong_duration" else 600,
                "query": "wrong" if fault == "wrong_query" else query,
            }
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "groups": [
                            {"rules": [rule] * (2 if fault == "duplicate" else 1)}
                        ]
                    },
                }
            ).encode()
        return b""

    host._run = run
    host._monitoring_reload_state = lambda p: {
        "success": 1,
        "timestamp": 1
        + int("monitoring-reload" in calls and fault != "missing_reload"),
    }
    monkeypatch.setattr(backend.time, "sleep", lambda _: None)
    if fault in (None, "already_loaded"):
        host._publish_readiness_monitoring()
        proof = json.loads(
            (tmp_path / "readiness-monitoring.private.json").read_bytes()
        )
        assert proof["signalled"] is (fault is None)
        assert calls.count("monitoring-reload") == int(fault is None)
        assert file.stat().st_mode & 0o777 == 0o644
    else:
        with pytest.raises(backend.JournalError):
            host._publish_readiness_monitoring()
        assert calls.count("monitoring-reload") == int(fault == "missing_reload")
        assert not (tmp_path / "readiness-monitoring.private.json").exists()
    assert dashboard.stat().st_mode & 0o777 == 0o600
