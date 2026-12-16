"""Host producer/consumer fixtures: real filesystem/Git, command doubles only."""

import copy
import importlib
import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_deployment_protocol import payload_for
from test_deployment_protocol import protocol as protocol_fixture
from test_deployment_protocol import records as records_fixture

protocol = protocol_fixture
records = records_fixture

ROOT = Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.unit


@pytest.fixture
def module(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("lib.deployment_host")


def container(service, digit, install):
    cid = digit * 64
    return {
        "Id": cid,
        "Image": "sha256:" + digit * 64,
        "Created": "fixture",
        "Config": {
            "Image": "old-" + service,
            "Hostname": cid[:12],
            "Env": ["BUILD_ID=build-ccccccc", "DATA_DIR=/data"],
            "Labels": {
                "com.docker.compose.service": service,
                "com.docker.compose.project": "fixture",
                "com.docker.compose.project.working_dir": str(install / "docker"),
                "com.docker.compose.config-hash": "old",
                "com.docker.compose.version": "2.39.4",
            },
            "Cmd": ["fixture"],
        },
        "Mounts": [{"Source": "/fixture/data", "Destination": "/data", "RW": True}],
        "HostConfig": {
            "NetworkMode": "fixture_default",
            "Binds": ["fixture"],
            "Dns": [],
            "DnsOptions": [],
            "DnsSearch": [],
            "MaskedPaths": ["/proc/kcore", "/sys/firmware"],
        },
        "State": {
            "Running": True,
            "Paused": False,
            "Restarting": False,
            "Pid": int(digit, 16) + 1,
            "StartedAt": "fixture-start",
            "Health": {"Status": "healthy"},
        },
        "RestartCount": 0,
    }


@pytest.fixture
def host(tmp_path, monkeypatch, module, protocol, records, request):
    plan, profile, approval = copy.deepcopy(records)
    selection = getattr(request, "param", False)
    coupled = selection is True or selection == "distinct-relay"
    if selection == "web-only":
        plan["services"] = ["web"]
        plan["phases"] = protocol.phases_for(["web"])
        approval["phases"] = plan["phases"]
        approval["smoke_calls"] = []
        approval["image_consumers"] = {"web": ["web"]}
    if coupled:
        approval["image_consumers"]["api"].append("matrix-alert-relay")
    instant = datetime.now(timezone.utc)
    plan["created_at"] = (instant - timedelta(minutes=1)).isoformat()
    plan["deadline"] = (instant + timedelta(hours=1)).isoformat()
    approval["approved_at"] = plan["created_at"]
    approval["deadline"] = plan["deadline"]
    install, candidate, operations = (
        tmp_path / name for name in ("install", "candidate", "operations")
    )
    for path in (install / "docker", candidate, operations):
        path.mkdir(parents=True)
    (install / "docker/.env").write_text("fixture")
    (install / "failed_updates/disaster-recovery").mkdir(parents=True, mode=0o700)
    profile["host"].update(
        repository=str(install),
        candidate=str(candidate),
        operation_root=str(operations),
    )
    approval["plan_sha256"] = protocol.canonical_sha256(plan)
    approval["profile_sha256"] = protocol.canonical_sha256(profile)
    op = operations / protocol.canonical_sha256(plan)
    op.mkdir(mode=0o700)
    (op / "receipts").mkdir(mode=0o700)
    monkeypatch.setattr(module, "verify_inherited_lock", lambda *_args: 7)
    obj = module.DeploymentHost(plan, profile, approval, op, runner=object())
    state = {
        name: container(name, digit, install)
        for name, digit in (
            ("api", "1"),
            ("web", "2"),
            ("nginx", "3"),
            ("scheduler", "4"),
        )
    }
    if coupled:
        state["matrix-alert-relay"] = container("matrix-alert-relay", "5", install)
        if selection != "distinct-relay":
            state["matrix-alert-relay"]["Image"] = state["api"]["Image"]
        else:
            state["matrix-alert-relay"]["Config"]["Env"][0] = "BUILD_ID=build-ddddddd"
    calls = []

    def shell(action, *args, **kwargs):
        calls.append((action, args))
        if action == "config":
            return module.encode(
                {
                    "services": {
                        name: {
                            "image": "original-"
                            + ("api" if name == "matrix-alert-relay" else name)
                        }
                        for name in state
                    }
                }
            )
        if action == "build-id":
            return b"build-aaaaaaa\n"
        return b""

    monkeypatch.setattr(obj, "_shell", shell)
    monkeypatch.setattr(obj, "_helpers", lambda: None)
    monkeypatch.setattr(obj, "_source", lambda **kwargs: None)
    monkeypatch.setattr(obj, "_inspect", lambda: copy.deepcopy(state))
    monkeypatch.setattr(obj, "_disabled", lambda _containers: None)
    monkeypatch.setattr(
        obj, "_preserved_data", lambda _containers: {"fixture": "history"}
    )
    monkeypatch.setattr(
        obj, "_scheduler_jobs", lambda _scheduler: {"fixture": "held-cron"}
    )

    def route(argv, *_args, **_kwargs):
        if "cat" in argv:
            return b"build-ccccccc\n"
        if argv[-1].endswith("/health/ready"):
            return b'{"status":"ready"}'
        if argv[-1].endswith("/health"):
            return b'{"status":"healthy","build_id":"build-ccccccc"}'
        if argv[-1] == profile["host"]["nginx_url"].rstrip("/") + "/":
            return b"fixture build-ccccccc"
        raise AssertionError(argv)

    monkeypatch.setattr(obj, "_run", route)

    def original_image(reference):
        calls.append(("image", (reference,)))
        return {"Id": reference}

    monkeypatch.setattr(obj, "_image", original_image)
    obj.preflight()
    obj.fixture_state, obj.fixture_calls = state, calls
    return obj


def save_receipt(host, module, protocol, phase, payload):
    intent = "f" * 64
    receipt = protocol.make_phase_receipt(
        host.plan,
        host.profile,
        phase,
        intent,
        host.baseline_sha256,
        payload,
        module.now(),
    )
    module.exclusive_record(host.operation / "receipts" / f"{phase}.json", receipt)
    return receipt


def test_durable_baseline_reconnect_cannot_replace_changed_scheduler(
    host, module, monkeypatch
):
    original = (host.root / "baseline.private.json").read_bytes()
    host.fixture_state["scheduler"]["State"]["Pid"] += 1
    with pytest.raises(module.JournalError, match="host_scheduler_process_changed"):
        host.preflight()
    assert (host.root / "baseline.private.json").read_bytes() == original


def test_real_effect_output_validates_exact_protocol_and_receipt_join(
    host, module, protocol, monkeypatch
):
    built = payload_for("build")
    monkeypatch.setattr(host, "_build", lambda: built)
    payload = host.effect("build", "f" * 64)
    assert payload == built
    with pytest.raises(module.JournalError, match="record_unreadable"):
        host._state()
    save_receipt(host, module, protocol, "build", payload)
    assert host._state() == {"build": built}
    with pytest.raises(
        module.JournalError, match="host_phase_order|host_phase_repeated"
    ):
        host.effect("build", "f" * 64)


def test_cannot_switch_before_both_build_and_local_restore_receipts(host, module):
    with pytest.raises(module.JournalError, match="host_phase_order"):
        host.effect("switch_api", "f" * 64)
    assert not (host.root / "switch_api.intent.json").exists()


@pytest.mark.parametrize("field", ["Image", "Mounts", "Config"])
def test_unrelated_container_drift_refuses(host, module, field):
    changed = host.fixture_state["nginx"]
    if field == "Image":
        changed[field] = "sha256:" + "e" * 64
    elif field == "Mounts":
        changed[field].append(copy.deepcopy(changed[field][0]))
    else:
        changed[field]["Env"].reverse()
    with pytest.raises(module.JournalError, match="host_service_identity_changed"):
        host.verify_preservation()


def test_scheduler_unpause_drift_refuses(host, module):
    host.pause_expected = True
    with pytest.raises(module.JournalError, match="host_scheduler_state_changed"):
        host.verify_preservation()


def test_mount_order_is_irrelevant_but_duplicate_is_not(host, module):
    before = host.baseline["containers"]["api"]
    before["Mounts"].append(
        {"Source": "/fixture/config", "Destination": "/config", "RW": False}
    )
    current = copy.deepcopy(before)
    current["Id"] = "a" * 64
    current["Config"]["Hostname"] = current["Id"][:12]
    current["Mounts"].reverse()
    current["Image"] = "sha256:" + "a" * 64
    current["Config"]["Image"] = current["Image"]
    current["Config"]["Env"][0] = "BUILD_ID=build-aaaaaaa"
    current["Config"]["Labels"]["com.docker.compose.config-hash"] = "new"
    host._replacement("api", current, current["Image"])
    current["Mounts"].append(copy.deepcopy(current["Mounts"][0]))
    with pytest.raises(module.JournalError, match="host_replacement_mounts"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize("field", ["env", "host", "image"])
def test_replacement_rejects_runtime_drift_or_third_image(host, module, field):
    current = copy.deepcopy(host.baseline["containers"]["api"])
    if field == "env":
        current["Config"]["Env"].append("NEW_SECRET=fixture")
    elif field == "host":
        current["HostConfig"]["Privileged"] = True
    else:
        current["Image"] = "sha256:" + "e" * 64
    with pytest.raises(module.JournalError):
        host._replacement("api", current, host.baseline["containers"]["api"]["Image"])


@pytest.mark.parametrize("reverse", [False, True])
def test_replacement_accepts_only_equivalent_dns_and_mask_representations(
    host, reverse
):
    """Accept equivalent Docker representations without changing either snapshot."""
    before = host.baseline["containers"]["api"]
    current = copy.deepcopy(before)
    for field in ("Dns", "DnsOptions", "DnsSearch"):
        target = before if reverse else current
        target["HostConfig"][field] = None
    current["HostConfig"]["MaskedPaths"].reverse()
    originals = copy.deepcopy((before, current))
    host._replacement("api", current, current["Image"])
    assert (before, current) == originals


@pytest.mark.parametrize("host", [True], indirect=True)
@pytest.mark.parametrize("service", ["api", "matrix-alert-relay"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "binds",
    [
        ["fixture-data:/data:rw", "fixture-secret:/run/fixture-secrets:ro"],
        ["/fixture/data:/data", "/fixture/secret:/run/fixture-secrets:ro"],
        ["fixture-data:/data:rw", "fixture-other:/database:rw"],
    ],
)
def test_replacement_accepts_independent_bind_order_without_changing_snapshots(
    host, service, reverse, binds
):
    """Independent bind permutations preserve the complete observed snapshots."""
    before = host.baseline["containers"][service]
    before["HostConfig"]["Binds"] = list(reversed(binds)) if reverse else binds
    before["Mounts"] = [
        {"Source": "/fixture/" + str(index), "Destination": entry.split(":")[1]}
        for index, entry in enumerate(binds)
    ]
    current = copy.deepcopy(before)
    current["HostConfig"]["Binds"].reverse()
    current["Mounts"].reverse()
    snapshots = copy.deepcopy((before, current))
    host._replacement(service, current, current["Image"])
    assert (before, current) == snapshots


@pytest.mark.parametrize(
    "binds",
    [
        ["fixture-a:/data", "fixture-b:/data/nested"],
        ["fixture-z:/data", "fixture-a:/data/nested"],
        ["fixture-a:/data", "fixture-b:/data"],
        ["fixture-a:/", "fixture-b:/data"],
        ["fixture-a:/data/", "fixture-b:/other"],
        ["fixture-a://data", "fixture-b:/other"],
        ["fixture-a:/data/./nested", "fixture-b:/other"],
        ["fixture-a:/data/../nested", "fixture-b:/other"],
        ["fixture-a:relative", "fixture-b:/other"],
        ["first", "second"],
        ["", "fixture-b:/other"],
        ["fixture-a:/data\x00", "fixture-b:/other"],
        ["fixture-a:/data\n", "fixture-b:/other"],
        [None, "fixture-b:/other"],
        ["./relative:/data", "fixture-b:/other"],
        ["/fixture/../data:/data", "fixture-b:/other"],
        ["/fixture//data:/data", "fixture-b:/other"],
        [":/data", "fixture-b:/other"],
        ["fixture-a:/data:", "fixture-b:/other"],
        ["fixture-a:/data:ro:extra", "fixture-b:/other"],
        ["fixture-a:/data:ro,z", "fixture-b:/other"],
        ["fixture-a:/data:Z", "fixture-b:/other"],
        ["fixture-a:/data:rshared", "fixture-b:/other"],
        ["fixture-a:/data:unknown", "fixture-b:/other"],
        ["fixture-a:/data", "fixture-a:/data", "fixture-b:/other"],
    ],
)
def test_replacement_keeps_unproven_bind_order_strict(host, module, binds):
    """Ambiguous or order-sensitive binds never receive the equivalence exception."""
    before = host.baseline["containers"]["api"]
    before["HostConfig"]["Binds"] = binds
    current = copy.deepcopy(before)
    current["HostConfig"]["Binds"].reverse()
    snapshots = copy.deepcopy((before, current))
    assert module.replacement_host_config(before["HostConfig"])["Binds"] == binds
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])
    assert (before, current) == snapshots


@pytest.mark.parametrize(
    "replacement",
    [
        ["fixture-other:/data:rw", "fixture-secret:/run/fixture-secrets:ro"],
        ["fixture-data:/data:ro", "fixture-secret:/run/fixture-secrets:ro"],
        ["fixture-data:/data", "fixture-secret:/run/fixture-secrets:ro"],
        ["fixture-data:/other:rw", "fixture-secret:/run/fixture-secrets:ro"],
        ["fixture-data:/data:rw"],
        [
            "fixture-data:/data:rw",
            "fixture-secret:/run/fixture-secrets:ro",
            "fixture-secret:/run/fixture-secrets:ro",
        ],
    ],
)
def test_replacement_keeps_bind_sources_options_and_multiplicity_exact(
    host, module, replacement
):
    """A real bind change remains a configuration mismatch."""
    before = host.baseline["containers"]["api"]
    before["HostConfig"]["Binds"] = [
        "fixture-data:/data:rw",
        "fixture-secret:/run/fixture-secrets:ro",
    ]
    current = copy.deepcopy(before)
    current["HostConfig"]["Binds"] = replacement
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])


