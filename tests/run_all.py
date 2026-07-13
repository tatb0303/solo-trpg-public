"""Run the maintained product regression suites in isolated subprocesses."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SUITES = [
    "test_storage_reliability.py",
    "test_operations_recovery.py",
    "test_auth_security.py",
    "test_http_security.py",
    "test_authorization_security.py",
    "test_core_security.py",
    "test_resources.py",
    "test_visibility.py",
    "test_human_dm_flow.py",
    "test_ai_provider.py",
    "test_ai_connections.py",
    "test_linux_credentials.py",
    "test_byok_security.py",
    "test_local_admin_isolation.py",
    "test_ai_dm.py",
    "test_archive.py",
    "test_public_release.py",
    "test_windows_package_paths.py",
    "test_product_flow.py",
]


def main() -> None:
    for name in SUITES:
        path = ROOT / "tests" / name
        print(f"RUN {name}", flush=True)
        result = subprocess.run([sys.executable, "-B", str(path)], cwd=ROOT, check=False)
        if result.returncode:
            raise SystemExit(f"FAIL {name}: exit {result.returncode}")
    print(f"PASS: {len(SUITES)} maintained product regression suites")


if __name__ == "__main__":
    main()
