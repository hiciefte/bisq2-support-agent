"""Wiki source classification does not widen runtime deployment authority."""

import copy
import importlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from test_deploy_release import assert_error, cli, commit, git, plan_args
from test_deploy_release import repository as repository_fixture

repository = repository_fixture
ROOT = Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.unit
WIKI_MODULES = (
    "api/app/scripts/download_bisq2_media_wiki.py",
    "api/app/scripts/process_wiki_dump.py",
    "api/app/scripts/wiki_atomic.py",
    "api/app/scripts/wiki_text.py",
)


@pytest.fixture
def modules(monkeypatch):
    """Import the release planner and host modules from the repository."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return (
        importlib.import_module("deploy_release"),
        importlib.import_module("lib.deployment_host"),
    )


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("tamper", ["service", "diff", "unknown_script"])
def test_host_reclassifies_complete_wiki_delta(
    repository, tmp_path, modules, published, tamper
):
    """Recheck the full candidate delta and reject tampered release scope."""
    planner, backend = modules
    root, previous = repository
    candidate = commit(
        root,
        {
            **{path: "SOURCE = 1\n" for path in WIKI_MODULES},
            "docker/web/Dockerfile": "FROM fixture\n",
        },
    )
    operation = tmp_path / "operation"
    result = cli(*plan_args(root, previous, candidate, operation, services="api,web"))
    assert result.returncode == 0, result.stderr
    plan = json.loads((operation / "plan.json").read_text())
    assert plan["services"] == ["api", "web"]
    assert plan["source"]["changed_paths_sha256"] == planner.digest(
        planner.encode(sorted([*WIKI_MODULES, "docker/web/Dockerfile"]))
    )
    install = tmp_path / "install"
    subprocess.run(["git", "clone", "--quiet", str(root), str(install)], check=True)
    git(install, "checkout", "--quiet", candidate if published else previous)
    host = backend.DeploymentHost.__new__(backend.DeploymentHost)
    host.plan, host.install, host.candidate = plan, install, root
    host._git = lambda path, *args: git(path, *args).decode().strip()
    host._source(published=published)

    if tamper == "service":
        plan["services"] = ["web"]
        expected = "host_source_scope"
    elif tamper == "diff":
        plan["source"]["changed_paths_sha256"] = "0" * 64
        expected = "host_source_diff"
    else:
        candidate = commit(root, {"api/app/scripts/rebuild.py": "SOURCE = 2\n"})
        git(install, "fetch", "--quiet", str(root), candidate)
        if published:
            git(install, "checkout", "--quiet", candidate)
        # An attacker cannot authorize an extra script by supplying a coherent
        # tree/diff digest; the host independently applies the exact allowlist.
        plan["source"].update(
            candidate_commit=candidate,
            candidate_tree=git(root, "rev-parse", candidate + "^{tree}")
            .decode()
            .strip(),
            changed_paths_sha256=planner.digest(
                planner.encode(planner.changed_paths(root, previous, candidate))
            ),
        )
        expected = "unsupported_change_scope"
    with pytest.raises(backend.JournalError, match=expected):
        host._source(published=published)


@pytest.mark.parametrize("path", WIKI_MODULES)
def test_wiki_module_symlink_is_not_an_api_source_exception(repository, tmp_path, path):
    """Reject symlinked wiki modules before creating a release operation."""
    root, previous = repository
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to("../example.py")
    candidate = commit(root, {"docs/note.md": "Fixture\n"})
    operation = tmp_path / "operation"
    assert_error(
        cli(*plan_args(root, previous, candidate, operation)),
        "unsupported_source_entry",
    )
    assert not operation.exists()


@pytest.mark.parametrize("enabled_field", ["sync", "generation"])
def test_wiki_classification_keeps_active_pilot_refusal(
    tmp_path, modules, enabled_field
):
    """Keep active sync and generation blocked despite wiki classification."""
    planner, backend = modules
    assert planner.classify_services(list(WIKI_MODULES)) == ["api"]
    host = backend.DeploymentHost.__new__(backend.DeploymentHost)
    host.plan = {"schema": "deployment-plan-v3"}
    host.install = tmp_path
    data = tmp_path / "api/data"
    data.mkdir(parents=True)
    with closing(sqlite3.connect(data / "feedback.db")) as db:
        db.execute(
            "CREATE TABLE channel_autoresponse_policy "
            "(channel_id TEXT, enabled INTEGER, generation_enabled INTEGER)"
        )
        db.executemany(
            "INSERT INTO channel_autoresponse_policy VALUES (?, 0, 0)",
            [("matrix",), ("bisq2",)],
        )
        db.execute(
            "CREATE TABLE channel_launch_global "
            "(singleton_id INTEGER, autonomous_delivery_enabled INTEGER)"
        )
        db.execute("INSERT INTO channel_launch_global VALUES (1, 0)")
        db.commit()
    containers = {
        "api": {
            "Config": {
                "Env": ["DATA_DIR=/data"]
                + [flag + "=false" for flag in backend.DISABLED_FLAGS]
            }
        }
    }
    host._disabled(containers)
    active = copy.deepcopy(containers)
    if enabled_field == "sync":
        active["api"]["Config"]["Env"].remove("MATRIX_SYNC_ENABLED=false")
        active["api"]["Config"]["Env"].append("MATRIX_SYNC_ENABLED=true")
        expected = "host_channels_enabled"
    else:
        with closing(sqlite3.connect(data / "feedback.db")) as db:
            db.execute(
                "UPDATE channel_autoresponse_policy SET generation_enabled=1 "
                "WHERE channel_id='matrix'"
            )
            db.commit()
        expected = "host_generation_enabled"
    before = (data / "feedback.db").read_bytes()
    with pytest.raises(backend.JournalError, match=expected):
        host._disabled(active)
    assert (data / "feedback.db").read_bytes() == before


@pytest.mark.parametrize("invalid", ["previous", "candidate", "executable", "deleted"])
def test_weekly_wrapper_checks_both_blobs_and_mode_on_host_and_planner(
    repository, modules, monkeypatch, tmp_path, invalid, capsys
):
    """Only the reviewed blob-to-blob transition can reach either side's phases."""
    planner, backend = modules
    root, _ = repository
    wrapper = planner.WIKI_UPDATE_WRAPPER
    # Synthetic objects exercise both real Git readers without needing old
    # release objects in a shallow CI checkout. The production pins are fixed.
    previous = commit(root, {wrapper: "legacy\n"})
    candidate = commit(root, {wrapper: "published\n"})

    def git_object(rev):
        return git(root, "rev-parse", rev + ":" + wrapper).strip()

    monkeypatch.setattr(
        planner,
        "WIKI_UPDATE_TRANSITION",
        b":100644 100644 "
        + git_object(previous)
        + b" "
        + git_object(candidate)
        + b" M",
    )
    operation = tmp_path / "operation"
    monkeypatch.setattr(
        sys,
        "argv",
        ["deploy_release", *plan_args(root, previous, candidate, operation)],
    )
    assert planner.main() == 0
    capsys.readouterr()
    plan = json.loads((operation / "plan.json").read_text())
    assert plan["services"] == ["api"]

    if invalid == "previous":
        previous = commit(root, {wrapper: "unreviewed previous\n"})
        candidate = commit(root, {wrapper: "published\n"})
    elif invalid == "candidate":
        candidate = commit(root, {wrapper: "unreviewed new\n"})
    elif invalid == "executable":
        (root / wrapper).chmod(0o755)
        candidate = commit(root, {})
    else:
        candidate = commit(root, {wrapper: None})

    refused = tmp_path / "refused"
    monkeypatch.setattr(
        sys, "argv", ["deploy_release", *plan_args(root, previous, candidate, refused)]
    )
    assert planner.main() == 2
    assert json.loads(capsys.readouterr().err) == {"error": "unsupported_change_scope"}
    assert not refused.exists()

    install = tmp_path / "install"
    subprocess.run(["git", "clone", "--quiet", str(root), str(install)], check=True)
    git(install, "checkout", "--quiet", previous)
    host = backend.DeploymentHost.__new__(backend.DeploymentHost)
    host.plan, host.install, host.candidate = plan, install, root
    host._git = lambda path, *args: git(path, *args).decode().strip()
    for label, revision in (("previous", previous), ("candidate", candidate)):
        plan["source"][label + "_commit"] = revision
        plan["source"][label + "_tree"] = (
            git(root, "rev-parse", revision + "^{tree}").decode().strip()
        )
    with pytest.raises(backend.JournalError, match="unsupported_change_scope"):
        host._source()