def test_replacement_bind_order_exception_cannot_hide_resolved_mount_drift(
    host, module
):
    """Resolved mount equality is mandatory even for reordered ordinary binds."""
    before = host.baseline["containers"]["api"]
    before["HostConfig"]["Binds"] = ["fixture-a:/data", "fixture-b:/other"]
    current = copy.deepcopy(before)
    current["HostConfig"]["Binds"].reverse()
    current["Mounts"][0]["RW"] = False
    with pytest.raises(module.JournalError, match="host_replacement_mounts"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize("old,new", [(None, []), ([], None)])
def test_replacement_keeps_null_and_empty_binds_distinct(host, module, old, new):
    """Null and explicit empty bind configurations remain distinct."""
    before = host.baseline["containers"]["api"]
    before["HostConfig"]["Binds"] = old
    current = copy.deepcopy(before)
    current["HostConfig"]["Binds"] = new
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize("field", ["Dns", "DnsOptions", "DnsSearch"])
@pytest.mark.parametrize(
    "old,new",
    [
        ([], ["first"]),
        (None, ["first"]),
        (["first", "second"], ["second", "first"]),
        (["first"], ["other"]),
        (["first"], ["first", "first"]),
    ],
)
def test_replacement_preserves_nonempty_dns_values_order_and_multiplicity(
    host, module, field, old, new
):
    """Reject changes to populated DNS overrides, including order and duplicates."""
    host.baseline["containers"]["api"]["HostConfig"][field] = old
    current = copy.deepcopy(host.baseline["containers"]["api"])
    current["HostConfig"][field] = new
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize(
    "field", ["Dns", "DnsOptions", "DnsSearch", "MaskedPaths", "Binds"]
)
@pytest.mark.parametrize("side", ["original", "replacement"])
@pytest.mark.parametrize("value", [None, []])
def test_replacement_does_not_equate_absent_host_fields_with_empty(
    host, module, field, side, value
):
    """Keep a missing inspection field distinct from explicit null or empty."""
    before = host.baseline["containers"]["api"]
    before["HostConfig"][field] = value
    current = copy.deepcopy(before)
    target = before if side == "original" else current
    del target["HostConfig"][field]
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize(
    "old,new",
    [
        (None, []),
        ([], None),
        (["/proc/kcore"], []),
        (["/proc/kcore"], ["/proc/keys"]),
        (["/proc/kcore"], ["/proc/kcore", "/proc/keys"]),
        (["/proc/kcore"], ["/proc/kcore", "/proc/kcore"]),
        (["/proc/kcore"], ["/proc/./kcore"]),
    ],
)
def test_replacement_preserves_mask_paths_and_default_semantics(host, module, old, new):
    """Reject changed masks, multiplicity, spelling or default-mask selection."""
    host.baseline["containers"]["api"]["HostConfig"]["MaskedPaths"] = old
    current = copy.deepcopy(host.baseline["containers"]["api"])
    current["HostConfig"]["MaskedPaths"] = new
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize("field", ["Dns", "DnsOptions", "DnsSearch", "MaskedPaths"])
@pytest.mark.parametrize("value", ["", {}, False, [None], ["/path\x00"]])
def test_replacement_refuses_malformed_normalized_host_fields(
    host, module, field, value
):
    """Refuse malformed normalization inputs even when both snapshots match."""
    before = host.baseline["containers"]["api"]
    before["HostConfig"][field] = value
    current = copy.deepcopy(before)
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize(
    "field,old,new",
    [
        ("MaskedPaths", ["relative/path"], ["relative/path"]),
        ("Privileged", False, True),
        ("ReadonlyRootfs", True, False),
        ("NetworkMode", "fixture_default", "host"),
        ("Memory", 1024, 2048),
        ("CapAdd", ["CHOWN", "SETUID"], ["SETUID", "CHOWN"]),
        ("SecurityOpt", ["no-new-privileges"], []),
        ("ReadonlyPaths", ["/proc/sys", "/proc/irq"], ["/proc/irq", "/proc/sys"]),
        ("Binds", ["first", "second"], ["second", "first"]),
        (
            "FutureField",
            {"nested": ["first", "second"]},
            {"nested": ["second", "first"]},
        ),
    ],
)
def test_replacement_keeps_other_host_config_changes_strict(
    host, module, field, old, new
):
    """Allowed empty-DNS changes must not conceal other runtime configuration drift."""
    before = host.baseline["containers"]["api"]
    before["HostConfig"][field] = old
    current = copy.deepcopy(before)
    current["HostConfig"][field] = new
    # Allowed representation changes must not conceal a material difference.
    current["HostConfig"]["Dns"] = None
    with pytest.raises(module.JournalError, match="host_replacement_host_config"):
        host._replacement("api", current, current["Image"])


def test_replacement_environment_order_and_build_id_only_may_change(host, module):
    host.baseline["containers"]["api"]["Config"]["Env"] += ["TOKEN=a=b", "EMPTY="]
    current = copy.deepcopy(host.baseline["containers"]["api"])
    current["Config"]["Env"] = [
        "DATA_DIR=/data",
        "BUILD_ID=build-aaaaaaa",
        "EMPTY=",
        "TOKEN=a=b",
    ]
    host._replacement("api", current, current["Image"])
    current["Config"]["Env"][0] = "DATA_DIR=/different"
    with pytest.raises(module.JournalError, match="host_replacement_configuration"):
        host._replacement("api", current, current["Image"])


def test_replacement_accepts_only_generated_compose_version_metadata(host):
    """Allow a different Compose tool version without mutating saved Config."""
    before = host.baseline["containers"]["api"]
    current = copy.deepcopy(before)
    current["Config"]["Labels"]["com.docker.compose.version"] = "2.40.1"
    originals = copy.deepcopy((before, current))
    host._replacement("api", current, current["Image"])
    assert (before, current) == originals


@pytest.mark.parametrize("side", ["original", "replacement"])
@pytest.mark.parametrize("value", [None, "", "2.40.1\x00", 2401, [], "2.40", "v2.40.1"])
def test_replacement_refuses_malformed_compose_version_metadata(
    host, module, side, value
):
    """Only present numeric tool-version strings qualify for the metadata waiver."""
    before = host.baseline["containers"]["api"]
    current = copy.deepcopy(before)
    target = before if side == "original" else current
    target["Config"]["Labels"]["com.docker.compose.version"] = value
    with pytest.raises(module.JournalError, match="host_compose_version_metadata"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize("side", ["original", "replacement"])
def test_replacement_refuses_missing_compose_version_metadata(host, module, side):
    """Do not equate a missing Compose-version label with a populated label."""
    before = host.baseline["containers"]["api"]
    current = copy.deepcopy(before)
    target = before if side == "original" else current
    del target["Config"]["Labels"]["com.docker.compose.version"]
    with pytest.raises(module.JournalError, match="host_compose_version_metadata"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize(
    "field,change",
    [
        ("Labels", {"com.docker.compose.service": "other"}),
        ("Labels", {"com.docker.compose.project": "other"}),
        ("Labels", {"com.docker.compose.project.working_dir": "/other"}),
        ("Labels", {"com.docker.compose.unrecognized": "other"}),
        ("Labels", {"custom.label": "other"}),
        ("Env", ["BUILD_ID=build-ccccccc", "DATA_DIR=/other"]),
        ("Cmd", ["other"]),
    ],
)
def test_compose_version_change_does_not_hide_other_config_drift(
    host, module, field, change
):
    """Keep other labels, environment and runtime settings strict during recreation."""
    current = copy.deepcopy(host.baseline["containers"]["api"])
    current["Config"]["Labels"]["com.docker.compose.version"] = "2.40.1"
    if field == "Labels":
        current["Config"][field].update(change)
    else:
        current["Config"][field] = change
    with pytest.raises(module.JournalError, match="host_replacement_configuration"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize("side", ["original", "replacement"])
@pytest.mark.parametrize(
    "entries",
    [
        ["BUILD_ID=build-aaaaaaa", "BUILD_ID=build-bbbbbbb", "DATA_DIR=/data"],
        ["BUILD_ID=build-aaaaaaa", "DATA_DIR=/data", "DATA_DIR=/data"],
        ["BUILD_ID=build-aaaaaaa", "DATA_DIR"],
        ["BUILD_ID=build-aaaaaaa", "=/data"],
        ["BUILD_ID=build-aaaaaaa", "DATA_DIR=/data\x00"],
        ["BUILD_ID=build-aaaaaaa", None],
        {"BUILD_ID": "build-aaaaaaa", "DATA_DIR": "/data"},
    ],
)
def test_replacement_environment_is_validated_before_normalizing_build_id(
    host, module, side, entries
):
    current = copy.deepcopy(host.baseline["containers"]["api"])
    target = host.baseline["containers"]["api"] if side == "original" else current
    target["Config"]["Env"] = entries
    with pytest.raises(module.JournalError, match="host_replacement_environment"):
        host._replacement("api", current, current["Image"])


def recorded_builder_image(host, module, protocol, monkeypatch, *, image_labels=None):
    builder = "com.docker.compose.image.builder"
    image = {
        "Id": "sha256:" + "8" * 64,
        "Config": {
            "Labels": {builder: "classic"} if image_labels is None else image_labels
        },
    }
    built = payload_for("build")
    built["images"]["api"]["image_inspect_sha256"] = module.digest(module.encode(image))
    monkeypatch.setattr(host, "_build", lambda: built)
    result = host.effect("build", "f" * 64)
    save_receipt(host, module, protocol, "build", result)
    module.private_bytes(
        host.root / "build_api.image.private.json", module.encode(image)
    )
    current = copy.deepcopy(host.baseline["containers"]["api"])
    current["Image"] = image["Id"]
    current["Config"]["Labels"][builder] = "classic"
    return current, image


def test_replacement_builder_metadata_joins_saved_image_and_build_receipt(
    host, module, protocol, monkeypatch
):
    current, _ = recorded_builder_image(host, module, protocol, monkeypatch)
    host._replacement("api", current, current["Image"])
    # No general image-label waiver accompanies the single proven builder key.
    current["Config"]["Labels"]["fixture.new.label"] = "unapproved"
    with pytest.raises(module.JournalError, match="host_replacement_configuration"):
        host._replacement("api", current, current["Image"])


@pytest.mark.parametrize(
    "change", ["hash", "id", "service", "receipt", "intent", "label"]
)
def test_replacement_builder_rejects_unbound_or_forged_metadata(
    host, module, protocol, monkeypatch, change
):
    current, image = recorded_builder_image(host, module, protocol, monkeypatch)
    if change in {"hash", "id"}:
        if change == "hash":
            image["Config"]["Labels"]["fixture.tamper"] = "changed"
        else:
            image["Id"] = "sha256:" + "9" * 64
        (host.root / "build_api.image.private.json").write_bytes(module.encode(image))
    elif change == "service":
        module.private_bytes(
            host.root / "build_web.image.private.json", module.encode(image)
        )
        current = copy.deepcopy(host.baseline["containers"]["web"])
        current["Image"] = image["Id"]
        current["Config"]["Labels"]["com.docker.compose.image.builder"] = "classic"
    elif change == "receipt":
        path = host.operation / "receipts/build.json"
        receipt = module.read_record(path)
        receipt["payload"]["images"]["api"]["image_inspect_sha256"] = "e" * 64
        path.write_bytes(module.encode(receipt))
    elif change == "intent":
        path = host.root / "build.intent.json"
        intent = module.read_record(path)
        intent["client_intent_sha256"] = "e" * 64
        path.write_bytes(module.encode(intent))
    else:
        current["Config"]["Labels"]["com.docker.compose.image.builder"] = "forged"
    with pytest.raises(module.JournalError, match="host_builder_"):
        host._replacement(
            "web" if change == "service" else "api", current, current["Image"]
        )


def test_replacement_builder_requires_label_in_recorded_image(
    host, module, protocol, monkeypatch
):
    current, _ = recorded_builder_image(
        host, module, protocol, monkeypatch, image_labels={}
    )
    with pytest.raises(module.JournalError, match="host_builder_image_label"):
        host._replacement("api", current, current["Image"])


def test_original_image_recovery_preserves_original_builder_label(host, module):
    builder = "com.docker.compose.image.builder"
    original = host.baseline["containers"]["api"]
    original["Config"]["Labels"][builder] = "original-builder"
    current = copy.deepcopy(original)
    current["Config"]["Env"].reverse()
    host._replacement("api", current, original["Image"])
    current["Config"]["Labels"][builder] = "classic"
    with pytest.raises(module.JournalError, match="host_builder_image"):
        host._replacement("api", current, original["Image"])


def test_failed_smoke_is_never_replayed(host, module, monkeypatch):
    monkeypatch.setattr(host, "_prefix", lambda _phase: None)

    def fail(_kind):
        raise module.HostCommandError("host_command_timeout", uncertain=True)

    monkeypatch.setattr(host, "_smoke", fail)
    with pytest.raises(module.HostCommandError):
        host.effect("smoke_standard", "f" * 64)
    outcome = module.read_record(host.root / "smoke_standard.result.json")
    assert outcome["status"] == "uncertain"
    with pytest.raises(
        module.JournalError, match="host_effect_requires_reconciliation"
    ):
        host.effect("smoke_standard", "e" * 64)


def test_effect_deadline_refuses_before_intent(host, module, monkeypatch):
    monkeypatch.setattr("lib.deployment_protocol.now", lambda: host.plan["deadline"])
    with pytest.raises(module.JournalError, match="effect_deadline"):
        host.effect("build", "f" * 64)
    assert not (host.root / "build.intent.json").exists()


def test_command_runner_private_output_and_bounded_descendant_cleanup(tmp_path, module):
    fd = os.open(tmp_path / "fixture-lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        runner = module.CommandRunner(tmp_path, fd)
        result = runner.run(
            [sys.executable, "-c", "print('public fixture')"], "success", 10
        )
        assert result == b"public fixture\n"
        assert (tmp_path / "success.stdout").stat().st_mode & 0o777 == 0o600
        code = "import os,time; p=os.fork(); time.sleep(30)"
        with pytest.raises(module.HostCommandError) as caught:
            runner.run([sys.executable, "-c", code], "timeout", 1)
        assert caught.value.uncertain
        assert (tmp_path / "timeout.intent.json").exists()
        assert not (tmp_path / "timeout.result.json").exists()
    finally:
        os.close(fd)


def test_get_build_id_actual_linked_worktree(tmp_path):
    repo, worktree = tmp_path / "repo", tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "source").write_text("fixture")
    subprocess.run(["git", "-C", str(repo), "add", "source"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Fixture",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(worktree)],
        check=True,
        capture_output=True,
    )
    expected = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"]
    ).strip()
    for path in (repo, worktree):
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; get_build_id "$2"',
                "fixture",
                str(ROOT / "scripts/lib/git-utils.sh"),
                str(path),
            ],
            check=True,
            capture_output=True,
        )
        assert result.stdout.strip() == b"build-" + expected


def install_phase_command_models(host, module, monkeypatch):
    state = host.fixture_state
    built = {
        s: {
            "Id": "sha256:" + d * 64,
            "Config": {
                "Env": ["BUILD_ID=build-aaaaaaa"],
                "Labels": {"com.docker.compose.image.builder": "classic"},
            },
        }
        for s, d in (("api", "a"), ("web", "b"))
    }
    commands = []
    base_shell = host._shell

    def shell(action, *args, **kwargs):
        if action == "switch":
            overlay = module.private_json(Path(args[0]))
            for service in args[1:]:
                replacement = copy.deepcopy(state[service])
                replacement["Id"] = {"api": "c", "web": "d", "matrix-alert-relay": "e"}[
                    service
                ] * 64
                replacement["Image"] = overlay["services"][service]["image"]
                replacement["Config"]["Image"] = replacement["Image"]
                replacement["Config"]["Hostname"] = replacement["Id"][:12]
                replacement["Config"]["Env"][0] = "BUILD_ID=build-aaaaaaa"
                replacement["Config"]["Env"].reverse()
                for field in ("Dns", "DnsOptions", "DnsSearch"):
                    replacement["HostConfig"][field] = None
                replacement["HostConfig"]["MaskedPaths"].reverse()
                replacement["Config"]["Labels"][
                    "com.docker.compose.image.builder"
                ] = "classic"
                replacement["Config"]["Labels"]["com.docker.compose.version"] = "2.40.1"
                state[service] = replacement
        return base_shell(action, *args, **kwargs)

    def run(argv, _label, *_args, **_kwargs):
        commands.append(argv)
        if argv[:2] == ["docker", "pause"]:
            state["scheduler"]["State"]["Paused"] = True
        elif argv[:2] == ["docker", "unpause"]:
            state["scheduler"]["State"]["Paused"] = False
        elif "cat" in argv:
            return b"build-aaaaaaa\n"
        elif argv[-1].endswith("/ready"):
            return b'{"status":"ready"}'
        elif argv[-1].endswith("/health"):
            build = dict(item.split("=", 1) for item in state["api"]["Config"]["Env"])[
                "BUILD_ID"
            ]
            return json.dumps({"build_id": build}).encode()
        elif argv[-1] == host.host["nginx_url"].rstrip("/") + "/":
            return b"fixture build-aaaaaaa"
        return b""

    monkeypatch.setattr(host, "_shell", shell)
    monkeypatch.setattr(host, "_run", run)
    monkeypatch.setattr(host, "_git", lambda *args: "")
    monkeypatch.setattr(
        host,
        "_image",
        lambda ref: next(
            v
            for k, v in built.items()
            if ref == v["Id"] or ref.startswith("bisq-release-" + k + ":")
        ),
    )
    return commands


@pytest.mark.parametrize(
    "host", [False, True, "distinct-relay", "web-only"], indirect=True
)
def test_complete_real_host_phase_sequence_with_fixture_commands(
    host, module, protocol, monkeypatch
):
    commands = install_phase_command_models(host, module, monkeypatch)
    state = host.fixture_state
    for phase in host.plan["phases"]:
        payload = (
            payload_for(phase)
            if phase.endswith(("_backup", "_restore"))
            else host.effect(phase, "f" * 64)
        )
        save_receipt(host, module, protocol, phase, payload)
        if phase != "resume_scheduler":
            assert host.active_marker.exists()
    result = host.verify_completion()
    assert result["fresh_runtime_verified"] and result["active_marker_retired"]
    assert not host.active_marker.exists()
    assert module.read_record(host.root / "completion.json")["complete"] is True
    assert state["scheduler"]["Id"] == "4" * 64
    assert state["scheduler"]["State"]["Paused"] is False
    # All builds precede the first switch; no API/web broad Compose invocation.
    actions = [name for name, _args in host.fixture_calls]
    assert actions.index("build") < actions.index("switch")
    assert actions.count("build") == len(host.plan["services"])
    assert actions.count("switch") == len(host.plan["services"])
    assert len([c for c in commands if c[:2] == ["docker", "unpause"]]) == 1
    if "api" in host.plan["services"]:
        proof = module.read_record(host.operation / "receipts/switch_api.json")[
            "payload"
        ]
        assert set(proof["consumers"]) == set(host._consumers("api"))
        assert all(
            state[name]["Image"] == state["api"]["Image"]
            for name in host._consumers("api")
        )
        api_switch = [
            args for action, args in host.fixture_calls if action == "switch"
        ][0]
        assert list(api_switch[1:]) == host._consumers("api")
    # A new lock owner's reconnect must reload every physical snapshot.
    host.expected.clear()
    host.preflight()
    assert set(host.expected) == set(
        name for service in host.plan["services"] for name in host._consumers(service)
    )
    host.verify_completion()
    if "matrix-alert-relay" in state:
        state["matrix-alert-relay"]["Mounts"][0]["RW"] = False
        with pytest.raises(module.JournalError, match="host_service_identity_changed"):
            host.verify_completion()


def failed_switch(
    host,
    module,
    protocol,
    monkeypatch,
    status="failed",
    *,
    builder_metadata=False,
    service="api",
):
    phase = "switch_" + service
    image = {
        "Id": "sha256:" + "a" * 64,
        "Config": {
            "Labels": (
                {"com.docker.compose.image.builder": "classic"}
                if builder_metadata
                else {}
            )
        },
    }
    built = payload_for("build")
    built["images"] = {name: built["images"][name] for name in host.plan["services"]}
    built["images"][service].update(
        image_id=image["Id"], image_inspect_sha256=module.digest(module.encode(image))
    )
    monkeypatch.setattr(host, "_build", lambda: built)
    host.effect("build", "f" * 64)
    for prior in host.plan["phases"][: host.plan["phases"].index(phase)]:
        save_receipt(
            host,
            module,
            protocol,
            prior,
            built if prior == "build" else payload_for(prior),
        )
    intent = {
        "phase": phase,
        "client_intent_sha256": "f" * 64,
        "baseline_sha256": host.baseline_sha256,
        "started_at": module.now(),
    }
    module.exclusive_record(host.root / f"{phase}.intent.json", intent)
    module.exclusive_record(
        host.root / f"{phase}.result.json",
        {
            "intent_sha256": module.digest(module.encode(intent)),
            "status": status,
            "code": "host_api_readiness",
        },
    )
    module.private_bytes(
        host.root / f"build_{service}.image.private.json",
        module.encode(image),
    )
    host.fixture_state[service]["Image"] = "sha256:" + "a" * 64
    host.fixture_state[service]["Config"]["Image"] = "sha256:" + "a" * 64
    host.fixture_state[service]["Config"]["Env"].reverse()
    for field in ("Dns", "DnsOptions", "DnsSearch"):
        host.fixture_state[service]["HostConfig"][field] = None
    host.fixture_state[service]["HostConfig"]["MaskedPaths"].reverse()
    host.fixture_state[service]["Config"]["Labels"][
        "com.docker.compose.version"
    ] = "2.40.1"
    if builder_metadata:
        host.fixture_state[service]["Config"]["Labels"][
            "com.docker.compose.image.builder"
        ] = "classic"
    host.fixture_state["scheduler"]["State"]["Paused"] = True
    host.pause_expected = True
    monkeypatch.setattr(host, "_image", lambda ref: {"Id": ref})
    return phase


@pytest.mark.parametrize("builder_metadata", [False, True])
def test_known_failed_switch_restores_only_original_image_and_retains_failure(
    host, module, protocol, monkeypatch, builder_metadata
):
    phase = failed_switch(
        host, module, protocol, monkeypatch, builder_metadata=builder_metadata
    )

    def shell(action, overlay, service, **kwargs):
        assert action == "switch" and service == "api"
        saved = module.private_json(overlay)
        assert saved["services"][service]["image"] == "sha256:" + "1" * 64
        host.fixture_state[service]["Image"] = saved["services"][service]["image"]
        host.fixture_state[service]["Config"]["Labels"].pop(
            "com.docker.compose.image.builder", None
        )

    monkeypatch.setattr(host, "_shell", shell)
    monkeypatch.setattr(host, "_configuration", lambda: None)
    monkeypatch.setattr(host, "_ready", lambda *args, **kwargs: None)
    result = host.restore_availability(phase)
    assert (
        result["status"] == "availability_restored"
        and result["rollout_complete"] is False
    )
    assert (
        module.read_record(host.root / "switch_api.result.json")["status"] == "failed"
    )
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    with pytest.raises(module.JournalError, match="record_already_exists"):
        host.restore_availability(phase)


def test_original_image_recovery_rejects_candidate_builder_before_readiness(
    host, module, protocol, monkeypatch
):
    phase = failed_switch(host, module, protocol, monkeypatch, builder_metadata=True)

    def shell(action, overlay, service, **kwargs):
        host.fixture_state[service]["Image"] = host.baseline["containers"][service][
            "Image"
        ]

    def unexpected_readiness(*args, **kwargs):
        pytest.fail("Unproven rollback metadata must be refused before readiness")

    monkeypatch.setattr(host, "_shell", shell)
    monkeypatch.setattr(host, "_configuration", lambda: None)
    monkeypatch.setattr(host, "_ready", unexpected_readiness)
    with pytest.raises(module.JournalError, match="host_builder_image"):
        host.restore_availability(phase)
    assert (
        module.read_record(host.root / "availability-recovery.result.json")["status"]
        == "failed"
    )
    assert (
        module.read_record(host.root / "switch_api.result.json")["status"] == "failed"
    )


@pytest.mark.parametrize("host", [False, True], indirect=True)
def test_uncertain_switch_is_never_restored_automatically(
    host, module, protocol, monkeypatch
):
    phase = failed_switch(host, module, protocol, monkeypatch, status="uncertain")
    with pytest.raises(module.JournalError, match="host_recovery_not_known_failure"):
        host.restore_availability(phase)
    assert not (host.root / "availability-recovery.intent.json").exists()


def test_global_marker_blocks_other_plan_and_legacy_caller(host, module, monkeypatch):
    lock = importlib.import_module("lib.lifecycle_lock")
    host._marker(create=True)
    monkeypatch.delenv("BISQ_SUPPORT_DEPLOYMENT_PLAN_SHA256", raising=False)
    with pytest.raises(lock.LifecycleLockError):
        lock.verify_active_operation(host.install)
    monkeypatch.setenv("BISQ_SUPPORT_DEPLOYMENT_PLAN_SHA256", "e" * 64)
    with pytest.raises(lock.LifecycleLockError):
        lock.verify_active_operation(host.install)
    monkeypatch.setenv(
        "BISQ_SUPPORT_DEPLOYMENT_PLAN_SHA256", module.digest(module.encode(host.plan))
    )
    lock.verify_active_operation(host.install)
    marker_before = host.active_marker.read_bytes()
    host.plan["source"]["candidate_commit"] = "e" * 40
    with pytest.raises(module.JournalError, match="host_other_operation_active"):
        host._marker()
    assert host.active_marker.read_bytes() == marker_before


def test_protected_identity_and_trial_rows_hash_without_exporting_content(
    host, module, monkeypatch
):
    import sqlite3

    data = host.install / "api/data"
    data.mkdir(parents=True)
    (data / "matrix_session.json").write_text('{"access_token":"private fixture"}')
    (data / "matrix_polling_state.json").write_text('{"since_token":"private cursor"}')
    with closing(sqlite3.connect(data / "escalations.db")) as db:
        db.execute(
            "CREATE TABLE escalations(id INTEGER, channel TEXT, question TEXT, channel_metadata TEXT)"
        )
        db.execute(
            "INSERT INTO escalations VALUES(1, 'matrix', 'private question', NULL)"
        )
        db.execute(
            "CREATE TABLE matrix_context_attempts(escalation_id INTEGER, reserved_at TEXT)"
        )
        db.execute("INSERT INTO matrix_context_attempts VALUES(1, 'fixture')")
        db.commit()
    first = module.DeploymentHost._preserved_data(host, host.fixture_state)
    assert b"private" not in module.encode(first)
    with closing(sqlite3.connect(data / "escalations.db")) as db:
        db.execute("UPDATE matrix_context_attempts SET reserved_at='changed'")
        db.commit()
    assert module.DeploymentHost._preserved_data(host, host.fixture_state) != first


def test_exported_canonical_acquire_uses_captured_marker_helper(tmp_path, module):
    install = tmp_path / "install"
    control = install / "failed_updates/disaster-recovery"
    control.mkdir(parents=True, mode=0o700)
    marker = {
        "schema": "deployment-active-v1",
        "plan_sha256": "a" * 64,
        "profile_sha256": "b" * 64,
        "operation": "/fixture/operation",
    }
    module.exclusive_record(control / "deployment-active.json", marker)
    # Routing fixture only: real Linux flock behavior is tested separately.
    script = 'source "$1"; flock() { return 0; }; export -f flock; bash -uc \'setup_colors; acquire_production_lifecycle_lock "$1"\' fixture "$2"'
    env = os.environ.copy()
    env["BISQ_SUPPORT_DEPLOYMENT_PLAN_SHA256"] = "a" * 64
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "fixture",
            str(ROOT / "scripts/lib/common.sh"),
            str(install),
        ],
        env=env,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    env["BISQ_SUPPORT_DEPLOYMENT_PLAN_SHA256"] = "c" * 64
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "fixture",
            str(ROOT / "scripts/lib/common.sh"),
            str(install),
        ],
        env=env,
        capture_output=True,
    )
    assert result.returncode != 0
    assert b"incomplete deployment" in result.stderr
    assert b"unbound" not in result.stderr


