"""Every module uses only the fixed file vocabulary (ADR 0008, 0018, 0032)."""

from pathlib import Path

import app.modules

MODULES_DIR = Path(app.modules.__file__).resolve().parent

ALLOWED_FILES = {
    "__init__.py",
    "schemas.py",
    "service.py",
    "crud.py",
    "models.py",
    "dependencies.py",
    "errors.py",
    "tasks.py",
    "admin.py",
}
ALLOWED_DIRS = {"templates"}
# Layers that may grow into a package of flat files behind an `__init__.py`.
SPLITTABLE = {"service", "crud", "schemas"}
# Layers that are always a package: one file per route (ADR 0032).
ALWAYS_PACKAGES = {"router"}
# The core's email layout; a module template with this name would shadow it.
CORE_LAYOUT = "base.html"


def _ignored(entry: Path) -> bool:
    """Bytecode and tool caches (`.mypy_cache`, `.ruff_cache`, ...), not code."""
    return entry.name == "__pycache__" or entry.name.startswith(".")


def _module_dirs() -> list[Path]:
    return sorted(p for p in MODULES_DIR.iterdir() if p.is_dir() and not _ignored(p))


def test_modules_use_only_the_file_vocabulary() -> None:
    module_dirs = _module_dirs()
    assert module_dirs, f"no modules found under {MODULES_DIR}"

    unexpected = [
        f"{module.name}/{entry.name}"
        for module in module_dirs
        for entry in module.iterdir()
        if not _ignored(entry)
        and not (entry.is_file() and entry.name in ALLOWED_FILES)
        and not (
            entry.is_dir() and entry.name in ALLOWED_DIRS | SPLITTABLE | ALWAYS_PACKAGES
        )
    ]

    assert unexpected == []


def test_a_layer_is_a_file_or_a_package_but_not_both() -> None:
    both = [
        f"{module.name}/{layer}"
        for module in _module_dirs()
        for layer in sorted(SPLITTABLE)
        if (module / f"{layer}.py").exists() and (module / layer).exists()
    ]

    assert both == []


def test_every_module_has_a_router_package() -> None:
    missing = [
        f"{module.name}/router"
        for module in _module_dirs()
        if not (module / "router" / "__init__.py").is_file()
    ]

    assert missing == []


def test_layer_packages_are_flat_python_packages() -> None:
    packages = [
        module / layer
        for module in _module_dirs()
        for layer in sorted(SPLITTABLE | ALWAYS_PACKAGES)
        if (module / layer).is_dir()
    ]

    problems = [
        f"{package.parent.name}/{package.name}: no __init__.py"
        for package in packages
        if not (package / "__init__.py").is_file()
    ] + [
        f"{package.parent.name}/{package.name}/{entry.name}"
        for package in packages
        for entry in package.iterdir()
        if not _ignored(entry) and not (entry.is_file() and entry.suffix == ".py")
    ]

    assert problems == []


def test_module_templates_are_flat_and_do_not_shadow_the_core_layout() -> None:
    problems = [
        f"{module.name}/templates/{entry.name}"
        for module in _module_dirs()
        if (module / "templates").is_dir()
        for entry in (module / "templates").iterdir()
        if entry.is_dir() or entry.name == CORE_LAYOUT
    ]

    assert problems == []