def test_weekly_wrapper_candidate_pin_matches_support_agent_source(modules):
    """Bind the transition to the actual scheduler entry point included in the image."""
    planner, _ = modules
    assert (
        git(ROOT, "hash-object", planner.WIKI_UPDATE_WRAPPER).strip()
        == planner.WIKI_UPDATE_TRANSITION.split()[3]
    )


@pytest.fixture
def wiki_monitoring_source(repository, modules, monkeypatch):
    """Provide real Git entries in every mode without requiring release history in CI."""
    planner, _ = modules
    root, _ = repository
    pins = planner.WIKI_MONITORING_TRANSITIONS
    fixture = "docker/prometheus/tests/wiki_update.test.yml"
    validator = root / "scripts/validate-monitoring-config.sh"
    validator.parent.mkdir()
    validator.touch(mode=0o755)
    previous = commit(root, {name: "old " + name for name in pins if name != fixture})
    tools = ("scripts/deploy_release.py", "scripts/lib/deployment_host.py")
    candidate = commit(
        root,
        {
            **{name: "new " + name for name in pins},
            **{name: "tooling\n" for name in tools},
            "api/app/routes/alertmanager.py": "member_status = True\n",
        },
    )
    fixture_pins = {}
    for name in pins:
        new = git(root, "rev-parse", candidate + ":" + name).strip()
        if name == fixture:
            fixture_pins[name] = b":000000 100644 " + b"0" * 40 + b" " + new + b" A"
        else:
            old = git(root, "rev-parse", previous + ":" + name).strip()
            mode = (
                b"100755"
                if name == "scripts/validate-monitoring-config.sh"
                else b"100644"
            )
            fixture_pins[name] = (
                b":" + mode + b" " + mode + b" " + old + b" " + new + b" M"
            )
    monkeypatch.setattr(planner, "WIKI_MONITORING_TRANSITIONS", fixture_pins)
    return root, previous, candidate