@pytest.mark.parametrize(
    "metadata,accepted",
    [
        (
            {
                "response_kind": "public_context",
                "context_status": "preparing",
                "model_call_status": "not_started",
            },
            False,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "preparing",
                "model_call_status": "reserved",
            },
            False,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "delivery_pending",
                "model_call_status": "completed",
            },
            False,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "awaiting_review",
                "model_call_status": "completed",
            },
            False,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "delivery_uncertain",
                "model_call_status": "reserved",
            },
            False,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "needs_human",
                "model_call_status": "outcome_unknown",
            },
            False,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "delivery_uncertain",
                "model_call_status": "completed",
                "context_trial_id": "closed-fixture",
            },
            True,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "needs_human",
                "model_call_status": "completed",
            },
            True,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "deferred",
                "model_call_status": "not_started",
            },
            True,
        ),
        (
            {
                "response_kind": "public_context",
                "context_status": "delivered",
                "model_call_status": "completed",
            },
            True,
        ),
        ({"context_status": None, "model_call_status": "reserved"}, False),
        ({"context_trial_id": "", "model_call_status": "reserved"}, False),
        ({"response_kind": "public_context"}, False),
        ({"room_id": "ordinary fixture"}, True),
    ],
)
def test_context_drain_proof_uses_actual_flat_metadata_and_preserves_terminal_rows(
    host, module, metadata, accepted
):
    import sqlite3

    data = host.install / "api/data"
    data.mkdir(parents=True)
    database = data / "escalations.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            "CREATE TABLE escalations(id INTEGER, channel TEXT, channel_metadata TEXT)"
        )
        db.execute(
            "INSERT INTO escalations VALUES(1, 'matrix', ?)", (json.dumps(metadata),)
        )
        db.commit()
    before = database.read_bytes()
    if accepted:
        result = module.DeploymentHost._preserved_data(host, host.fixture_state)
        assert result["tables"]["matrix_cases"]["count"] == 1
    else:
        with pytest.raises(module.JournalError, match="host_context_work_unsettled"):
            module.DeploymentHost._preserved_data(host, host.fixture_state)
    assert database.read_bytes() == before


