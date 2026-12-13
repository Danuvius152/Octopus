"""Launch pytest with controller diagnostics and the selected entry's imports."""

import os
import sys


def main() -> int:
    evidence, entry, *args = sys.argv[1:]
    os.environ.pop("OCTOPUS_PYTEST_WORKER_EVENTS", None)
    native_backend = entry == "--native-backend"
    focused = entry == "--focused"
    if native_backend or focused:
        entry, *args = args
    module_entry = entry == "-m"
    if not sys.flags.safe_path:
        sys.path[0] = os.getcwd() if module_entry else os.path.dirname(os.path.realpath(entry))
    if module_entry:
        from pytest import __main__ as pytest_entry

        entry = str(pytest_entry.__file__)
        args = args[1:]
    from importlib import import_module
    from pathlib import Path
    from types import ModuleType

    scripts = Path(__file__).parent.resolve()
    if native_backend:
        # xdist copies this search path to local workers. The directory
        # exposes only the worker plugin, preserving the selected entry's imports.
        sys.path.append(str(scripts / "pytest_worker"))
        path = Path(evidence).resolve()
        events = path.with_name(f"{path.stem}-worker-events.jsonl")
        events.touch(mode=0o600, exist_ok=False)
        os.environ["OCTOPUS_PYTEST_WORKER_EVENTS"] = str(events)
        args = ["-p", "octopus_pytest_worker", *args]
    sys.argv[:] = [entry, *args]

    # Load the runner's own modules without exposing checkout paths to pytest imports.
    package = ModuleType("_octopus_pytest_diagnostics")
    package.__path__ = [str(scripts)]
    sys.modules[package.__name__] = package
    plugin = import_module(f"{package.__name__}.pytest_evidence")
    return int(plugin.run_diagnostic_pytest(Path(evidence), args, native_backend=native_backend, focused=focused))


if __name__ == "__main__":
    sys.exit(main())
