"""Earn actual installed-client runtime readiness using the runner's exact packages.

Test fixture only: no pip install or manually fabricated readiness record. The
canonical runtime audit and conformance owner verify packages before publishing.
"""
from pathlib import Path
import os
import site
import sys
import venv

sys.dont_write_bytecode = True


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: installed_client_runtime.py DISTRIBUTION")
    root = Path(sys.argv[1]).resolve(strict=True)
    sys.path[:0] = [str(root / "cli"), str(root / "src/brain-core/scripts")]
    from _distribution import verify_distribution
    from _common import _venv
    verify_distribution(root)
    os.environ.pop("BRAIN_VENV_LAUNCHER", None)
    os.environ["PIP_NO_INDEX"] = "1"
    os.environ["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    requirements = root / "src/brain-core/brain_mcp/requirements.txt"
    destination = _venv.venv_dir_for(requirements, launcher=Path(sys.executable))
    venv.EnvBuilder(with_pip=False, symlinks=os.name == "posix").create(destination)
    packages = destination / ("Lib/site-packages" if os.name == "nt" else
        f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
    (packages / "brain-test-packages.pth").write_text(
        "".join(f"import site; site.addsitedir({path!r})\n" for path in site.getsitepackages()), encoding="utf-8")
    python = _venv.venv_python(destination)
    # Fail before conform_runtime's repair branch if the test environment does
    # not actually satisfy shipped pins; never turn a test into provisioning.
    _venv.verify_runtime_versions(python, requirements, timeout=30)
    _venv.conform_runtime(python, requirements, timeout=30)
    tag = _venv.python_tag(python)
    if not _venv.runtime_is_verified(python, requirements, tag):
        raise SystemExit("actual runtime readiness was not established")
    print(python)


if __name__ == "__main__":
    main()