def test_context_drain_proof_refuses_uninspectable_legacy_schema(host, module):
    import sqlite3

    data = host.install / "api/data"
    data.mkdir(parents=True)
    with closing(sqlite3.connect(data / "escalations.db")) as db:
        db.execute("CREATE TABLE escalations(id INTEGER, channel TEXT)")
        db.commit()
    with pytest.raises(module.JournalError, match="host_history_schema"):
        module.DeploymentHost._preserved_data(host, host.fixture_state)


@pytest.mark.parametrize(
    "metadata",
    [
        "{broken",
        "null",
        "[]",
        '{"context_status":{},"model_call_status":"reserved"}',
        '{"context_status":"unknown-phase","model_call_status":"completed"}',
    ],
)
def test_context_drain_proof_refuses_malformed_or_unknown_metadata(
    host, module, metadata
):
    import sqlite3

    data = host.install / "api/data"
    data.mkdir(parents=True)
    with closing(sqlite3.connect(data / "escalations.db")) as db:
        db.execute(
            "CREATE TABLE escalations(id INTEGER, channel TEXT, channel_metadata TEXT)"
        )
        db.execute("INSERT INTO escalations VALUES(1, 'matrix', ?)", (metadata,))
        db.commit()
    with pytest.raises(
        module.JournalError, match="host_context_(metadata|work_unsettled)"
    ):
        module.DeploymentHost._preserved_data(host, host.fixture_state)


