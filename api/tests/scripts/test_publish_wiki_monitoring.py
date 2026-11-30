"""Activate the reviewed public monitoring files as part of source publication."""

import hashlib
import importlib
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
FILES = (
    "docker/prometheus/alert_rules.yml",
    "docker/grafana/dashboards/operational_health.json",
)


@pytest.mark.parametrize(
    "fault", [None, "modified", "hardlink", "symlink", "unreadable_mount", "config"]
)
def test_wiki_monitoring_publication(tmp_path, monkeypatch, fault):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    module = importlib.import_module("lib.deployment_host")
    host = module.DeploymentHost.__new__(module.DeploymentHost)
    host.install, host.candidate = tmp_path / "install", tmp_path / "candidate"
    host.root, host.host = tmp_path, {"readiness_timeout_seconds": 10}
    for parent in (host.install, host.candidate):
        for name in FILES:
            path = parent / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / name).read_bytes())
            path.chmod(0o600)
    target = host.install / FILES[0]
    if fault == "modified":
        target.write_bytes(b"unexpected contents")
    elif fault == "hardlink":
        os.link(target, tmp_path / "other")
    elif fault == "symlink":
        target.unlink()
        target.symlink_to(host.candidate / FILES[0])
    host._inspect = lambda: {s: {"Id": s} for s in ("grafana", "prometheus")}
    states = iter([{"success": 1, "timestamp": 1}, {"success": 1, "timestamp": 2}])
    host._monitoring_reload_state = lambda _p: next(states)
    calls = []

    def run(argv, label):
        calls.append(label)
        if "sha256sum" in argv:
            name = FILES[0 if argv[2] == "prometheus" else 1]
            path = host.install / name
            assert path.stat().st_mode & 0o777 == 0o644
            if fault == "unreadable_mount":
                raise module.JournalError("host_command_failed")
            return (
                hashlib.sha256(path.read_bytes()).hexdigest() + "  " + argv[-1]
            ).encode()
        if fault == "config" and label == "monitoring-config-check":
            raise module.JournalError("host_command_failed")
        return b""

    host._run = run
    if fault:
        with pytest.raises(module.JournalError):
            host._publish_wiki_monitoring()
        if fault in {"symlink", "modified", "hardlink"}:
            assert target.stat().st_mode & 0o777 == 0o600
        assert "monitoring-reload" not in calls
    else:
        host._publish_wiki_monitoring()
        assert calls == [
            "wiki-monitoring-mounted-prometheus",
            "wiki-monitoring-mounted-grafana",
            "monitoring-config-check",
            "monitoring-reload",
        ]
        assert (host.root / "wiki-monitoring-reload.private.json").is_file()
