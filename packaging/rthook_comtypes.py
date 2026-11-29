"""PyInstaller runtime hook: the frozen app never writes comtypes generated code to disk.

``import comtypes.client`` calls ``comtypes.client._code_cache._find_gen_dir()``, which in a frozen
app (``comtypes.gen.__path__`` is not a writeable directory) creates ``%TEMP%\\comtypes_cache\\<exe>-312``
and makes it ``comtypes.client.gen_dir``; ``GetModule`` would write wrappers there.

The wrappers we need (UIAutomationCore + its stdole dependency) are pre-generated at build time
(``packaging/gen_comtypes.py``) and frozen into the PYZ, so ``GetModule("UIAutomationCore.dll")`` just
imports them. This hook replaces ``_find_gen_dir`` right after ``comtypes.client._code_cache`` is loaded
(lazily, through a one-shot meta-path finder, so apps that never use comtypes pay nothing) with a
version that only ensures the ``comtypes.gen`` package and returns ``None``. ``gen_dir = None`` is
comtypes' documented in-memory mode: a typelib that was not pre-generated is generated in memory, never
written to Program Files or %TEMP%.

Any failure here leaves comtypes' default behaviour in place.
"""

from __future__ import annotations

import importlib.abc
import sys

_TARGET = "comtypes.client._code_cache"


def _patch(module) -> None:  # noqa: ANN001
    create_pkg = getattr(module, "_create_comtypes_gen_package", None)
    if create_pkg is None:
        return

    def _find_gen_dir_frozen() -> None:
        create_pkg()
        return None

    module._find_gen_dir = _find_gen_dir_frozen


class _Loader(importlib.abc.Loader):
    def __init__(self, inner) -> None:  # noqa: ANN001
        self._inner = inner

    def create_module(self, spec):  # noqa: ANN001
        return self._inner.create_module(spec)

    def exec_module(self, module) -> None:  # noqa: ANN001
        self._inner.exec_module(module)
        try:  # noqa: SIM105 (no extra imports in a runtime hook)
            _patch(module)
        except Exception:  # never break comtypes because of this hook
            pass

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):  # noqa: ANN001
        if fullname != _TARGET:
            return None
        sys.meta_path.remove(self)  # one shot
        for finder in sys.meta_path:
            find = getattr(finder, "find_spec", None)
            if find is None:
                continue
            spec = find(fullname, path, target)
            if spec is not None:
                if spec.loader is not None and hasattr(spec.loader, "exec_module"):
                    spec.loader = _Loader(spec.loader)
                return spec
        return None


if _TARGET not in sys.modules:
    sys.meta_path.insert(0, _Finder())
