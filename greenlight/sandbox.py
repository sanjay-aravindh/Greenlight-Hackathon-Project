"""Run a project's pytest suite in isolation and return structured results.

Two modes, chosen by the GREENLIGHT_SANDBOX environment variable:

docker (default)
    The project is copied into a fresh container that has no network, limited
    CPU, memory and process count, no Linux capabilities, and a non-root user.
    The container is deleted afterwards. Nothing is mounted from the host.

local (fallback for machines without Docker)
    The project is copied into a private temporary folder and pytest runs as a
    subprocess with a stripped environment (no API keys or other secrets) and
    a timeout. On Linux and macOS, CPU time, memory and file size are also
    capped. This mode CANNOT block network access and gives no memory limit on
    Windows, so it is weaker than docker mode.

Every result records the mode that produced it. If docker mode is selected and
Docker is unavailable, run_tests raises SandboxError instead of silently
falling back to local mode.

Command line:
    python -m greenlight.sandbox PROJECT_DIR [--mode docker|local] [--timeout S]
    python -m greenlight.sandbox --build-image
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "docker" / "sandbox.Dockerfile"

MODES = ("docker", "local")
# Installed in the docker image; must match the pins in docker/sandbox.Dockerfile.
SANDBOX_PACKAGES = ["pytest==9.2.0", "python-dateutil==4.0.0"]
MAX_OUTPUT_CHARS = 20_000  # keep results (and model prompts) a sane size

# -B: no .pyc files, -s: ignore the user's site-packages.
# -p no:cacheprovider stops pytest writing .pytest_cache into the project.
PYTEST_ARGS = ["-B", "-s", "-m", "pytest", "-q", "-p", "no:cacheprovider",
               "-rfE", "--tb=short", "--color=no"]
COPY_IGNORE = shutil.ignore_patterns(".git", ".venv", "__pycache__", ".pytest_cache", "*.pyc")


class SandboxError(Exception):
    """The sandbox itself could not run (as opposed to the tests failing)."""


@dataclass
class SandboxResult:
    mode: str
    exit_code: int | None  # None when the run was killed by the timeout
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    duration: float = 0.0  # seconds, wall clock for the whole sandbox run
    timed_out: bool = False
    oom_killed: bool = False
    failed_tests: list[str] = field(default_factory=list)
    error_output: str = ""  # failure and error sections of the pytest output
    output: str = ""        # full pytest output (truncated if very long)

    @property
    def ok(self) -> bool:
        """True only if pytest finished, exited 0 and actually ran tests."""
        return self.exit_code == 0 and not self.timed_out and self.passed > 0

    def to_dict(self) -> dict:
        return {**asdict(self), "ok": self.ok}


@dataclass
class SandboxConfig:
    mode: str = "docker"
    timeout: float = 120.0
    image: str = "greenlight-sandbox:py3.12"
    cpus: str = "1"
    memory: str = "512m"
    pids_limit: int = 128
    python: str = sys.executable  # interpreter used by local mode

    @classmethod
    def from_env(cls) -> "SandboxConfig":
        env = os.environ
        return cls(
            mode=env.get("GREENLIGHT_SANDBOX", "docker").strip().lower(),
            timeout=float(env.get("GREENLIGHT_SANDBOX_TIMEOUT", "120")),
            image=env.get("GREENLIGHT_SANDBOX_IMAGE", "greenlight-sandbox:py3.12"),
            cpus=env.get("GREENLIGHT_SANDBOX_CPUS", "1"),
            memory=env.get("GREENLIGHT_SANDBOX_MEMORY", "512m"),
            pids_limit=int(env.get("GREENLIGHT_SANDBOX_PIDS", "128")),
            python=env.get("GREENLIGHT_SANDBOX_PYTHON", sys.executable),
        )


# ---------------------------------------------------------------- public API

def run_tests(project_dir, mode: str | None = None, timeout: float | None = None,
              config: SandboxConfig | None = None) -> SandboxResult:
    """Run pytest on a copy of `project_dir`. The original folder is never touched."""
    config = config or SandboxConfig.from_env()
    mode = (mode or config.mode).lower()
    timeout = timeout if timeout is not None else config.timeout
    if mode not in MODES:
        raise SandboxError(f"unknown sandbox mode {mode!r}; use one of {MODES}")
    project = Path(project_dir).resolve()
    if not project.is_dir():
        raise SandboxError(f"project folder not found: {project}")

    started = time.monotonic()
    if mode == "docker":
        result = _run_docker(project, timeout, config)
    else:
        result = _run_local(project, timeout, config)
    result.duration = round(time.monotonic() - started, 3)
    return result


def docker_available() -> bool:
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                              capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def sandbox_status(config: "SandboxConfig") -> tuple[bool, str]:
    """(ready, detail) for the health endpoint: can a test run start right now?"""
    if config.mode == "local":
        return True, "local mode (no network isolation for test code)"
    if not docker_available():
        return False, "docker daemon not reachable"
    if _docker(["image", "inspect", config.image], check=False).returncode != 0:
        return False, f"image {config.image} missing: run python -m greenlight.sandbox --build-image"
    return True, f"docker, image {config.image}"


def ensure_image(image: str, rebuild: bool = False) -> None:
    """Build the sandbox image if it does not exist yet."""
    if not rebuild and _docker(["image", "inspect", image], check=False).returncode == 0:
        return
    _download_wheels()
    proc = _docker(["build", "-t", image, "-f", str(DOCKERFILE), str(DOCKERFILE.parent)],
                   timeout=900, check=False)
    if proc.returncode != 0:
        raise SandboxError(f"building {image} failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")


def _download_wheels() -> None:
    """Fetch the image's packages on the host, as Linux / Python 3.12 wheels."""
    wheels = DOCKERFILE.parent / "wheels"
    wheels.mkdir(exist_ok=True)
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "download", "--quiet", "--dest", str(wheels),
         "--only-binary=:all:", "--python-version", "3.12",
         "--platform", "manylinux2014_x86_64", "--implementation", "cp",
         *SANDBOX_PACKAGES],
        capture_output=True, text=True, timeout=600,
    )
    if proc.returncode != 0:
        raise SandboxError(f"downloading sandbox wheels failed:\n{proc.stderr[-2000:]}")


