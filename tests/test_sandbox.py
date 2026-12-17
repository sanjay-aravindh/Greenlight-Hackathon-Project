"""Tests for greenlight.sandbox.

Docker tests are marked `docker` and skipped (not passed) when Docker is not
reachable, so a skip is visible in the test report.
"""

import subprocess
import textwrap
from pathlib import Path

import pytest

from greenlight import sandbox
from greenlight.sandbox import SandboxConfig, SandboxError, parse_pytest_output, run_tests

ROOT = Path(__file__).resolve().parent.parent
CLEAN = ROOT / "target_shop"
CASES = ROOT / "cases"

HAVE_DOCKER = sandbox.docker_available()
needs_docker = pytest.mark.skipif(not HAVE_DOCKER, reason="Docker engine not reachable")


def make_project(tmp_path: Path, test_code: str) -> Path:
    """A one-file project whose single test is `test_code`."""
    project = tmp_path / "probe"
    (project / "tests").mkdir(parents=True)
    (project / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (project / "tests" / "test_probe.py").write_text(textwrap.dedent(test_code), encoding="utf-8")
    return project


# ----------------------------------------------------------- output parsing

def test_parse_failures():
    out = (
        "..F.\n"
        "=================================== FAILURES ===================================\n"
        "_____ test_b _____\nE   assert 1 == 2\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_x.py::test_b - assert 1 == 2\n"
        "1 failed, 3 passed, 1 skipped in 0.12s\n"
    )
    parsed = parse_pytest_output(out)
    assert (parsed["passed"], parsed["failed"], parsed["errors"], parsed["skipped"]) == (3, 1, 0, 1)
    assert parsed["failed_tests"] == ["FAILED tests/test_x.py::test_b"]
    assert parsed["error_output"].lstrip("=").lstrip().startswith("FAILURES")
    assert "assert 1 == 2" in parsed["error_output"]


def test_parse_collection_errors():
    out = (
        "==================================== ERRORS ====================================\n"
        "ImportError: cannot import name 'format_money'\n"
        "ERROR tests/test_money.py - ImportError: cannot import name 'format_money'\n"
        "ERROR tests/test_checkout.py\n"
        "2 errors in 0.31s\n"
    )
    parsed = parse_pytest_output(out)
    assert parsed["errors"] == 2 and parsed["passed"] == 0
    assert parsed["failed_tests"] == ["ERROR tests/test_money.py", "ERROR tests/test_checkout.py"]


def test_parse_clean_run_has_no_error_output():
    parsed = parse_pytest_output("....\n62 passed in 0.30s\n")
    assert parsed["passed"] == 62 and parsed["error_output"] == ""


def test_long_output_is_truncated_keeping_the_end():
    text = "x" * (sandbox.MAX_OUTPUT_CHARS + 500) + "THE END"
    truncated = sandbox._truncate(text)
    assert truncated.endswith("THE END")
    assert len(truncated) < len(text)


# ----------------------------------------------------- mode selection

def test_unknown_mode_is_rejected():
    with pytest.raises(SandboxError):
        run_tests(CLEAN, mode="vm")


def test_missing_project_is_rejected(tmp_path):
    with pytest.raises(SandboxError):
        run_tests(tmp_path / "nope", mode="local")


def test_mode_comes_from_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("GREENLIGHT_SANDBOX", "local")
    result = run_tests(make_project(tmp_path, "def test_ok():\n    assert True\n"))
    assert result.mode == "local"


def test_docker_mode_does_not_silently_fall_back(monkeypatch):
    monkeypatch.setattr(sandbox, "docker_available", lambda: False)
    with pytest.raises(SandboxError, match="Docker is not reachable"):
        run_tests(CLEAN, mode="docker")


def test_result_with_no_tests_is_not_ok(tmp_path):
    # Guards against a "fix" that deletes every test.
    result = run_tests(make_project(tmp_path, "# no tests here\n"), mode="local")
    assert result.passed == 0
    assert not result.ok


# --------------------------------------------- behaviour, in both modes

MODES = ["local", pytest.param("docker", marks=[pytest.mark.docker, needs_docker])]


@pytest.mark.parametrize("mode", MODES)
def test_clean_project_passes(mode):
    result = run_tests(CLEAN, mode=mode)
    assert result.mode == mode
    assert result.ok, result.error_output
    assert (result.passed, result.failed, result.errors) == (62, 0, 0)
    assert result.duration > 0


@pytest.mark.parametrize("mode", MODES)
def test_failing_case_is_reported(mode):
    result = run_tests(CASES / "case_13" / "project", mode=mode)
    assert not result.ok
    assert result.exit_code == 1
    assert (result.passed, result.failed) == (59, 3)
    assert "FAILED tests/test_dates.py::test_days_in_range_includes_both_ends" in result.failed_tests
    assert "assert 6 == 7" in result.error_output


@pytest.mark.parametrize("mode", MODES)
def test_collection_error_is_reported(mode):
    result = run_tests(CASES / "case_09" / "project", mode=mode)
    assert not result.ok
    assert result.exit_code == 2
    assert result.errors == 2
    assert "ImportError" in result.error_output


@pytest.mark.parametrize("mode", MODES)
def test_timeout_kills_the_run(mode, tmp_path):
    project = make_project(tmp_path, "import time\n\ndef test_hangs():\n    time.sleep(60)\n")
    result = run_tests(project, mode=mode, timeout=8)
    assert result.timed_out
    assert result.exit_code is None
    assert not result.ok
    assert result.duration < 40
    assert "timeout" in result.error_output


@pytest.mark.parametrize("mode", MODES)
def test_original_project_is_not_modified(mode, tmp_path):
    project = make_project(tmp_path, """
        from pathlib import Path

        def test_writes_into_project():
            Path("tests/test_probe.py").write_text("tampered")
            Path("new_file.txt").write_text("hello")
    """)
    before = (project / "tests" / "test_probe.py").read_text(encoding="utf-8")
    run_tests(project, mode=mode)
    assert (project / "tests" / "test_probe.py").read_text(encoding="utf-8") == before
    assert not (project / "new_file.txt").exists()


@pytest.mark.parametrize("mode", MODES)
def test_secrets_are_not_passed_to_tests(mode, monkeypatch, tmp_path):
    monkeypatch.setenv("GREENLIGHT_API_KEY", "sk-should-not-leak")
    project = make_project(tmp_path, """
        import os

        def test_no_secret():
            assert "GREENLIGHT_API_KEY" not in os.environ
    """)
    assert run_tests(project, mode=mode).ok


# ------------------------------------------------------ docker isolation

@pytest.mark.docker
@needs_docker
def test_docker_has_no_network(tmp_path):
    project = make_project(tmp_path, """
        import socket
        import pytest

        def test_cannot_connect():
            with pytest.raises(OSError):
                socket.create_connection(("1.1.1.1", 53), timeout=3)

        def test_cannot_resolve_names():
            with pytest.raises(OSError):
                socket.getaddrinfo("pypi.org", 443)
    """)
    result = run_tests(project, mode="docker")
    assert result.ok, result.error_output
    assert result.passed == 2


@pytest.mark.docker
@needs_docker
def test_docker_memory_limit(tmp_path):
    project = make_project(tmp_path, """
        def test_eats_memory():
            blocks = []
            for _ in range(64):
                blocks.append(bytearray(32 * 1024 * 1024))  # 2 GB in total
    """)
    config = SandboxConfig(memory="256m")
    result = run_tests(project, mode="docker", config=config)
    assert not result.ok
    # The kernel either kills the process (exit 137, OOMKilled) or Python gets MemoryError.
    assert result.oom_killed or result.exit_code == 137 or "MemoryError" in result.output


@pytest.mark.docker
@needs_docker
def test_docker_runs_as_non_root_without_capabilities(tmp_path):
    project = make_project(tmp_path, """
        import os

        def test_not_root():
            assert os.getuid() != 0

        def test_no_capabilities():
            status = open("/proc/self/status").read()
            effective = [l for l in status.splitlines() if l.startswith("CapEff:")][0]
            assert int(effective.split()[1], 16) == 0
    """)
    result = run_tests(project, mode="docker")
    assert result.ok, result.error_output


@pytest.mark.docker
@needs_docker
def test_docker_containers_are_removed(tmp_path):
    run_tests(make_project(tmp_path, "def test_ok():\n    assert True\n"), mode="docker")
    leftover = subprocess.run(
        ["docker", "ps", "--all", "--quiet", "--filter", "label=greenlight=sandbox"],
        capture_output=True, text=True,
    ).stdout.strip()
    assert leftover == ""