@pytest.mark.parametrize("host", [False, True], indirect=True)
@pytest.mark.parametrize(
    "fault", ["scope", "config", "unknown_runtime", "unknown_config"]
)
def test_image_consumer_preflight_refuses_ambiguous_topology_before_effects(
    host, module, monkeypatch, fault
):
    state = host.fixture_state
    config = json.loads(host._shell("config"))
    if fault == "scope":
        host.approval["image_consumers"]["api"] = (
            ["api"] if "matrix-alert-relay" in state else ["api", "matrix-alert-relay"]
        )
        code = "host_consumer_scope"
    elif fault == "config":
        if "matrix-alert-relay" not in state:
            state["matrix-alert-relay"] = container(
                "matrix-alert-relay", "5", host.install
            )
            state["matrix-alert-relay"]["Image"] = state["api"]["Image"]
            config["services"]["matrix-alert-relay"] = copy.deepcopy(
                config["services"]["api"]
            )
            host.approval["image_consumers"]["api"].append("matrix-alert-relay")
        config["services"]["matrix-alert-relay"]["image"] = "another-image"
        code = "host_consumer_image"
    else:
        if fault == "unknown_runtime":
            state["nginx"]["Image"] = state["api"]["Image"]
        else:
            config["services"]["nginx"]["image"] = config["services"]["api"]["image"]
        code = "host_unknown_image_consumer"
    # A fresh synthetic preflight must reject before persisting a baseline or intent.
    (host.root / "baseline.private.json").unlink()
    host.baseline = host.baseline_sha256 = None
    original_shell = host._shell
    monkeypatch.setattr(
        host,
        "_shell",
        lambda action, *args, **kw: (
            module.encode(config)
            if action == "config"
            else original_shell(action, *args, **kw)
        ),
    )
    with pytest.raises(module.JournalError, match=code):
        host.preflight()
    assert not (host.root / "baseline.private.json").exists()
    assert not list(host.root.glob("*.intent.json"))


@pytest.mark.parametrize("host", [True], indirect=True)
@pytest.mark.parametrize("fault", ["readiness", "image", "mount", "config"])
def test_relay_failure_prevents_switch_success_and_smokes(
    host, module, protocol, monkeypatch, fault
):
    install_phase_command_models(host, module, monkeypatch)
    original_shell, original_run = host._shell, host._run

    def shell(action, *args, **kwargs):
        result = original_shell(action, *args, **kwargs)
        if action == "switch":
            relay = host.fixture_state["matrix-alert-relay"]
            if fault == "image":
                relay["Image"] = "sha256:" + "9" * 64
            elif fault == "mount":
                relay["Mounts"][0]["RW"] = False
            elif fault == "config":
                relay["Config"]["Cmd"] = ["different-entrypoint"]
        return result

    def run(argv, *args, **kwargs):
        if fault == "readiness" and argv[-1] == "http://localhost:8000/ready":
            return b'{"status":"not-ready"}'
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_shell", shell)
    monkeypatch.setattr(host, "_run", run)
    for phase in host.plan["phases"][: host.plan["phases"].index("switch_api")]:
        payload = (
            payload_for(phase)
            if phase.endswith(("_backup", "_restore"))
            else host.effect(phase, "f" * 64)
        )
        save_receipt(host, module, protocol, phase, payload)
    with pytest.raises(module.JournalError):
        host.effect("switch_api", "f" * 64)
    assert (
        module.read_record(host.root / "switch_api.result.json")["status"] == "failed"
    )
    assert not list(host.root.glob("smoke_*.intent.json"))
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    assert not (host.root / "switch_matrix-alert-relay.container.private.json").exists()


@pytest.mark.parametrize("host", [True, "distinct-relay"], indirect=True)
@pytest.mark.parametrize(
    "changed", [["api"], ["matrix-alert-relay"], ["api", "matrix-alert-relay"]]
)
def test_known_failed_coupled_switch_restores_both_even_after_partial_recreate(
    host, module, protocol, monkeypatch, changed
):
    phase = failed_switch(host, module, protocol, monkeypatch, builder_metadata=True)
    for name in host._consumers("api"):
        host.fixture_state[name] = copy.deepcopy(host.baseline["containers"][name])
        if name in changed:
            host.fixture_state[name]["Image"] = "sha256:" + "a" * 64
            host.fixture_state[name]["Config"]["Labels"][
                "com.docker.compose.image.builder"
            ] = "classic"
    switches, ready = [], []

    def shell(action, overlay, *consumers, **kwargs):
        assert action == "switch"
        switches.append(consumers)
        saved = module.private_json(overlay)
        assert set(saved["services"]) == set(host._consumers("api"))
        for name in consumers:
            host.fixture_state[name] = copy.deepcopy(host.baseline["containers"][name])
            assert saved["services"][name]["image"] == host.fixture_state[name]["Image"]

    monkeypatch.setattr(host, "_shell", shell)
    monkeypatch.setattr(host, "_configuration", lambda: None)
    monkeypatch.setattr(
        host, "_ready", lambda name, *_args, **_kwargs: ready.append(name)
    )
    result = host.restore_availability(phase)
    assert switches == [("api", "matrix-alert-relay")]
    assert ready == ["api", "matrix-alert-relay"]
    assert set(result["consumers"]) == set(ready)
    assert all(
        item["image_id"] == host.baseline["containers"][name]["Image"]
        for name, item in result["consumers"].items()
    )
    assert result["rollout_complete"] is False
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    with pytest.raises(module.JournalError, match="record_already_exists"):
        host.restore_availability(phase)


@pytest.mark.parametrize("host", [True], indirect=True)
def test_coupled_rollback_cannot_claim_success_if_relay_remains_candidate(
    host, module, protocol, monkeypatch
):
    phase = failed_switch(host, module, protocol, monkeypatch)
    host.fixture_state["matrix-alert-relay"]["Image"] = "sha256:" + "a" * 64

    def shell(*args, **kwargs):
        host.fixture_state["api"] = copy.deepcopy(host.baseline["containers"]["api"])

    monkeypatch.setattr(host, "_shell", shell)
    monkeypatch.setattr(host, "_configuration", lambda: None)
    monkeypatch.setattr(
        host,
        "_ready",
        lambda *_args, **_kwargs: pytest.fail("partial rollback is not ready"),
    )
    with pytest.raises(module.JournalError, match="host_running_image"):
        host.restore_availability(phase)
    result = module.read_record(host.root / "availability-recovery.result.json")
    assert result["status"] == "failed"
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True


