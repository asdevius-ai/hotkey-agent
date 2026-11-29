"""Build step: pre-generate the comtypes wrapper for UIAutomationCore into a build-local directory.

Usage: python packaging/gen_comtypes.py <out_root>

Writes ``<out_root>/comtypes/gen/`` (``__init__.py``, ``_944DE083_..._0_1_0.py``, ``UIAutomationClient.py``
and whatever dependency typelibs the generator needs) and ``<out_root>/modules.txt`` (one module name per
line). The installed comtypes package (in the venv) is never written to: ``comtypes.gen`` is created as
an in-memory package whose ``__path__`` points at the build directory BEFORE ``comtypes.client`` is
imported, so ``comtypes.client._find_gen_dir()`` picks that directory as its (writeable) gen dir.

The spec then makes PyInstaller resolve ``comtypes.gen`` from this directory (pre-find-module-path hook
in ``packaging/hooks``) and freezes the modules into the PYZ; ``packaging/rthook_comtypes.py`` keeps the
frozen app from ever writing generated code to disk.
"""

from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path

TYPELIBS = ("UIAutomationCore.dll",)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: gen_comtypes.py <out_root>", file=sys.stderr)
        return 2
    out_root = Path(argv[0]).resolve()
    gen_dir = out_root / "comtypes" / "gen"
    if out_root.exists():
        shutil.rmtree(out_root)
    gen_dir.mkdir(parents=True)
    (gen_dir / "__init__.py").write_text("# comtypes.gen package, directory for generated files.\n",
                                         encoding="utf-8")

    import comtypes

    if "comtypes.gen" in sys.modules:
        print("comtypes.gen already imported; run this script in a fresh interpreter", file=sys.stderr)
        return 1
    gen_pkg = types.ModuleType("comtypes.gen")
    gen_pkg.__path__ = [str(gen_dir)]
    gen_pkg.__file__ = str(gen_dir / "__init__.py")
    sys.modules["comtypes.gen"] = gen_pkg
    comtypes.gen = gen_pkg  # type: ignore[attr-defined]

    import comtypes.client

    if Path(comtypes.client.gen_dir or "").resolve() != gen_dir:
        print(f"unexpected comtypes gen_dir: {comtypes.client.gen_dir!r}", file=sys.stderr)
        return 1
    comtypes.CoInitialize()
    try:
        for lib in TYPELIBS:
            comtypes.client.GetModule(lib)
        from comtypes.gen import UIAutomationClient  # noqa: F401  (must import from the build dir)
    finally:
        comtypes.CoUninitialize()

    modules = sorted(p.stem for p in gen_dir.glob("*.py") if p.stem != "__init__")
    if "UIAutomationClient" not in modules:
        print("UIAutomationClient was not generated", file=sys.stderr)
        return 1
    (out_root / "modules.txt").write_text(
        "\n".join(["comtypes.gen", *(f"comtypes.gen.{m}" for m in modules)]) + "\n", encoding="utf-8"
    )
    print(f"comtypes.gen: {', '.join(modules)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
