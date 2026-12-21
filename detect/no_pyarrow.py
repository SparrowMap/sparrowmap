"""Import this first to keep pyarrow out of the process: arrow.dll crashes it (0xc0000005) and nothing here needs it.

pandas pulls pyarrow in when it is installed. `sys.modules["pyarrow"] = None` also blocks it, but scikit-learn reads
sys.modules["pyarrow"].Table directly and dies on the None, so this makes the import fail as "not installed" instead.
"""
import sys


class _NoPyarrow:
    def find_spec(self, name, path=None, target=None):
        if name == "pyarrow" or name.startswith("pyarrow."):
            raise ModuleNotFoundError(f"No module named {name!r} (blocked by detect/no_pyarrow.py)", name=name)
        return None


if "pyarrow" not in sys.modules and not any(type(f).__name__ == "_NoPyarrow" for f in sys.meta_path):
    sys.meta_path.insert(0, _NoPyarrow())