def test_wiki_monitoring_v3_pins_and_host_revalidation(
    wiki_monitoring_source, modules, monkeypatch, tmp_path
):
    planner, backend = modules
    root, previous, candidate = wiki_monitoring_source
    operation = tmp_path / "operation"
    args = plan_args(root, previous, candidate, operation)
    monkeypatch.setattr(
        sys, "argv", ["deploy_release", *args, "--include-deployment-tooling"]
    )
    assert planner.main() == 0
    plan = json.loads((operation / "plan.json").read_bytes())
    assert plan["schema"] == "deployment-plan-v3" and plan["services"] == ["api"]
    assert set(plan["tooling_sha256"]) == {
        "scripts/deploy_release.py",
        "scripts/lib/deployment_host.py",
    }

    install = tmp_path / "install"
    git(root, "clone", "--quiet", str(root), str(install))
    git(install, "checkout", "--quiet", previous)
    host = backend.DeploymentHost.__new__(backend.DeploymentHost)
    host.plan, host.install, host.candidate = plan, install, root
    host._git = lambda path, *args: git(path, *args).decode().strip()
    host.approval = {"tooling_sha256": dict(plan["tooling_sha256"])}
    host._source()
    assert host.wiki_monitoring_transition is True
    git(install, "checkout", "--quiet", candidate)
    host._source(published=True)
    assert host.wiki_monitoring_transition is True

    host.approval["tooling_sha256"]["scripts/lib/deployment_host.py"] = "0" * 64
    host.wiki_monitoring_transition = False
    with pytest.raises(backend.JournalError, match="approval_tooling"):
        host._source(published=True)
    assert host.wiki_monitoring_transition is False

    # Substitute a new candidate with the same changed path list and approved
    # tooling. Both readers must still reject the unreviewed rule bytes.
    drift = commit(root, {"docker/prometheus/alert_rules.yml": "changed rule"})
    git(install, "fetch", "--quiet", str(root), drift)
    git(install, "checkout", "--quiet", previous)
    host.plan["source"]["candidate_commit"] = drift
    host.plan["source"]["candidate_tree"] = (
        git(root, "rev-parse", drift + "^{tree}").decode().strip()
    )
    host.approval["tooling_sha256"] = dict(plan["tooling_sha256"])
    with pytest.raises(backend.JournalError, match="unsupported_change_scope"):
        host._source()
    refused = tmp_path / "refused-operation"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "deploy_release",
            *plan_args(root, previous, drift, refused),
            "--include-deployment-tooling",
        ],
    )
    assert planner.main() != 0
    assert not refused.exists()


