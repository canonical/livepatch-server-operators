#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Drop opt-in integration suites from the spread test matrix.

Livepatch itself only needs a database and the pro-airgapped relation, so the
suites for the other relations (OTLP, ingress, TimescaleDB) are opt-in on pull
requests. An opt-in suite runs when either:

- the PR carries its label (``ci:<suite>``) or ``ci:all``; or
- the PR touches a file that only that relation uses (its test files or its
  vendored charm library), so changing relation-specific code cannot silently
  skip its tests.

Changes to the shared integration-test plumbing (this script, the workflow,
spread config, conftest/helpers) run every suite.

Relation handling inside each charm's ``src/`` and in
``shared/livepatch_common/relations.py`` is mixed with the core relations, so it
cannot be told apart by path: label the PR when changing it.

Usage:
    filter_test_matrix.py --labels "a,b" --changed-files FILE \
        [--auto-labels-out FILE] < matrix.json
    filter_test_matrix.py --all < matrix.json
"""

import argparse
import fnmatch
import json
import sys
from typing import NamedTuple

LABEL_PREFIX = "ci:"
ALL_LABEL = f"{LABEL_PREFIX}all"


class Suite(NamedTuple):
    """An opt-in suite: its ``ci:<name>`` label is the key in ``OPT_IN_SUITES``."""

    tasks: set[str]
    """Spread task names (test module names without ``.py``) to skip unless enabled."""
    paths: list[str]
    """Path globs that enable the suite when a PR changes a matching file."""


OPT_IN_SUITES: dict[str, Suite] = {
    "otlp": Suite(
        tasks={"test_otlp"},
        paths=[
            "livepatch-k8s-operator/tests/integration/test_otlp.py",
            "livepatch-machine-operator/tests/integration_k8s/*",
        ],
    ),
    "ingress": Suite(
        tasks={"test_ingress"},
        paths=[
            "livepatch-*-operator/tests/integration/test_ingress.py",
            "livepatch-k8s-operator/lib/charms/traefik_k8s/*",
            "livepatch-k8s-operator/lib/charms/nginx_ingress_integrator/*",
        ],
    ),
    "timescaledb": Suite(
        tasks={"test_timescale_db"},
        paths=[
            "livepatch-*-operator/tests/integration/test_timescale_db.py",
            # metrics-db uses DatabaseRequires from this library in both charms.
            "livepatch-*-operator/lib/charms/data_platform_libs/v0/data_interfaces.py",
        ],
    ),
}

# Changes here can break any suite, so they run everything.
RUN_ALL_GLOBS = [
    ".github/workflows/integration_test.yaml",
    ".github/scripts/filter_test_matrix.py",
    "spread.yaml",
    "concierge-*.yaml",
    "livepatch-*-operator/tests/integration/conftest.py",
    "livepatch-*-operator/tests/integration/helpers.py",
    "livepatch-*-operator/tests/integration/fixtures.py",
    "livepatch-*-operator/tests/integration/utils.py",
]


def _matches(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, glob) for glob in globs)


def _changed_paths(suite: Suite, changed_files: list[str]) -> list[str]:
    """Return the changed files that enable ``suite``."""
    return [path for path in changed_files if _matches(path, suite.paths)]


def _task_name(job: dict) -> str:
    return job["name"].rsplit("run:", 1)[-1]


def enabled_suites(labels: set[str], changed_files: list[str]) -> tuple[set[str], list[str]]:
    """Return the opt-in suites to run and the reasons they were enabled."""
    if ALL_LABEL in labels:
        return set(OPT_IN_SUITES), [f"label {ALL_LABEL}"]
    run_all_files = [f for f in changed_files if _matches(f, RUN_ALL_GLOBS)]
    if run_all_files:
        return set(OPT_IN_SUITES), [f"changed {f}" for f in run_all_files]

    enabled, reasons = set(), []
    for name, suite in OPT_IN_SUITES.items():
        label = f"{LABEL_PREFIX}{name}"
        if label in labels:
            enabled.add(name)
            reasons.append(f"{name}: label {label}")
        for path in _changed_paths(suite, changed_files):
            enabled.add(name)
            reasons.append(f"{name}: changed {path}")
    return enabled, reasons


def path_triggered_labels(labels: set[str], changed_files: list[str]) -> list[str]:
    """Return the labels of suites that ``changed_files`` opt in, minus ``labels``."""
    if ALL_LABEL in labels:
        return []
    return [
        f"{LABEL_PREFIX}{name}"
        for name, suite in OPT_IN_SUITES.items()
        if f"{LABEL_PREFIX}{name}" not in labels and _changed_paths(suite, changed_files)
    ]


def filter_matrix(matrix: dict, enabled: set[str]) -> dict:
    """Return ``matrix`` without the jobs of opt-in suites not in ``enabled``."""
    skipped_tasks = set()
    for name, suite in OPT_IN_SUITES.items():
        if name not in enabled:
            skipped_tasks |= suite.tasks
    return {"include": [job for job in matrix["include"] if _task_name(job) not in skipped_tasks]}


def main() -> None:
    """Read a spread job matrix on stdin and print the filtered matrix."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--all", action="store_true", help="keep every suite")
    parser.add_argument("--labels", default="", help="comma-separated PR labels")
    parser.add_argument("--changed-files", help="file listing the PR's changed paths, one per line")
    parser.add_argument("--auto-labels-out", help="file to write the labels for path-enabled suites to")
    args = parser.parse_args()

    matrix = json.load(sys.stdin)
    if args.all:
        enabled, reasons = set(OPT_IN_SUITES), ["full run requested"]
    else:
        labels = {label.strip() for label in args.labels.split(",") if label.strip()}
        changed = []
        if args.changed_files:
            with open(args.changed_files, encoding="utf-8") as f:
                changed = [line.strip() for line in f if line.strip()]
        enabled, reasons = enabled_suites(labels, changed)
        if args.auto_labels_out:
            auto_labels = path_triggered_labels(labels, changed)
            with open(args.auto_labels_out, "w", encoding="utf-8") as f:
                f.writelines(f"{label}\n" for label in auto_labels)

    filtered = filter_matrix(matrix, enabled)
    for reason in reasons:
        print(f"enabled by {reason}", file=sys.stderr)
    print(
        f"opt-in suites: {', '.join(sorted(enabled)) or 'none'}; "
        f"running {len(filtered['include'])} of {len(matrix['include'])} jobs",
        file=sys.stderr,
    )
    json.dump(filtered, sys.stdout, separators=(",", ":"))


if __name__ == "__main__":
    main()
