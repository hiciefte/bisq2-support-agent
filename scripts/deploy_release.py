"""Plan, execute and inspect bounded selective source releases.

Effects use a persistent host lifecycle owner and durable once-only receipts.
Offline planning/status do not load runtime configuration or contact a host.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import NoReturn

from lib.deployment_journal import (
    DeploymentJournal,
    JournalError,
    digest,
    encode,
    exclusive_record,
    now,
    require,
    timestamp,
)
from lib.deployment_protocol import (
    DEPLOYMENT_TOOLING,
    PRESERVED_HEAP_FILES,
    PRESERVED_RETENTION_FILES,
    PYTHON_RUNNER_FILES,
    RETENTION_MONITORING_FILES,
    STAFF_PILOT_MONITORING_FILES,
    STAFF_PILOT_RULE_APPEND_SHA256,
    STAFF_QUALITY_FILES,
    STAFF_QUALITY_TOOLS,
    STAFF_SPEND_ENV,
    phases_for,
    validate_plan,
)

STAFF_QUALITY_WORKFLOW = ".github/workflows/ci.yml"
# Only the reviewed addition of the two offline Staff rollout rehearsals.
STAFF_QUALITY_WORKFLOW_SHA256 = (
    "ddb169e8937d92c37933286a73ab0d468247047ce2af339502824bbd618b54f7",
    "55977306e317b37d8a32377655207c437e22b189a539210c8ce8f52941734c5f",
)

# These modules run in the API image's wiki ingestion path. This exact exception
# does not admit other operational scripts or authorize a corpus/index update.
WIKI_RUNTIME_MODULES = frozenset(
    {
        "api/app/scripts/download_bisq2_media_wiki.py",
        "api/app/scripts/process_wiki_dump.py",
        "api/app/scripts/wiki_atomic.py",
        "api/app/scripts/wiki_text.py",
    }
)

# Reviewed transition from the MediaWiki wrapper to the published-site importer.
# Both the planner and host read this raw record from their own Git objects.
WIKI_UPDATE_WRAPPER = "api/app/scripts/update_wiki.py"
WIKI_UPDATE_TRANSITION = (
    b":100644 100644 f387c37f8db694dee9913f41a87f758fad8feedb "
    b"276c31968fa3fb3007879283404444b25ea19507 M"
)

# This release's dashboard and rule changes are one transition. Keep resource
# permissions, both endpoint blobs, and the newly added fixture in the identity.
WIKI_MONITORING_TRANSITIONS = {
    "docker/grafana/dashboards/operational_health.json": (
        b":100644 100644 93ea44226629e4bb21c4d84a47a986afd889af92 "
        b"cc50136a87f24a5e3e186b7b6c58ac049c1535e1 M"
    ),
    "docker/prometheus/alert_rules.yml": (
        b":100644 100644 9d70499673d2df12792a72653168257a7beb3bca "
        b"23f2961f7ba330c744c069323536e931183c1410 M"
    ),
    "docker/prometheus/tests/wiki_update.test.yml": (
        b":000000 100644 0000000000000000000000000000000000000000 "
        b"f5f898a6b3d5172d5b532f86dc9778453274772f A"
    ),
    "scripts/validate-monitoring-config.sh": (
        b":100755 100755 34dda2975ae0bb771645475cac5f23cdc72bba86 "
        b"de94989a163000afaded93ec26d5ee82623de469 M"
    ),
}


# A rules-only follow-up on the deployed monitoring baseline. Each entry
# binds both Git blob IDs, both modes and the change kind on both machines.
READINESS_MONITORING_TRANSITIONS = {
    "docker/prometheus/alert_rules.yml": (
        b":100644 100644 23f2961f7ba330c744c069323536e931183c1410 "
        b"ccddcced61a7659543d6788f940a7020fcfbda5c M"
    ),
    "docker/prometheus/tests/bisq_readiness.test.yml": (
        b":000000 100644 0000000000000000000000000000000000000000 "
        b"b865a9edd362fd0e6345f53c034a2745056d0c91 A"
    ),
    "scripts/validate-monitoring-config.sh": (
        b":100755 100755 de94989a163000afaded93ec26d5ee82623de469 "
        b"6102a655fe69d6a04739ff918d31ec8504b56cd5 M"
    ),
}


def full_commit(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{40}", value))


def local_git(repository: Path, *args: str) -> bytes:
    # Ignore ambient repository/config overrides; never lazily fetch objects,
    # execute external diffs or ask Git to refresh/write the working index.
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )
    try:
        result = subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "-C",
                str(repository),
                "-c",
                "core.fsmonitor=false",
                "-c",
                "safe.directory=" + str(repository),
                *args,
            ],
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise JournalError("local_git_unavailable") from error
    require(result.returncode == 0, "local_git_refused")
    require(len(result.stdout) <= 8 * 1024 * 1024, "source_diff_too_large")
    return result.stdout


def _raw_changes(
    repository: Path, previous: str, candidate: str, *paths: str
) -> list[tuple[bytes, bytes]]:
    raw = local_git(
        repository,
        "diff",
        "--raw",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-abbrev",
        "-z",
        previous,
        candidate,
        "--",
        *paths,
    )
    entries = raw.split(b"\0")
    require(entries.pop() == b"" and len(entries) % 2 == 0, "source_diff_format")
    return list(zip(entries[::2], entries[1::2]))


def is_wiki_monitoring_transition(
    repository: Path, previous: str, candidate: str
) -> bool:
    return _matches_monitoring_transition(
        repository, previous, candidate, WIKI_MONITORING_TRANSITIONS
    )


def is_readiness_monitoring_transition(
    repository: Path, previous: str, candidate: str
) -> bool:
    return _matches_monitoring_transition(
        repository, previous, candidate, READINESS_MONITORING_TRANSITIONS
    )


def _matches_monitoring_transition(
    repository: Path, previous: str, candidate: str, pins: dict[str, bytes]
) -> bool:
    changes = _raw_changes(repository, previous, candidate, *pins)
    return {path: header for header, path in changes} == {
        path.encode(): header for path, header in pins.items()
    }


def changed_paths(repository: Path, previous: str, candidate: str) -> list[str]:
    paths = []
    for header, name in _raw_changes(repository, previous, candidate):
        require(
            bool(
                re.fullmatch(
                    rb":(?:100644|100755|000000) (?:100644|100755|000000) "
                    rb"[0-9a-f]{40} [0-9a-f]{40} [AMD]",
                    header,
                )
            ),
            "unsupported_source_entry",
        )
        try:
            path = name.decode("utf-8")
        except UnicodeDecodeError as error:
            raise JournalError("unsupported_source_path") from error
        require(
            0 < len(path) <= 4096
            and not path.startswith("/")
            and not any(ord(char) < 32 for char in path)
            and not any(part in {"", ".", ".."} for part in path.split("/")),
            "unsupported_source_path",
        )
        if path == WIKI_UPDATE_WRAPPER:
            require(header == WIKI_UPDATE_TRANSITION, "unsupported_change_scope")
        paths.append(path)
    require(0 < len(paths) <= 4096, "source_change_count")
    return sorted(paths)


def classify_services(
    paths: list[str],
    *,
    include_deployment_tooling: bool = False,
    preserve_bisq2_heap_repair: bool = False,
    include_retention_monitoring: bool = False,
    include_python_runner_pins: bool = False,
    include_staff_pilot_monitoring: bool = False,
    include_staff_quality_tools: bool = False,
    wiki_monitoring_transition: bool = False,
    readiness_monitoring_transition: bool = False,
) -> list[str]:
    """A strict source-only subset of update.sh's selective rebuild rules."""
    require(
        not include_staff_pilot_monitoring
        or not (
            include_retention_monitoring
            or preserve_bisq2_heap_repair
            or include_python_runner_pins
        ),
        "staff_monitoring_incompatible_capability",
    )
    require(
        not include_staff_quality_tools
        or not (
            include_staff_pilot_monitoring
            or include_retention_monitoring
            or preserve_bisq2_heap_repair
            or include_python_runner_pins
        ),
        "staff_quality_incompatible_capability",
    )
    pins = (
        READINESS_MONITORING_TRANSITIONS
        if readiness_monitoring_transition
        else WIKI_MONITORING_TRANSITIONS
    )
    if wiki_monitoring_transition or readiness_monitoring_transition:
        require(
            include_deployment_tooling
            and not (
                preserve_bisq2_heap_repair
                or include_retention_monitoring
                or include_staff_pilot_monitoring
                or include_python_runner_pins
                or include_staff_quality_tools
            )
            and not (wiki_monitoring_transition and readiness_monitoring_transition)
            and pins.keys() <= set(paths)
            and {"scripts/deploy_release.py", "scripts/lib/deployment_host.py"}
            <= set(paths),
            "wiki_monitoring_tooling_scope",
        )
    selected = set()
    for path in paths:
        if include_staff_quality_tools and path == STAFF_QUALITY_WORKFLOW:
            # Planner and host both call staff_quality_hashes to check its bytes.
            continue
        if include_staff_quality_tools and path in STAFF_QUALITY_FILES:
            if path in STAFF_QUALITY_TOOLS:
                selected.add("api")
            continue
        if (
            wiki_monitoring_transition or readiness_monitoring_transition
        ) and path in pins:
            continue
        if include_staff_pilot_monitoring and path in STAFF_PILOT_MONITORING_FILES:
            continue
        if include_python_runner_pins and path in PYTHON_RUNNER_FILES:
            continue
        if include_retention_monitoring and path in RETENTION_MONITORING_FILES:
            continue
        if preserve_bisq2_heap_repair and path in PRESERVED_HEAP_FILES:
            continue
        if include_deployment_tooling and path in DEPLOYMENT_TOOLING:
            continue
        if path.startswith(
            ("docs/", "api/tests/", "web/tests/", "web/e2e/")
        ) or path in {
            "README.md",
            "CHANGELOG.md",
            "CONTRIBUTING.md",
            "LICENSE",
        }:
            continue
        if path in WIKI_RUNTIME_MODULES or path == WIKI_UPDATE_WRAPPER:
            selected.add("api")
            continue
        parts = PurePosixPath(path).parts
        require(
            not any(
                part.startswith(".env") or "migration" in part.lower() for part in parts
            )
            and not path.startswith(
                ("api/app/db/", "api/app/resources/", "api/app/scripts/")
            ),
            "unsupported_change_scope",
        )
        if path.startswith("api/app/") or path in {
            "api/requirements.in",
            "api/requirements.txt",
        }:
            selected.add("api")
        elif path.startswith(
            (
                "web/src/",
                "web/app/",
                "web/components/",
                "web/lib/",
                "web/styles/",
                "web/public/",
            )
        ) or path in {
            "docker/web/Dockerfile",
            "web/package.json",
            "web/package-lock.json",
            "web/yarn.lock",
            "web/pnpm-lock.yaml",
            "web/bun.lock",
            "web/bun.lockb",
        }:
            selected.add("web")
        else:
            raise JournalError("unsupported_change_scope")
    require(bool(selected), "no_service_source_changes")
    require(
        not include_staff_pilot_monitoring or "api" in selected,
        "staff_monitoring_requires_api",
    )
    require(
        not wiki_monitoring_transition or "api" in selected,
        "wiki_monitoring_requires_api",
    )
    require(
        not readiness_monitoring_transition
        or (
            selected == {"api"}
            and set(paths).intersection(DEPLOYMENT_TOOLING)
            == {"scripts/deploy_release.py", "scripts/lib/deployment_host.py"}
        ),
        "readiness_monitoring_requires_api_only",
    )
    return sorted(selected)