@pytest.mark.parametrize(
    "difference",
    [
        "before",
        "after",
        "missing_fixture",
        "validator_mode",
        "fixture_mode",
        "extra_dashboard",
    ],
)
def test_wiki_monitoring_drift_is_refused(wiki_monitoring_source, modules, difference):
    planner, _ = modules
    root, previous, candidate = wiki_monitoring_source
    dashboard = "docker/grafana/dashboards/operational_health.json"
    fixture = "docker/prometheus/tests/wiki_update.test.yml"
    if difference == "before":
        # Compare different starting bytes for the same final four files.
        git(root, "checkout", "--quiet", previous)
        previous = commit(root, {dashboard: "different old data"})
    elif difference == "after":
        candidate = commit(root, {dashboard: "extra modification"})
    elif difference == "missing_fixture":
        candidate = commit(root, {fixture: None})
    elif difference == "extra_dashboard":
        candidate = commit(root, {"docker/grafana/dashboards/extra.json": "{}"})
    else:
        path = root / (
            fixture
            if difference == "fixture_mode"
            else "scripts/validate-monitoring-config.sh"
        )
        path.chmod(0o755 if difference == "fixture_mode" else 0o644)
        candidate = commit(root, {})
    exact = planner.is_wiki_monitoring_transition(root, previous, candidate)
    assert exact is (difference == "extra_dashboard")
    paths = planner.changed_paths(root, previous, candidate)
    with pytest.raises(planner.JournalError, match="unsupported_change_scope"):
        planner.classify_services(
            paths, include_deployment_tooling=True, wiki_monitoring_transition=exact
        )


@pytest.mark.parametrize(
    "options,remove",
    [
        ({}, None),
        (
            {"include_deployment_tooling": True, "include_retention_monitoring": True},
            None,
        ),
        (
            {
                "include_deployment_tooling": True,
                "include_staff_pilot_monitoring": True,
            },
            None,
        ),
        ({"include_deployment_tooling": True}, "scripts/lib/deployment_host.py"),
        ({"include_deployment_tooling": True}, "api/app/routes/alertmanager.py"),
    ],
)
def test_wiki_monitoring_requires_api_and_explicit_v3_tooling(
    wiki_monitoring_source, modules, options, remove
):
    planner, _ = modules
    root, previous, candidate = wiki_monitoring_source
    paths = planner.changed_paths(root, previous, candidate)
    if remove:
        paths.remove(remove)
        paths.append("web/app/page.tsx")
    with pytest.raises(planner.JournalError, match="wiki_monitoring"):
        planner.classify_services(paths, wiki_monitoring_transition=True, **options)
