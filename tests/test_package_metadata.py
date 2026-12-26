"""Packaging contract tests for Hypernote's shipped product surface."""

from __future__ import annotations

import tomllib
from importlib.metadata import version
from pathlib import Path

import yaml

import hypernote


def _dependency_names(dependencies: list[str]) -> set[str]:
    names: set[str] = set()
    for dependency in dependencies:
        requirement = dependency.split(";", 1)[0]
        for separator in ("[", "<", ">", "=", "!", "~", " "):
            requirement = requirement.split(separator, 1)[0]
        names.add(requirement.strip().lower())
    return names


def test_default_install_includes_jupyterlab_integration_stack() -> None:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    dependencies = _dependency_names(pyproject["project"]["dependencies"])
    optional_dependencies = pyproject["project"].get("optional-dependencies", {})

    assert "jupyterlab" in dependencies
    assert "jupyter-collaboration" in dependencies
    assert "jupyter-docprovider" in dependencies
    assert "lab" not in optional_dependencies


def test_runtime_version_matches_installed_package_metadata() -> None:
    assert hypernote.__version__ == version("hypernote")


def test_workflow_jobs_pin_their_runner_image() -> None:
    jobs = {
        f"{path.name}:{name}": job
        for path in Path(".github/workflows").glob("*.y*ml")
        for name, job in yaml.safe_load(path.read_text())["jobs"].items()
    }
    floating = [
        name
        for name, job in jobs.items()
        if "-latest" in str([job.get("runs-on"), job.get("strategy")])
    ]

    assert jobs
    assert floating == []