def preserved_heap_hashes(
    repository: Path, previous: str, candidate: str, paths: list[str]
) -> dict[str, str]:
    """Require only the fixed heap repair in all three carried source files."""
    require(PRESERVED_HEAP_FILES <= set(paths), "preserved_heap_scope")
    edits = {
        "docker/docker-compose.yml": (
            b"      - JAVA_OPTS=-Xmx1g\n",
            b"      # Leave room within the 4G limit for native memory, threads and Tor.\n"
            b"      - JAVA_OPTS=${BISQ2_JAVA_OPTS:--Xmx2g -XX:+ExitOnOutOfMemoryError}\n",
        ),
        "docker/bisq2-api/Dockerfile": (
            b'ENV JAVA_OPTS="-Xmx1g"\n',
            b'ENV JAVA_OPTS="-Xmx2g -XX:+ExitOnOutOfMemoryError"\n',
        ),
        "docker/.env.example": (
            b"BISQ_USER_RATE_LIMIT_ENABLED=true\n",
            b"BISQ_USER_RATE_LIMIT_ENABLED=true\n"
            b"# JVM options for the containerized Bisq2 node (not the support API).\n"
            b"# Keep heap below its 4G container limit; retain exit-on-OOM for Docker recovery.\n"
            b'BISQ2_JAVA_OPTS="-Xmx2g -XX:+ExitOnOutOfMemoryError"\n',
        ),
    }
    pins = {}
    for path in sorted(PRESERVED_HEAP_FILES):
        contents = []
        for revision in (previous, candidate):
            entry = local_git(repository, "ls-tree", "-z", revision, "--", path)
            require(
                bool(
                    re.fullmatch(
                        rb"100644 blob [0-9a-f]{40}\t"
                        + re.escape(path.encode())
                        + rb"\0",
                        entry,
                    )
                ),
                "preserved_heap_entry",
            )
            contents.append(local_git(repository, "show", revision + ":" + path))
        before, after = edits[path]
        require(
            contents[0].count(before) == 1
            and contents[0].replace(before, after) == contents[1],
            "preserved_heap_content",
        )
        pins[path] = digest(contents[1])
    return pins


