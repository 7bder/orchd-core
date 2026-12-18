import importlib.metadata
from pathlib import Path


def _version_info() -> tuple[str, str]:
    """Version of the module actually imported, never an ambient package.

    1.7 single source: an installed ``.orchd`` copy reads ``.orchd/VERSION``;
    a source checkout reads the repository-root ``VERSION``; a wheel or
    installed package reads its own distribution metadata; otherwise fall
    back to ``0.0.0.dev0``.
    """
    package_dir = Path(__file__).resolve().parent
    root = package_dir.parent
    if root.name == ".orchd":
        receipt = root / "VERSION"
        try:
            value = receipt.read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if value:
            return value, str(receipt)
    else:
        receipt = root / "VERSION"
        try:
            value = receipt.read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if value:
            return value, str(receipt)
    try:
        dist = importlib.metadata.distribution("orchd")
        for entry in dist.files or ():
            if entry.parts[-2:] != ("orchd", "__init__.py"):
                continue
            located = Path(str(dist.locate_file(entry))).resolve()
            if located == Path(__file__).resolve():
                return dist.version, str(located)
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError):
        pass
    return "0.0.0.dev0", str(Path(__file__).resolve())


__version__, VERSION_SOURCE = _version_info()


def version_info() -> dict[str, str]:
    """Return the loaded version and the receipt/package that supplied it."""
    return {"version": __version__, "source": VERSION_SOURCE,
            "package": str(Path(__file__).resolve().parent)}

from orchd.gitops import get_current_branch, get_default_branch

__all__ = ["__version__", "VERSION_SOURCE", "version_info",
           "get_current_branch", "get_default_branch"]
