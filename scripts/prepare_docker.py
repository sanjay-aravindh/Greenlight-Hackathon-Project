"""Prepare everything `docker compose up` needs, from the host.

1. Builds the sandbox image (greenlight-sandbox:py3.12) the tests run in.
2. Downloads the app's packages as Linux / Python 3.12 wheels into docker/app-wheels,
   so the app image installs them without network access during the build.

Step 2 exists because some networks inspect HTTPS traffic with a certificate
that containers do not trust, which breaks `pip install` inside `docker build`.
On a normal network the app image also builds without it (it falls back to PyPI).

  python scripts/prepare_docker.py
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from greenlight.sandbox import SandboxConfig, ensure_image  # noqa: E402

APP_WHEELS = ROOT / "docker" / "app-wheels"
# Linux wheel tags to accept; packages publish under different manylinux names.
PLATFORMS = ["manylinux2014_x86_64", "manylinux_2_17_x86_64", "manylinux_2_28_x86_64",
             "manylinux_2_34_x86_64", "linux_x86_64"]


def main() -> int:
    image = SandboxConfig.from_env().image
    print(f"building sandbox image {image} ...", flush=True)
    ensure_image(image, rebuild=False)

    print(f"downloading app wheels into {APP_WHEELS} ...", flush=True)
    APP_WHEELS.mkdir(parents=True, exist_ok=True)
    platform_args = [arg for p in PLATFORMS for arg in ("--platform", p)]
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "download", "--quiet", "--dest", str(APP_WHEELS),
         "--only-binary=:all:", "--python-version", "3.12", "--implementation", "cp",
         *platform_args, "-r", str(ROOT / "requirements.txt")],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        print(proc.stderr[-3000:], file=sys.stderr)
        return 1
    print(f"ok: {len(list(APP_WHEELS.glob('*.whl')))} wheels; now run: docker compose up --build")
    return 0


if __name__ == "__main__":
    sys.exit(main())