def monitoring_hashes(
    repository: Path, candidate: str, paths: list[str]
) -> dict[str, str]:
    require(RETENTION_MONITORING_FILES <= set(paths), "monitoring_source_scope")
    pins = {}
    for path in sorted(RETENTION_MONITORING_FILES):
        entry = local_git(repository, "ls-tree", "-z", candidate, "--", path)
        mode = b"100755" if path.endswith(".sh") else b"100644"
        require(
            bool(
                re.fullmatch(
                    mode + rb" blob [0-9a-f]{40}\t" + re.escape(path.encode()) + rb"\0",
                    entry,
                )
            ),
            "monitoring_source_entry",
        )
        pins[path] = digest(local_git(repository, "show", candidate + ":" + path))
    return pins


def staff_monitoring_hashes(
    repository: Path, previous: str, candidate: str, paths: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Pin the fixed Staff source bundle and preserve every legacy retention byte."""
    require(STAFF_PILOT_MONITORING_FILES <= set(paths), "staff_monitoring_source_scope")

    def blob(revision: str, path: str) -> bytes:
        entry = local_git(repository, "ls-tree", "-z", revision, "--", path)
        mode = b"100755" if path.endswith(".sh") else b"100644"
        require(
            bool(
                re.fullmatch(
                    mode + rb" blob [0-9a-f]{40}\t" + re.escape(path.encode()) + rb"\0",
                    entry,
                )
            ),
            "staff_monitoring_source_entry",
        )
        return local_git(repository, "show", revision + ":" + path)

    pins = {
        name: digest(blob(candidate, name))
        for name in sorted(STAFF_PILOT_MONITORING_FILES)
    }
    preserved = {}
    for name in sorted(PRESERVED_RETENTION_FILES):
        before, after = blob(previous, name), blob(candidate, name)
        require(before == after, "staff_monitoring_retention_changed")
        preserved[name] = digest(after)
    name = "docker/prometheus/alert_rules.yml"
    before, after = blob(previous, name), blob(candidate, name)
    require(
        before.endswith(b"\n")
        and after.startswith(before)
        and digest(after[len(before) :]) == STAFF_PILOT_RULE_APPEND_SHA256,
        "staff_monitoring_rules_not_exact_append",
    )
    return pins, preserved


def staff_quality_hashes(
    repository: Path, previous: str, candidate: str, paths: list[str]
) -> dict[str, str]:
    """Admit only the initial offline-tools and empty spend-settings bundle."""
    require(STAFF_QUALITY_FILES <= set(paths), "staff_quality_source_scope")

    def blob(revision: str, name: str) -> bytes:
        entry = local_git(repository, "ls-tree", "-z", revision, "--", name)
        require(
            bool(
                re.fullmatch(
                    rb"100644 blob [0-9a-f]{40}\t" + re.escape(name.encode()) + rb"\0",
                    entry,
                )
            ),
            "staff_quality_source_entry",
        )
        return local_git(repository, "show", revision + ":" + name)

    if STAFF_QUALITY_WORKFLOW in paths:
        require(
            tuple(
                digest(blob(revision, STAFF_QUALITY_WORKFLOW))
                for revision in (previous, candidate)
            )
            == STAFF_QUALITY_WORKFLOW_SHA256,
            "staff_quality_workflow_content",
        )
    pins = {name: digest(blob(candidate, name)) for name in sorted(STAFF_QUALITY_FILES)}
    name = "docker/docker-compose.yml"
    before = blob(previous, name)
    anchor = b"      - MATRIX_CONTEXT_TRIAL_MAX_CASES=${MATRIX_CONTEXT_TRIAL_MAX_CASES:-10}\n"
    addition = b"".join(
        ("      - " + key + "=${" + key + ":-}\n").encode() for key in STAFF_SPEND_ENV
    )
    require(
        before.count(anchor) == 1
        and before.replace(anchor, anchor + addition) == blob(candidate, name),
        "staff_quality_compose_content",
    )
    name = "docker/.env.example"
    before = blob(previous, name)
    old_comment = b"# Optional staff-only trial: explicit timezone dates, duration <=48h, <=10 paid cases.\n"
    new_comment = (
        b"# Optional Staff-only trial: explicit timezone dates, fixed window <=30 days.\n"
        b"# New trials require both model budgets and both conservative price ceilings.\n"
        b"# Leave blank until a separately authorized trial is bound; no default spend.\n"
    )
    anchor = b"MATRIX_CONTEXT_TRIAL_MAX_CASES=10\n"
    replacement = (
        b"# Historical count-bound descriptors only; not a new spend-bound trial quota.\n"
        + anchor
        + b"".join((key + "=\n").encode() for key in STAFF_SPEND_ENV)
    )
    require(
        before.count(old_comment) == before.count(anchor) == 1
        and before.replace(old_comment, new_comment).replace(anchor, replacement)
        == blob(candidate, name),
        "staff_quality_example_content",
    )
    return pins


def python_runner_hashes(
    repository: Path, previous: str, candidate: str, paths: list[str]
) -> dict[str, str]:
    require(PYTHON_RUNNER_FILES <= set(paths), "python_runner_scope")
    selected = {
        ".github/workflows/ci.yml": {"lint-and-test", "staff-alignment-offline"},
        ".github/workflows/ai-quality-gate.yml": {"release-ai-quality"},
    }
    pins = {}
    for path in sorted(PYTHON_RUNNER_FILES):
        contents = []
        for revision in (previous, candidate):
            entry = local_git(repository, "ls-tree", "-z", revision, "--", path)
            require(
                bool(
                    re.fullmatch(
                        rb"100644 blob [0-9a-f]{40}\t"
                        + re.escape(path.encode())
                        + rb"\0",
                        entry,
                    )
                ),
                "python_runner_entry",
            )
            contents.append(local_git(repository, "show", revision + ":" + path))
        job = None
        replacements = []
        rendered = []
        for line in contents[0].splitlines(keepends=True):
            match = re.fullmatch(rb"  ([A-Za-z0-9_-]+):\n", line)
            if match:
                job = match.group(1).decode()
            if job in selected[path] and line == b"    runs-on: ubuntu-latest\n":
                replacements.append(job)
                line = b"    runs-on: ubuntu-24.04 # Matches the pinned Python 3.11.11 distribution.\n"
            rendered.append(line)
        require(
            len(replacements) == len(selected[path])
            and set(replacements) == selected[path]
            and b"".join(rendered) == contents[1],
            "python_runner_content",
        )
        pins[path] = digest(contents[1])
    return pins


def tooling_hashes(
    repository: Path, candidate: str, paths: list[str]
) -> dict[str, str]:
    """Pin candidate blobs for every changed path in the fixed tooling capability."""
    result = {}
    for path in paths:
        if path not in DEPLOYMENT_TOOLING:
            continue
        entry = local_git(repository, "ls-tree", "-z", candidate, "--", path)
        require(
            bool(
                re.fullmatch(
                    rb"100(?:644|755) blob [0-9a-f]{40}\t"
                    + re.escape(path.encode())
                    + rb"\0",
                    entry,
                )
            ),
            "unsupported_tooling_entry",
        )
        blob = entry.split(b" ", 2)[2].split(b"\t", 1)[0].decode()
        result[path] = digest(local_git(repository, "cat-file", "blob", blob))
    require(bool(result), "no_deployment_tooling_changes")
    return result


def save_plan(operation: Path, repository: Path, plan: dict) -> None:
    # No implicit parents, symlink traversal, replacement, source or data writes.
    require(".." not in operation.parts, "operation_path")
    operation = operation.absolute()
    require(
        not any(path.is_symlink() for path in (operation, *operation.parents))
        and ".git" not in operation.parts,
        "operation_path",
    )
    # Check original components first: resolution must not hide a symlink or '..'.
    operation = operation.parent.resolve(strict=True) / operation.name
    try:
        relative = operation.relative_to(repository)
    except ValueError:
        relative = None
    if relative is not None:
        require(
            bool(relative.parts)
            and relative.parts[0] in {".agent-artifacts", "failed_updates"},
            "operation_in_source_tree",
        )
        local_git(repository, "check-ignore", "--quiet", "--", str(relative))
    require(not operation.exists(), "operation_already_exists")
    info = operation.parent.stat()
    require(stat.S_ISDIR(info.st_mode), "operation_parent")
    operation.mkdir(mode=0o700)
    exclusive_record(operation / "plan.json", plan)
    # The record fsync covers its own directory, not this new directory's entry.
    parent = os.open(operation.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def prepare(args: argparse.Namespace) -> dict:
    repository = args.repository.resolve(strict=True)
    require(
        full_commit(args.commit) and full_commit(args.previous), "full_commit_required"
    )
    require(
        Path(
            local_git(repository, "rev-parse", "--show-toplevel").decode().strip()
        ).resolve()
        == repository,
        "repository_root_required",
    )
    created_at = now()
    source = {}
    for label, commit in (("candidate", args.commit), ("previous", args.previous)):
        resolved = (
            local_git(repository, "rev-parse", "--verify", commit + "^{commit}")
            .decode()
            .strip()
        )
        require(resolved == commit, "commit_object_required")
        source[label + "_commit"] = resolved
        source[label + "_tree"] = (
            local_git(repository, "rev-parse", "--verify", commit + "^{tree}")
            .decode()
            .strip()
        )
    local_git(repository, "merge-base", "--is-ancestor", args.previous, args.commit)
    paths = changed_paths(repository, args.previous, args.commit)
    source["changed_paths_sha256"] = digest(encode(paths))
    services = sorted(args.services.split(","))
    include_tooling = getattr(args, "include_deployment_tooling", False)
    preserve_heap = getattr(args, "preserve_bisq2_heap_repair", False)
    monitoring = getattr(args, "include_retention_monitoring", False)
    staff = getattr(args, "include_staff_pilot_monitoring", False)
    runner_pins = getattr(args, "include_python_runner_pins", False)
    quality = getattr(args, "include_staff_quality_tools", False)
    require(
        not runner_pins or monitoring, "python_runner_requires_monitoring_capability"
    )
    require(
        services
        == classify_services(
            paths,
            include_deployment_tooling=include_tooling,
            preserve_bisq2_heap_repair=preserve_heap,
            include_retention_monitoring=monitoring,
            include_python_runner_pins=runner_pins,
            include_staff_pilot_monitoring=staff,
            include_staff_quality_tools=quality,
            readiness_monitoring_transition=(
                include_tooling
                and not (preserve_heap or monitoring or staff or runner_pins)
                and READINESS_MONITORING_TRANSITIONS.keys() <= set(paths)
                and is_readiness_monitoring_transition(
                    repository, args.previous, args.commit
                )
            ),
            wiki_monitoring_transition=(
                include_tooling
                and not (preserve_heap or monitoring or staff or runner_pins)
                and WIKI_MONITORING_TRANSITIONS.keys() <= set(paths)
                and is_wiki_monitoring_transition(
                    repository, args.previous, args.commit
                )
            ),
        ),
        "service_selection_mismatch",
    )
    plan = {
        "schema": (
            "deployment-plan-v4"
            if preserve_heap
            else "deployment-plan-v3" if include_tooling else "deployment-plan-v2"
        ),
        "kind": (
            "selective-api-web-preserved-heap-v1"
            if preserve_heap
            else (
                "selective-api-web-with-tooling-v1"
                if include_tooling
                else "selective-api-web-v1"
            )
        ),
        "created_at": created_at,
        "deadline": args.deadline,
        "profile": args.profile,
        "source": source,
        "services": services,
        "phases": phases_for(services),
    }
    if include_tooling:
        plan["tooling_sha256"] = tooling_hashes(repository, args.commit, paths)
    if preserve_heap:
        plan.setdefault("tooling_sha256", {})
        plan["kind"] = "selective-api-web-preserved-heap-v1"
        plan["preserved_heap_sha256"] = preserved_heap_hashes(
            repository, args.previous, args.commit, paths
        )
    if monitoring:
        plan.update(
            schema="deployment-plan-v5", kind="selective-api-web-with-monitoring-v1"
        )
        plan.setdefault("tooling_sha256", {})
        plan.setdefault("preserved_heap_sha256", {})
        plan["monitoring_sha256"] = monitoring_hashes(repository, args.commit, paths)
        plan["python_runner_sha256"] = (
            python_runner_hashes(repository, args.previous, args.commit, paths)
            if runner_pins
            else {}
        )
    if staff:
        plan.update(
            schema="deployment-plan-v6",
            kind="selective-api-web-with-staff-monitoring-v1",
        )
        plan.setdefault("tooling_sha256", {})
        plan["staff_monitoring_sha256"], plan["preserved_retention_sha256"] = (
            staff_monitoring_hashes(repository, args.previous, args.commit, paths)
        )
    if quality:
        plan.update(
            schema="deployment-plan-v7", kind="selective-api-web-with-staff-quality-v1"
        )
        plan.setdefault("tooling_sha256", {})
        plan["staff_quality_sha256"] = staff_quality_hashes(
            repository, args.previous, args.commit, paths
        )
    validate_plan(plan)
    save_plan(args.operation, repository, plan)
    return inspect_status(args.operation)


def inspect_status(operation: Path) -> dict:
    journal = DeploymentJournal(operation)
    validate_plan(journal.plan)
    return {
        "schema": "deployment-status-v1",
        "execution_supported": journal.plan["schema"]
        in {
            "deployment-plan-v2",
            "deployment-plan-v3",
            "deployment-plan-v4",
            "deployment-plan-v5",
            "deployment-plan-v6",
            "deployment-plan-v7",
        },
        "runtime_binding": "not_assessed",
        "deadline_expired": timestamp(now()) >= timestamp(journal.plan["deadline"]),
        "journal": journal.status(),
    }


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise JournalError("arguments")


def main() -> int:
    parser = Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Save an offline source-only release plan")
    plan.add_argument("--repository", type=Path, required=True)
    plan.add_argument("--commit", required=True)
    plan.add_argument("--previous", required=True)
    plan.add_argument("--services", required=True, help="api, web, or api,web")
    plan.add_argument(
        "--include-deployment-tooling",
        action="store_true",
        help="Include only the fixed deployment tooling capability with exact blob pins",
    )
    plan.add_argument(
        "--preserve-bisq2-heap-repair",
        action="store_true",
        help="Reconcile only the exact already-applied Bisq2 heap repair without replacing the node",
    )
    plan.add_argument(
        "--include-retention-monitoring",
        action="store_true",
        help="Publish only the pinned retention heartbeat/rules capability without recreating services",
    )
    plan.add_argument(
        "--include-staff-pilot-monitoring",
        action="store_true",
        help="Publish the fixed Staff watchdog source and append-only alert; never install or arm host units",
    )
    plan.add_argument(
        "--include-staff-quality-tools",
        action="store_true",
        help="Publish exactly three offline Staff utilities and empty budget pass-throughs; never configure or enable a trial",
    )
    plan.add_argument(
        "--include-python-runner-pins",
        action="store_true",
        help="Carry only the three reviewed Python job runner pins; requires the monitoring capability",
    )
    plan.add_argument(
        "--profile", required=True, help="Protected profile name, never secret contents"
    )
    plan.add_argument(
        "--deadline", required=True, help="Effect deadline in UTC ISO 8601"
    )
    plan.add_argument(
        "--operation", type=Path, required=True, help="New private operation directory"
    )
    status = commands.add_parser(
        "status", help="Read journal evidence, including after deadline"
    )
    status.add_argument("--operation", type=Path, required=True)
    for name in ("apply", "continue", "reconcile"):
        action = commands.add_parser(
            name, help="Bounded execution or read-only reconciliation"
        )
        action.add_argument("--operation", type=Path, required=True)
        if name == "apply":
            action.add_argument("--profile", type=Path, required=True)
            action.add_argument("--approval", type=Path, required=True)
    try:
        args = parser.parse_args()
        if args.command == "plan":
            result = prepare(args)
        elif args.command == "status":
            result = inspect_status(args.operation)
        else:
            from lib.deployment_client import execute, reconcile

            result = (
                reconcile(args.operation)
                if args.command == "reconcile"
                else execute(
                    args.operation,
                    profile_path=getattr(args, "profile", None),
                    approval_path=getattr(args, "approval", None),
                )
            )
    except JournalError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    except (OSError, ValueError):
        print(json.dumps({"error": "local_state_unavailable"}), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