def test_fixed_shell_adapter_couples_only_the_exact_api_relay_group(tmp_path):
    script = tmp_path / "deployment_host.sh"
    script.write_bytes((ROOT / "scripts/lib/deployment_host.sh").read_bytes())
    (tmp_path / "common.sh").write_text("""
setup_colors() { :; }
source_deploy_paths() { :; }
pin_existing_compose_project() { :; }
run_docker_compose() { printf '%s\\n' "$@"; }
""")
    (tmp_path / "docker-utils.sh").write_text("")
    (tmp_path / "git-utils.sh").write_text("")
    prefix = [
        "bash",
        str(script),
        "switch",
        "/fixture/install",
        "fixture",
        "/fixture/overlay",
    ]
    for group in [["api"], ["web"], ["api", "matrix-alert-relay"]]:
        result = subprocess.run(
            prefix + group, capture_output=True, check=True, text=True
        )
        assert result.stdout.splitlines()[-len(group) :] == group
        assert result.stdout.splitlines().count("up") == 1
    for group in [
        ["matrix-alert-relay"],
        ["api", "web"],
        ["api", "matrix-alert-relay", "web"],
        ["--all"],
        ["api matrix-alert-relay"],
        ["matrix-alert-relay", "api"],
    ]:
        result = subprocess.run(prefix + group, capture_output=True)
        assert result.returncode != 0 and not result.stdout


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
def test_capture_resume_changed_api_ip_refreshes_proxy_once(
    host, module, protocol, monkeypatch
):
    commands = install_phase_command_models(host, module, monkeypatch)
    for phase in ("build", "pause_scheduler"):
        save_receipt(host, module, protocol, phase, host.effect(phase, "f" * 64))
    api = host.fixture_state["api"]
    original = module.immutable(api)
    api["NetworkSettings"] = {"Networks": {"fixture": {"IPAddress": "192.0.2.22"}}}
    assert module.immutable(api) == original
    assert host.baseline["old_build_ids"]["api"] == "build-ccccccc"
    base = host._run
    stale = [True]
    observed_routes = []

    def run(argv, label, *args, **kwargs):
        if argv[-1].endswith("/api/health"):
            observed_routes.append(argv)
            if stale[0]:
                stale[0] = False
                raise module.HostCommandError("old_worker_upstream_unavailable")
        return base(argv, label, *args, **kwargs)

    monkeypatch.setattr(host, "_run", run)
    host.verify_backup_resumption("prechange_backup", "f" * 64, module.now())
    reloads = [c for c in commands if c[-3:] == ["nginx", "-s", "reload"]]
    config_checks = [c for c in commands if c[-2:] == ["nginx", "-t"]]
    assert len(reloads) == len(config_checks) == 1
    assert len(observed_routes) == 2
    assert commands.index(config_checks[0]) < commands.index(reloads[0])
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    with pytest.raises(module.JournalError, match="record_already_exists"):
        host.verify_backup_resumption("prechange_backup", "f" * 64, module.now())
    assert len([c for c in commands if c[-3:] == ["nginx", "-s", "reload"]]) == 1


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
@pytest.mark.parametrize("fault", ["config", "reload", "route"])
def test_capture_route_failure_keeps_scheduler_held_and_reload_once(
    host, module, protocol, monkeypatch, fault
):
    commands = install_phase_command_models(host, module, monkeypatch)
    for phase in ("build", "pause_scheduler"):
        save_receipt(host, module, protocol, phase, host.effect(phase, "f" * 64))
    base = host._run
    clock = iter([0, 0, 100])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))

    def run(argv, label, *args, **kwargs):
        bad = (
            (fault == "config" and argv[-2:] == ["nginx", "-t"])
            or (fault == "reload" and argv[-3:] == ["nginx", "-s", "reload"])
            or (fault == "route" and argv[-1].endswith("/api/health"))
        )
        if bad:
            commands.append(argv)
            raise module.HostCommandError("route_fault", uncertain=fault == "reload")
        return base(argv, label, *args, **kwargs)

    monkeypatch.setattr(host, "_run", run)
    with pytest.raises(module.JournalError):
        host.verify_backup_resumption("prechange_backup", "f" * 64, module.now())
    outcome = module.read_record(
        host.root / "backup-routes/prechange_backup.result.json"
    )
    assert outcome["status"] == ("uncertain" if fault == "reload" else "failed")
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    assert not (host.operation / "receipts/prechange_backup.json").exists()
    assert len([c for c in commands if c[-3:] == ["nginx", "-s", "reload"]]) == (
        0 if fault == "config" else 1
    )


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
@pytest.mark.parametrize("stage", ["resume", "completion"])
def test_web_only_api_route_failure_blocks_resume_or_final_completion(
    host, module, protocol, monkeypatch, stage
):
    commands = install_phase_command_models(host, module, monkeypatch)
    for phase in host.plan["phases"]:
        if stage == "resume" and phase == "resume_scheduler":
            break
        payload = (
            payload_for(phase)
            if phase.endswith(("_backup", "_restore"))
            else host.effect(phase, "f" * 64)
        )
        save_receipt(host, module, protocol, phase, payload)
    base = host._run

    def run(argv, label, *args, **kwargs):
        if argv[-1].endswith("/api/health"):
            commands.append(argv)
            return b'{"build_id":"build-deadbee"}'
        return base(argv, label, *args, **kwargs)

    monkeypatch.setattr(host, "_run", run)
    before = len(commands)
    with pytest.raises(module.JournalError, match="host_nginx_api_build"):
        if stage == "resume":
            host.effect("resume_scheduler", "f" * 64)
        else:
            host.verify_completion()
    assert not any(
        c[-3:] == ["nginx", "-s", "reload"] or c[:2] == ["docker", "unpause"]
        for c in commands[before:]
    )
    assert not (host.root / "completion.json").exists()
    assert host.active_marker.exists()
    assert host.fixture_state["scheduler"]["State"]["Paused"] is (stage == "resume")


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
def test_backup_route_deadline_uses_capture_start_without_double_subtraction(
    host, module, monkeypatch
):
    instant = datetime.now(timezone.utc)
    started = (instant - timedelta(seconds=10)).isoformat()
    host.approval["deadline"] = (instant + timedelta(seconds=20)).isoformat()
    host.pause_expected = True
    host.fixture_state["scheduler"]["State"]["Paused"] = True
    monkeypatch.setattr(host, "_prefix", lambda _phase: None)
    observed = []
    monkeypatch.setattr(
        host, "_api_ready", lambda *_args, **_kwargs: observed.append(host.effect_until)
    )
    host.verify_backup_resumption("prechange_backup", "f" * 64, started)
    assert observed == [module.timestamp(host.approval["deadline"])]
    assert host.effect_until is None


@pytest.mark.parametrize("body", [b"[]", b"null", b'"invalid"'])
def test_final_api_route_rejects_nonobject_without_reload(
    host, module, monkeypatch, body
):
    calls = []
    monkeypatch.setattr(
        host, "_run", lambda argv, *_args, **_kwargs: calls.append(argv) or body
    )
    with pytest.raises(module.JournalError, match="host_nginx_api_build"):
        host._api_route("build-ccccccc")
    assert len(calls) == 1
    assert calls[0][0] == "curl"


def prepare_route_switch(host, module, protocol, monkeypatch):
    commands = install_phase_command_models(host, module, monkeypatch)
    service = "web" if host.plan["services"] == ["web"] else "api"
    target = "switch_" + service
    for phase in host.plan["phases"][: host.plan["phases"].index(target)]:
        payload = (
            payload_for(phase)
            if phase.endswith(("_backup", "_restore"))
            else host.effect(phase, "f" * 64)
        )
        save_receipt(host, module, protocol, phase, payload)
    return service, target, commands


@pytest.mark.parametrize("host", [True, "distinct-relay"], indirect=True)
def test_coupled_switch_accepts_only_relay_bind_permutation_once(
    host, module, protocol, monkeypatch
):
    # Reproduce the observed two-entry relay permutation without private paths.
    binds = ["/fixture/relay-state:/data:rw", "/fixture/relay-secrets:/run/secrets:ro"]
    mounts = [
        {"Source": "/fixture/relay-state", "Destination": "/data", "RW": True},
        {
            "Source": "/fixture/relay-secrets",
            "Destination": "/run/secrets",
            "RW": False,
        },
    ]
    for relay in (
        host.baseline["containers"]["matrix-alert-relay"],
        host.fixture_state["matrix-alert-relay"],
    ):
        relay["HostConfig"]["Binds"] = copy.deepcopy(binds)
        relay["Mounts"] = copy.deepcopy(mounts)
    _, phase, commands = prepare_route_switch(host, module, protocol, monkeypatch)
    shell = host._shell

    def permute_relay(action, *args, **kwargs):
        result = shell(action, *args, **kwargs)
        if action == "switch":
            relay = host.fixture_state["matrix-alert-relay"]
            relay["HostConfig"]["Binds"].reverse()
            relay["Mounts"].reverse()
        return result

    monkeypatch.setattr(host, "_shell", permute_relay)
    payload = host.effect(phase, "f" * 64)
    save_receipt(host, module, protocol, phase, payload)
    assert set(payload["consumers"]) == {"api", "matrix-alert-relay"}
    assert all(item["ready"] for item in payload["consumers"].values())
    assert payload["nginx_routing_verified"] is True
    assert (
        host.fixture_state["matrix-alert-relay"]["HostConfig"]["Binds"] == binds[::-1]
    )
    switches = [args[1:] for action, args in host.fixture_calls if action == "switch"]
    assert switches == [("api", "matrix-alert-relay")]
    assert len([c for c in commands if c[-3:] == ["nginx", "-s", "reload"]]) == 1
    assert any(c[-1] == "http://localhost:8000/ready" for c in commands)
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    assert not list(host.root.glob("smoke_*.intent.json"))
    assert not (host.root / "availability-recovery.intent.json").exists()
    assert host.verify_preservation()["preserved"] is True
    with pytest.raises(
        module.JournalError, match="host_phase_order|host_phase_repeated"
    ):
        host.effect(phase, "e" * 64)
    assert [action for action, _args in host.fixture_calls].count("switch") == 1


