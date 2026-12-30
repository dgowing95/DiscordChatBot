"""The dashboard reaches nothing that needs the bot's runtime.

Its image holds the dashboard, core's modules and a few packages: no
discord.py, agents SDK, Docker client or OpenAI client. So this walks the
import statements reachable from every dashboard module, through the source,
including the ones inside functions (core's stores import `metrics` that way),
and fails with the chain that reaches something the image does not have.

Also here: a package shared with core is pinned in core's requirements only,
which the dashboard's image takes as constraints.
"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DASHBOARD = ROOT / "dashboard"
CLASSES = ROOT / "core" / "classes"
ROOTS = {"dashboard": DASHBOARD, "classes": CLASSES}
FORBIDDEN = {"discord", "agents", "docker", "openai"}
OTHER_SERVICES = ("diffusionservice", "speechservice", "browserservice")


def module_file(name: str, roots: dict) -> Path | None:
    """The source of `dashboard.x` / `classes.x`, or None when it is neither a
    file nor a package with an __init__.py."""
    top, *rest = name.split(".")
    if top not in roots:
        return None
    path = roots[top].joinpath(*rest)
    for candidate in (path.with_suffix(".py") if rest else None, path / "__init__.py"):
        if candidate and candidate.is_file():
            return candidate
    return None


def imported_names(source: str, package: str) -> set[str]:
    """Every module name the source may import, wherever the statement is.
    `from a import b` gives both a and a.b, since b may be a submodule."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                parts = parts[:len(parts) - node.level + 1]
                base = ".".join(parts + ([base] if base else []))
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def walk(start: list[str], roots: dict = ROOTS) -> tuple[dict, dict]:
    """(module -> the chain that reached it, third-party top name -> chain)."""
    chains = {name: [name] for name in start}
    external = {}
    queue = list(start)
    while queue:
        name = queue.pop(0)
        path = module_file(name, roots)
        if path is None:
            continue
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        for imported in sorted(imported_names(path.read_text(encoding="utf-8"), package)):
            parts = imported.split(".")
            if parts[0] not in roots:
                if parts[0] not in sys.stdlib_module_names:
                    external.setdefault(parts[0], chains[name] + [parts[0]])
                continue
            # A module and every package above it run on import.
            for end in range(1, len(parts) + 1):
                target = ".".join(parts[:end])
                if target not in chains and module_file(target, roots):
                    chains[target] = chains[name] + [target]
                    queue.append(target)
    return chains, external


def dashboard_modules() -> list[str]:
    names = []
    for path in sorted(DASHBOARD.rglob("*.py")):
        parts = path.relative_to(ROOT).with_suffix("").parts
        if "tests" not in parts:
            names.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return names


def normalised(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def dashboard_requirements() -> dict[str, str | None]:
    """name -> the version dashboard/requirements.txt pins, None for a bare
    name. Any other kind of line fails."""
    found = {}
    for line in (DASHBOARD / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            match = re.fullmatch(r"([A-Za-z0-9._-]+)(?:==([^\s;#]+))?", line.strip())
            assert match, f"dashboard/requirements.txt: write a name or name==version, not {line!r}"
            found[normalised(match[1])] = match[2]
    return found


def core_pins() -> set[str]:
    text = (ROOT / "core" / "requirements.txt").read_text(encoding="utf-8")
    return {normalised(name) for name in re.findall(r"(?m)^([A-Za-z0-9._-]+)==", text)}


def test_the_dashboard_reaches_none_of_the_bots_runtime():
    chains, external = walk(dashboard_modules())
    assert "dashboard.app" in chains and any(n.startswith("classes.") for n in chains)
    bad = [" -> ".join(external[name]) for name in sorted(FORBIDDEN & set(external))]
    assert not bad, "the dashboard's image cannot have these:\n" + "\n".join(bad)


def test_every_package_the_dashboard_reaches_is_in_its_requirements():
    _, external = walk(dashboard_modules())
    listed = dashboard_requirements()
    missing = [" -> ".join(chain) for name, chain in sorted(external.items())
               if normalised(name) not in listed]
    assert not missing, "not in dashboard/requirements.txt:\n" + "\n".join(missing)


def test_the_walk_follows_imports_inside_functions(tmp_path):
    (tmp_path / "fixture").mkdir()
    (tmp_path / "fixture" / "start.py").write_text("def f():\n    from fixture import store\n")
    (tmp_path / "fixture" / "store.py").write_text(
        "class S:\n    def g(self):\n        from . import deep\n")
    (tmp_path / "fixture" / "deep.py").write_text("async def h():\n    import discord.ext\n")
    _, external = walk(["fixture.start"], {"fixture": tmp_path / "fixture"})
    assert external["discord"] == ["fixture.start", "fixture.store", "fixture.deep", "discord"]


def test_the_image_gets_every_core_module_it_reaches():
    """The Dockerfile copies core/classes/*.py, so a subfolder would be left out."""
    chains, _ = walk(dashboard_modules())
    nested = [name for name in chains
              if name.startswith("classes.") and module_file(name, ROOTS).parent != CLASSES]
    assert not nested, f"the dashboard's Dockerfile does not copy: {nested}"


def test_no_dashboard_module_shares_a_name_with_another_module():
    ours = {name.rpartition(".")[2] for name in dashboard_modules() if "." in name}
    theirs = {}
    for folder in (ROOT / "core", CLASSES, *(ROOT / service for service in OTHER_SERVICES)):
        for path in folder.glob("*.py"):
            theirs[path.stem] = str(path.relative_to(ROOT))
    shared = {name: theirs[name] for name in sorted(ours & set(theirs))}
    assert not shared, f"dashboard modules named like others: {shared}"


def test_no_package_is_pinned_twice():
    """A version here for a package core pins would conflict at the next bump."""
    core = core_pins()
    twice = sorted(name for name, version in dashboard_requirements().items() if version and name in core)
    assert not twice, f"core/requirements.txt pins these: leave only the name: {twice}"


def test_every_dashboard_package_has_a_version_from_somewhere():
    """A bare name core does not pin would float in the image."""
    core = core_pins()
    floating = sorted(name for name, version in dashboard_requirements().items()
                      if not version and name not in core)
    assert not floating, f"pin these with == in dashboard/requirements.txt: {floating}"