# ------------------------------------------------------------- output parsing

_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)\b")
_SUMMARY_LINE = re.compile(r"\bin \d+(\.\d+)?s\b")
_SECTION = re.compile(r"^=+ (FAILURES|ERRORS) =+$", re.MULTILINE)


def parse_pytest_output(output: str) -> dict:
    """Pull counts, failing test ids and the failure section out of `pytest -q -rfE` output."""
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    # The summary is the last line that looks like "3 failed, 59 passed in 0.41s".
    for line in reversed(output.splitlines()):
        if _SUMMARY_LINE.search(line) and (_COUNT.search(line) or "no tests ran" in line):
            for number, kind in _COUNT.findall(line):
                key = "errors" if kind.startswith("error") else kind
                if key in counts:
                    counts[key] = int(number)
            break

    failed_tests = []
    for line in output.splitlines():
        if line.startswith(("FAILED ", "ERROR ")):
            failed_tests.append(line.split(" - ")[0].strip())

    match = _SECTION.search(output)
    error_output = output[match.start():] if match else ""
    return {**counts, "failed_tests": failed_tests, "error_output": _truncate(error_output)}


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    # Keep the end: that is where pytest puts the summary.
    return "[... output truncated ...]\n" + text[-MAX_OUTPUT_CHARS:]


def _build_result(mode: str, exit_code: int | None, output: str,
                  timed_out: bool = False, oom_killed: bool = False) -> SandboxResult:
    parsed = parse_pytest_output(output)
    if timed_out:
        parsed["error_output"] = (parsed["error_output"] + "\n[sandbox] test run killed: timeout").strip()
    if oom_killed:
        parsed["error_output"] = (parsed["error_output"] + "\n[sandbox] test run killed: out of memory").strip()
    if exit_code not in (0, None) and not parsed["error_output"]:
        parsed["error_output"] = _truncate(output)  # e.g. a crash before pytest's own report
    return SandboxResult(mode=mode, exit_code=exit_code, timed_out=timed_out,
                         oom_killed=oom_killed, output=_truncate(output), **parsed)


# ---------------------------------------------------------------- docker mode