@pytest.mark.parametrize("host", [False, "web-only"], indirect=True)
@pytest.mark.parametrize("fault", ["stale", "unavailable", "malformed", "status_only"])
def test_switch_waits_for_route_convergence_without_repeating_effects(
    host, module, protocol, monkeypatch, fault
):
    service, phase, commands = prepare_route_switch(host, module, protocol, monkeypatch)
    previous = host._run
    routes = []
    url = host.host["nginx_url"].rstrip("/") + (
        "/api/health" if service == "api" else "/"
    )

    def run(argv, *args, **kwargs):
        if argv[0] == "curl" and argv[-1] == url:
            routes.append(argv)
            if len(routes) == 1:
                if fault == "unavailable":
                    raise module.HostCommandError("old_worker_upstream_unavailable")
                if fault == "status_only":
                    return b'{"status":"healthy"}'
                return (
                    b'{"build_id":"build-ccccccc"}' if fault == "stale" else b"not-json"
                )
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_run", run)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    result = host.effect(phase, "f" * 64)
    assert result["ready"] and result["nginx_routing_verified"]
    assert len(routes) == 2
    assert len([c for c in commands if c[-3:] == ["nginx", "-s", "reload"]]) == 1
    assert len([c for c in commands if c[-2:] == ["nginx", "-t"]]) == 1
    assert [action for action, _args in host.fixture_calls].count("switch") == 1
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    assert not list(host.root.glob("smoke_*.intent.json"))
    assert (
        module.read_record(host.root / f"{phase}.result.json")["status"] == "succeeded"
    )


@pytest.mark.parametrize("host", [False, "web-only"], indirect=True)
@pytest.mark.parametrize("fault", ["stale", "unavailable", "status_only"])
def test_switch_route_timeout_preserves_failure_and_never_repeats_effect(
    host, module, protocol, monkeypatch, fault
):
    service, phase, commands = prepare_route_switch(host, module, protocol, monkeypatch)
    previous = host._run
    routes = []
    clock = [0.0]
    url = host.host["nginx_url"].rstrip("/") + (
        "/api/health" if service == "api" else "/"
    )

    def run(argv, *args, **kwargs):
        if argv[0] == "curl" and argv[-1] == url:
            routes.append(argv)
            if fault == "unavailable":
                raise module.HostCommandError("route_unavailable")
            if fault == "status_only":
                return b'{"status":"healthy"}'
            return b'{"build_id":"build-ccccccc"}'
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_run", run)
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: clock.__setitem__(0, 60))
    with pytest.raises(
        module.JournalError, match=f"host_nginx_{service}_route_unavailable"
    ):
        host.effect(phase, "f" * 64)
    assert len(routes) == 1
    assert len([c for c in commands if c[-3:] == ["nginx", "-s", "reload"]]) == 1
    assert [action for action, _args in host.fixture_calls].count("switch") == 1
    assert module.read_record(host.root / f"{phase}.result.json")["status"] == "failed"
    assert not (host.operation / "receipts" / f"{phase}.json").exists()
    assert not list(host.root.glob("smoke_*.intent.json"))
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    assert host.active_marker.exists()
    with pytest.raises(module.JournalError):
        host.effect(phase, "f" * 64)
    assert [action for action, _args in host.fixture_calls].count("switch") == 1


@pytest.mark.parametrize("host", [False, "web-only"], indirect=True)
@pytest.mark.parametrize("fault", ["stale", "unavailable", "status_only"])
@pytest.mark.parametrize("recovers", [False, True])
def test_availability_restoration_waits_once_for_old_route_and_retains_failed_rollout(
    host, module, protocol, monkeypatch, fault, recovers
):
    service = "web" if host.plan["services"] == ["web"] else "api"
    phase = failed_switch(host, module, protocol, monkeypatch, service=service)
    failed_bytes = (host.root / f"{phase}.result.json").read_bytes()
    previous = host._run
    commands, switches, routes = [], [], []
    clock = [0.0]
    url = host.host["nginx_url"].rstrip("/") + (
        "/api/health" if service == "api" else "/"
    )

    def shell(action, overlay, *consumers, **kwargs):
        if action == "switch":
            switches.append(consumers)
            for name in consumers:
                host.fixture_state[name] = copy.deepcopy(
                    host.baseline["containers"][name]
                )
        else:
            assert action == "health"

    def run(argv, *args, **kwargs):
        commands.append(argv)
        if argv[-2:] == ["nginx", "-t"] or argv[-3:] == ["nginx", "-s", "reload"]:
            return b""
        if argv[0] == "curl" and argv[-1] == url:
            routes.append(argv)
            if not recovers or len(routes) == 1:
                if fault == "unavailable":
                    raise module.HostCommandError("old_worker_upstream_unavailable")
                if fault == "status_only":
                    return b'{"status":"healthy"}'
                return b'{"build_id":"build-aaaaaaa"}'
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_shell", shell)
    monkeypatch.setattr(host, "_run", run)
    monkeypatch.setattr(host, "_configuration", lambda: None)
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        module.time,
        "sleep",
        lambda _seconds: clock.__setitem__(0, clock[0] + (0.2 if recovers else 60)),
    )
    if recovers:
        result = host.restore_availability(phase)
        assert result["status"] == "availability_restored"
        assert result["rollout_complete"] is False
    else:
        with pytest.raises(
            module.JournalError, match=f"host_nginx_{service}_route_unavailable"
        ):
            host.restore_availability(phase)
        assert (
            module.read_record(host.root / "availability-recovery.result.json")[
                "status"
            ]
            == "failed"
        )
    assert len(routes) == (2 if recovers else 1)
    assert switches == [(service,)]
    assert len([c for c in commands if c[-3:] == ["nginx", "-s", "reload"]]) == 1
    assert (host.root / f"{phase}.result.json").read_bytes() == failed_bytes
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True
    assert not list(host.root.glob("smoke_*.intent.json"))
    with pytest.raises(module.JournalError, match="record_already_exists"):
        host.restore_availability(phase)
    assert switches == [(service,)]


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
def test_final_web_route_fails_immediately_without_reload_or_completion(
    host, module, protocol, monkeypatch
):
    commands = install_phase_command_models(host, module, monkeypatch)
    for phase in host.plan["phases"]:
        payload = (
            payload_for(phase)
            if phase.endswith(("_backup", "_restore"))
            else host.effect(phase, "f" * 64)
        )
        save_receipt(host, module, protocol, phase, payload)
    previous = host._run
    routes = []
    before = len(commands)

    def run(argv, *args, **kwargs):
        if argv[0] == "curl" and argv[-1] == host.host["nginx_url"].rstrip("/") + "/":
            routes.append(argv)
            return b"fixture build-ccccccc"
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_run", run)
    monkeypatch.setattr(
        module.time, "sleep", lambda _seconds: pytest.fail("final check must not wait")
    )
    with pytest.raises(module.JournalError, match="host_nginx_web_build"):
        host.verify_completion()
    assert len(routes) == 1
    assert not any(c[-3:] == ["nginx", "-s", "reload"] for c in commands[before:])
    assert not (host.root / "completion.json").exists()
    assert host.active_marker.exists()


