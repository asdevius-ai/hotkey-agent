"""Resolve ``comtypes.gen`` from the build-local pre-generated directory (see packaging/gen_comtypes.py).

Without this, PyInstaller would look for ``comtypes.gen`` inside the installed comtypes package, which
either does not exist or holds whatever a source run happened to generate there.
"""

import os


def pre_find_module_path(api):  # noqa: ANN001, ANN201
    root = os.environ.get("HK_COMTYPES_GEN_ROOT")
    if root:
        api.search_dirs = [os.path.join(root, "comtypes")]
