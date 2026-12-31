"""Packaging contract tests for Hypernote's shipped product surface."""

from __future__ import annotations

import ast
import json
import sys
import tomllib
from importlib.metadata import files, metadata, packages_distributions, version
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


def test_every_imported_package_is_a_declared_dependency() -> None:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    declared = _dependency_names(pyproject["project"]["dependencies"])
    distributions = packages_distributions()
    undeclared = set()
    for path in Path("src/hypernote").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                modules = [str(node.module)]
            else:
                continue
            for package in {module.split(".")[0] for module in modules}:
                if package == "hypernote" or package in sys.stdlib_module_names:
                    continue
                providers = {name.lower().replace("_", "-") for name in distributions[package]}
                if not providers & declared:
                    undeclared.add(package)

    assert undeclared == set()


def test_package_ships_its_types_and_its_license() -> None:
    package = metadata("hypernote")

    assert (Path(hypernote.__file__).parent / "py.typed").is_file()
    assert package["License-Expression"] == "MIT"
    assert package.get_all("License-File") == ["LICENSE"]
    assert Path("LICENSE").read_text().startswith("MIT License")


def test_package_ships_its_jupyterlab_extension() -> None:
    extension = {
        str(file).partition("share/jupyter/labextensions/hypernote/")[2]: file
        for file in files("hypernote") or []
    }
    package = json.loads(extension["package.json"].read_text())

    assert package["jupyterlab"]["_build"]["load"] in extension