@pytest.mark.parametrize("service", ["api", "web"])
def test_route_wait_stops_at_effect_deadline_before_readiness_budget(
    host, module, monkeypatch, service
):
    instant = datetime.now(timezone.utc)
    elapsed = [0.0]
    calls = []
    host.effect_until = instant + timedelta(seconds=3)

    class Runner:
        def run(self, argv, label, timeout, **kwargs):
            calls.append((argv, timeout))
            return b'{"build_id":"build-aaaaaaa"}'

    monkeypatch.setattr(host, "runner", Runner())
    monkeypatch.setattr(host, "_run", module.DeploymentHost._run.__get__(host))
    monkeypatch.setattr(
        module, "now", lambda: (instant + timedelta(seconds=elapsed[0])).isoformat()
    )
    monkeypatch.setattr(module.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(
        module.time, "sleep", lambda _seconds: elapsed.__setitem__(0, 3.0)
    )
    with pytest.raises(module.JournalError, match="host_deadline"):
        getattr(host, f"_{service}_route")("build-ccccccc", wait=True)
    assert len(calls) == 1
    assert calls[0][1] == 3


@pytest.mark.parametrize("host", [False, "web-only"], indirect=True)
@pytest.mark.parametrize("fault", ["config", "reload"])
def test_switch_does_not_retry_failed_nginx_command_or_start_route_wait(
    host, module, protocol, monkeypatch, fault
):
    _service, phase, commands = prepare_route_switch(
        host, module, protocol, monkeypatch
    )
    previous = host._run
    attempts = []

    def run(argv, *args, **kwargs):
        attempts.append(argv)
        if (fault == "config" and argv[-2:] == ["nginx", "-t"]) or (
            fault == "reload" and argv[-3:] == ["nginx", "-s", "reload"]
        ):
            raise module.HostCommandError("nginx_fault", uncertain=fault == "reload")
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_run", run)
    monkeypatch.setattr(
        module.time,
        "sleep",
        lambda _seconds: pytest.fail("nginx commands must not retry"),
    )
    with pytest.raises(module.HostCommandError, match="nginx_fault"):
        host.effect(phase, "f" * 64)
    assert len([c for c in attempts if c[-2:] == ["nginx", "-t"]]) == 1
    assert len([c for c in attempts if c[-3:] == ["nginx", "-s", "reload"]]) == (
        fault == "reload"
    )
    assert not any(c[0] == "curl" for c in attempts)
    assert module.read_record(host.root / f"{phase}.result.json")["status"] == (
        "uncertain" if fault == "reload" else "failed"
    )
    assert host.fixture_state["scheduler"]["State"]["Paused"] is True


def test_nginx_master_restart_cannot_hide_as_same_container(host, module):
    host.fixture_state["nginx"]["State"]["Pid"] += 1
    with pytest.raises(module.JournalError, match="host_nginx_process_changed"):
        host.verify_preservation()


def tracked_build_only_web_config(host):
    import yaml

    config = json.loads(host._shell("config"))
    web = yaml.safe_load((ROOT / "docker/docker-compose.yml").read_text())["services"][
        "web"
    ]
    assert "image" not in web and web["build"]["dockerfile"] == "docker/web/Dockerfile"
    # `compose config` resolves the tracked relative context; it keeps image absent.
    web["build"]["context"] = str(host.install)
    config["services"]["web"] = web
    return config


def reset_preflight_config(host, module, monkeypatch, config):
    (host.root / "baseline.private.json").unlink()
    host.baseline = host.baseline_sha256 = None
    original_shell = host._shell
    monkeypatch.setattr(
        host,
        "_shell",
        lambda action, *args, **kw: (
            module.encode(config)
            if action == "config"
            else original_shell(action, *args, **kw)
        ),
    )


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
def test_tracked_build_only_web_completes_immutable_switch_and_reconnect(
    host, module, protocol, monkeypatch
):
    config = tracked_build_only_web_config(host)
    reset_preflight_config(host, module, monkeypatch, config)
    host.preflight()
    baseline = (host.root / "baseline.private.json").read_bytes()
    host.preflight()
    assert (host.root / "baseline.private.json").read_bytes() == baseline
    commands = install_phase_command_models(host, module, monkeypatch)
    for phase in host.plan["phases"]:
        payload = (
            payload_for(phase)
            if phase.endswith(("_backup", "_restore"))
            else host.effect(phase, "f" * 64)
        )
        save_receipt(host, module, protocol, phase, payload)
    assert host.verify_completion()["fresh_runtime_verified"]
    for operation in ["build_web", "switch_web"]:
        overlay = module.read_record(host.root / (operation + ".compose.json"))
        assert set(overlay["services"]) == {"web"}
        assert overlay["services"]["web"]["pull_policy"] == "never"
    assert (
        module.read_record(host.root / "switch_web.compose.json")["services"]["web"][
            "image"
        ]
        == host.fixture_state["web"]["Image"]
    )
    assert host.fixture_state["api"]["Id"] == "1" * 64
    assert not any(c[:2] == ["docker", "run"] and "smoke" in str(c) for c in commands)
    host.expected.clear()
    host.preflight()
    assert set(host.expected) == {"web"}
    host.verify_completion()


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
@pytest.mark.parametrize(
    "fault", ["shared_immutable", "explicit_reference", "container_reference"]
)
def test_build_only_web_unknown_consumers_refuse_before_baseline_or_effect(
    host, module, monkeypatch, fault
):
    config = tracked_build_only_web_config(host)
    if fault == "shared_immutable":
        host.fixture_state["nginx"]["Image"] = host.fixture_state["web"]["Image"]
    elif fault == "explicit_reference":
        config["services"]["nginx"]["image"] = host.fixture_state["web"]["Config"][
            "Image"
        ]
    else:
        host.fixture_state["nginx"]["Config"]["Image"] = host.fixture_state["web"][
            "Config"
        ]["Image"]
    reset_preflight_config(host, module, monkeypatch, config)
    with pytest.raises(module.JournalError, match="host_unknown_image_consumer"):
        host.preflight()
    assert not (host.root / "baseline.private.json").exists()
    assert not list(host.root.glob("*.intent.json"))


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
@pytest.mark.parametrize("value", [None, "", " ", [], {}])
def test_explicit_invalid_web_image_cannot_masquerade_as_omission(
    host, module, monkeypatch, value
):
    config = tracked_build_only_web_config(host)
    config["services"]["web"]["image"] = value
    reset_preflight_config(host, module, monkeypatch, config)
    with pytest.raises(module.JournalError, match="host_consumer_image"):
        host.preflight()
    assert not (host.root / "baseline.private.json").exists()


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
@pytest.mark.parametrize(
    "build", [None, "..", {}, {"context": None}, {"context": ""}, {"context": " "}]
)
def test_omitted_web_image_requires_normalized_nonempty_build_context(
    host, module, monkeypatch, build
):
    config = tracked_build_only_web_config(host)
    config["services"]["web"]["build"] = build
    reset_preflight_config(host, module, monkeypatch, config)
    with pytest.raises(module.JournalError, match="host_consumer_image"):
        host.preflight()
    assert not (host.root / "baseline.private.json").exists()


@pytest.mark.parametrize("host", [False, True], indirect=True)
def test_api_and_relay_still_require_explicit_shared_image_reference(
    host, module, monkeypatch
):
    config = json.loads(host._shell("config"))
    del config["services"]["api"]["image"]
    config["services"]["api"]["build"] = {"context": str(host.install)}
    reset_preflight_config(host, module, monkeypatch, config)
    with pytest.raises(module.JournalError, match="host_consumer_image"):
        host.preflight()
    assert not (host.root / "baseline.private.json").exists()


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
@pytest.mark.parametrize(
    "fault,code",
    [
        ("api_direct_build", "host_api_readiness"),
        ("api_routed_short", "host_nginx_api_build"),
        ("api_routed_stale", "host_nginx_api_build"),
        ("web_stale", "host_nginx_web_build"),
        ("web_404", "baseline_web_404"),
    ],
)
def test_fresh_route_refusal_precedes_baseline_or_any_release_effect(
    host, module, monkeypatch, fault, code
):
    baseline = host.root / "baseline.private.json"
    baseline.unlink()
    previous = host._run
    commands = []

    def route(argv, *args, **kwargs):
        commands.append(argv)
        assert not baseline.exists()
        if (
            fault == "api_direct_build"
            and argv[0] == "docker"
            and argv[-1].endswith("/health")
        ):
            return b'{"status":"healthy"}'
        if argv[0] == "curl" and argv[-1].endswith("/api/health"):
            if fault == "api_routed_short":
                # Actual preserved production observation: successful HTTP,
                # healthy status, but no evidence of the API build identity.
                return b'{"status":"healthy"}'
            if fault == "api_routed_stale":
                return b'{"build_id":"build-aaaaaaa"}'
        if argv[0] == "curl" and argv[-1].endswith("/"):
            if fault == "web_stale":
                return b"fixture build-aaaaaaa"
            if fault == "web_404":
                raise module.HostCommandError("baseline_web_404")
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_run", route)
    with pytest.raises(module.JournalError, match=code):
        host.preflight()
    assert not baseline.exists()
    assert not list(host.root.glob("*.intent.json"))
    assert not host.active_marker.exists()
    assert not any(
        command[-2:] == ["nginx", "-t"]
        or command[-3:] == ["nginx", "-s", "reload"]
        or command[:2] in (["docker", "pause"], ["docker", "unpause"])
        for command in commands
    )
    assert not any(action in {"build", "switch"} for action, _ in host.fixture_calls)


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
def test_actual_root_baseline_routes_pass_before_save_without_reload(host, monkeypatch):
    assert (ROOT / "web/src/app/page.tsx").is_file()
    assert not (ROOT / "web/src/app/login/page.tsx").exists()
    baseline = host.root / "baseline.private.json"
    baseline.unlink()
    previous = host._run
    routed = []

    def route(argv, *args, **kwargs):
        assert not baseline.exists()
        if argv[0] == "curl":
            routed.append(argv[-1])
            assert "-fsS" in argv
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_run", route)
    result = host.preflight()
    base = host.host["nginx_url"].rstrip("/")
    assert routed == [base + "/api/health", base + "/"]
    assert baseline.exists() and result["baseline_sha256"] == host.baseline_sha256


@pytest.mark.parametrize("host", ["web-only"], indirect=True)
def test_bad_route_does_not_block_readonly_preservation_or_rewrite_saved_baseline(
    host, module, monkeypatch
):
    baseline = host.root / "baseline.private.json"
    original = baseline.read_bytes()
    previous = host._run

    def route(argv, *args, **kwargs):
        if argv[0] == "curl" and argv[-1].endswith("/api/health"):
            return b'{"status":"healthy"}'
        return previous(argv, *args, **kwargs)

    monkeypatch.setattr(host, "_run", route)
    with pytest.raises(module.JournalError, match="host_nginx_api_build"):
        host.preflight()
    # The generic read-only observation remains independent of route admission.
    assert host.verify_preservation()["preserved"] is True
    assert baseline.read_bytes() == original
    assert not list(host.root.glob("*.intent.json"))


@pytest.mark.parametrize("host", ["distinct-relay"], indirect=True)
def test_explicit_api_relay_preflight_preserves_and_inspects_both_original_images(
    host, module
):
    api, relay = (
        host.baseline["containers"][name] for name in ("api", "matrix-alert-relay")
    )
    assert api["Image"] != relay["Image"]
    assert api["Config"]["Env"] != relay["Config"]["Env"]
    images = [args[0] for action, args in host.fixture_calls if action == "image"]
    assert images == sorted([api["Image"], relay["Image"]])
    baseline = (host.root / "baseline.private.json").read_bytes()
    host.preflight()
    assert (host.root / "baseline.private.json").read_bytes() == baseline
    assert not list(host.root.glob("*.intent.json"))


@pytest.mark.parametrize("host", ["distinct-relay"], indirect=True)
@pytest.mark.parametrize(
    "sharing", ["api_image", "relay_image", "compose_ref", "runtime_ref"]
)
def test_distinct_api_relay_unknown_consumer_refuses_before_baseline(
    host, module, monkeypatch, sharing
):
    config = json.loads(host._shell("config"))
    if sharing.endswith("image"):
        name = "api" if sharing == "api_image" else "matrix-alert-relay"
        host.fixture_state["nginx"]["Image"] = host.fixture_state[name]["Image"]
        assert (
            config["services"]["nginx"]["image"] != config["services"]["api"]["image"]
        )
        assert (
            host.fixture_state["nginx"]["Config"]["Image"]
            != config["services"]["api"]["image"]
        )
    elif sharing == "compose_ref":
        config["services"]["nginx"]["image"] = config["services"]["api"]["image"]
    else:
        host.fixture_state["nginx"]["Config"]["Image"] = config["services"]["api"][
            "image"
        ]
    reset_preflight_config(host, module, monkeypatch, config)
    with pytest.raises(module.JournalError, match="host_unknown_image_consumer"):
        host.preflight()
    assert not (host.root / "baseline.private.json").exists()
    assert not list(host.root.glob("*.intent.json"))


@pytest.mark.parametrize("host", ["distinct-relay"], indirect=True)
@pytest.mark.parametrize("consumer", ["api", "matrix-alert-relay"])
@pytest.mark.parametrize("fault", ["missing", "wrong_identity"])
def test_distinct_api_relay_missing_original_image_refuses_before_baseline(
    host, module, monkeypatch, consumer, fault
):
    config = json.loads(host._shell("config"))
    reset_preflight_config(host, module, monkeypatch, config)
    target = host.fixture_state[consumer]["Image"]
    inspected = []

    def image(reference):
        inspected.append(reference)
        if reference == target:
            if fault == "missing":
                raise module.HostCommandError("fixture_image_missing")
            return {"Id": "sha256:" + "9" * 64}
        return {"Id": reference}

    monkeypatch.setattr(host, "_image", image)
    with pytest.raises(
        module.JournalError, match="fixture_image_missing|host_original_image_identity"
    ):
        host.preflight()
    assert target in inspected
    assert not (host.root / "baseline.private.json").exists()
    assert not list(host.root.glob("*.intent.json"))
    assert not any(action in {"build", "switch"} for action, _ in host.fixture_calls)