def _docker(args: list[str], timeout: float = 60, check: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(["docker", *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxError(f"docker {args[0]} failed: {exc}") from exc
    if check and proc.returncode != 0:
        raise SandboxError(f"docker {args[0]} failed: {proc.stderr.strip()}")
    return proc


def _run_docker(project: Path, timeout: float, config: SandboxConfig) -> SandboxResult:
    if not docker_available():
        raise SandboxError("docker mode selected but Docker is not reachable "
                           "(start Docker, or set GREENLIGHT_SANDBOX=local)")
    ensure_image(config.image)

    container = None
    with tempfile.TemporaryDirectory(prefix="greenlight-stage-") as stage:
        staged = Path(stage) / "project"
        # symlinks=True copies links as links, so no host file is pulled in through one.
        shutil.copytree(project, staged, ignore=COPY_IGNORE, symlinks=True)
        try:
            container = _docker([
                "create",
                "--network", "none",
                "--cpus", config.cpus,
                "--memory", config.memory,
                "--memory-swap", config.memory,  # same as --memory: no swap
                "--pids-limit", str(config.pids_limit),
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--tmpfs", "/tmp:rw,size=64m,mode=1777",
                "--label", "greenlight=sandbox",
                config.image, "python", *PYTEST_ARGS,
            ]).stdout.strip()
            # "<dir>/." copies the folder's contents rather than the folder itself.
            _docker(["cp", f"{staged}{os.sep}.", f"{container}:/work"])

            timed_out = False
            try:
                proc = subprocess.run(["docker", "start", "--attach", container],
                                      capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", timeout=timeout)
                output = proc.stdout + proc.stderr
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                _docker(["kill", container], check=False)
                output = _as_text(exc.stdout) + _as_text(exc.stderr)

            state = json.loads(_docker(["inspect", "--format", "{{json .State}}", container]).stdout)
            exit_code = None if timed_out else state.get("ExitCode")
            return _build_result("docker", exit_code, output,
                                 timed_out=timed_out, oom_killed=bool(state.get("OOMKilled")))
        finally:
            if container:
                _docker(["rm", "--force", container], check=False)


def _as_text(data) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


# ----------------------------------------------------------------- local mode

def _run_local(project: Path, timeout: float, config: SandboxConfig) -> SandboxResult:
    # mkdtemp creates the folder readable only by the current user.
    workdir = Path(tempfile.mkdtemp(prefix="greenlight-sbx-"))
    try:
        staged = workdir / "project"
        shutil.copytree(project, staged, ignore=COPY_IGNORE, symlinks=True)
        home = workdir / "home"
        home.mkdir()

        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True  # own process group, so we can kill all of it
            kwargs["preexec_fn"] = _posix_limits(timeout, config.memory)

        proc = subprocess.Popen(
            [config.python, *PYTEST_ARGS], cwd=staged, env=_minimal_env(home),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", **kwargs,
        )
        try:
            output, _ = proc.communicate(timeout=timeout)
            return _build_result("local", proc.returncode, output)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            output, _ = proc.communicate()
            return _build_result("local", None, output or "", timed_out=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _minimal_env(home: Path) -> dict:
    """Only what Python needs to start. API keys and other secrets are left out."""
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG")
           if key in os.environ}
    for key in ("HOME", "USERPROFILE", "TMP", "TEMP", "TMPDIR"):
        env[key] = str(home)
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONIOENCODING="utf-8")
    # Point proxies at a closed port so HTTP clients that honour them fail fast.
    # This does not stop raw sockets: local mode has no real network isolation.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env[key] = "http://127.0.0.1:9"
    return env


def _memory_bytes(text: str) -> int:
    units = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
    text = text.strip().lower()
    if text[-1] in units:
        return int(float(text[:-1]) * units[text[-1]])
    return int(text)


def _posix_limits(timeout: float, memory: str):
    def apply():
        import resource
        cpu = int(timeout) + 5
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        mem = _memory_bytes(memory)
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        size = 50 * 1024 ** 2
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
    return apply


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill pytest and anything it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ---------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run a project's tests in the GreenLight sandbox.")
    parser.add_argument("project", nargs="?", help="project folder to test")
    parser.add_argument("--mode", choices=MODES, help="overrides GREENLIGHT_SANDBOX")
    parser.add_argument("--timeout", type=float, help="seconds before the run is killed")
    parser.add_argument("--build-image", action="store_true", help="(re)build the docker image")
    args = parser.parse_args(argv)

    if args.build_image:
        image = SandboxConfig.from_env().image
        ensure_image(image, rebuild=True)
        print(f"built {image}")
        return 0
    if not args.project:
        parser.error("give a project folder or --build-image")
    result = run_tests(args.project, mode=args.mode, timeout=args.timeout).to_dict()
    result.pop("output")  # the full log is long; error_output has what matters
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
