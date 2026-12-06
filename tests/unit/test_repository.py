"""Repository rules that are easy to break by accident."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from teva_delivery.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_the_agent_guides_are_the_same_file() -> None:
    assert (ROOT / "AGENTS.md").read_bytes() == (ROOT / "CLAUDE.md").read_bytes()


def test_every_document_the_readme_links_exists() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for line in readme.splitlines():
        if "](docs/" in line:
            target = line.split("](", 1)[1].split(")", 1)[0]
            assert (ROOT / target).is_file(), target


def test_the_mock_store_script_matches_the_deploy() -> None:
    """deploy/setup-mock-konimbo.sh writes the URL the deploy job looks for, and parses."""
    script = (ROOT / "deploy" / "setup-mock-konimbo.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    compose = (ROOT / "deploy" / "compose.konimbo-mock.yml").read_text(encoding="utf-8")
    url = re.search(r"^MOCK_URL=(\S+)$", script, re.MULTILINE)
    assert url is not None
    pattern = re.search(r"grep -Eq '\^TEVA_KONIMBO_MOCK_URL=([^']+)' deploy/runtime.env", workflow)
    assert pattern is not None
    assert re.match(pattern.group(1), url.group(1))
    assert '"TEVA_KONIMBO_MOCK_URL=$MOCK_URL"' in script
    # The token reaches the mock store from the line the script writes, cut after its name.
    token = re.search(
        r'index\(\$0, "(TEVA_KONIMBO_MOCK_TOKEN=)"\) == 1 \{ print substr\(\$0, (\d+)\)', workflow
    )
    assert token is not None
    assert int(token.group(2)) == len(token.group(1)) + 1
    assert "konimbo-mock:" in compose
    assert "MOCK=teva-delivery-production-konimbo-mock-1" in script
    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    subprocess.run(["bash", "-n", str(ROOT / "deploy" / "setup-mock-konimbo.sh")], check=True)


def test_the_cargo_script_writes_settings_the_service_reads() -> None:
    """deploy/setup-cargo.sh names only real Cargo settings, the same container, and parses."""
    script = (ROOT / "deploy" / "setup-cargo.sh").read_text(encoding="utf-8")
    names = set(re.findall(r"\bTEVA_(CARGO_[A-Z_]+)\b", script))
    assert {"CARGO_TOKEN", "CARGO_WRITES", "CARGO_CUSTOMER_CODE_EXPRESS"} <= names
    for name in names:
        assert name.lower() in Settings.model_fields, name
    konimbo = (ROOT / "deploy" / "setup-konimbo-modes.sh").read_text(encoding="utf-8")
    service = re.search(r"^SERVICE=(\S+)$", konimbo, re.MULTILINE)
    assert service is not None and service.group(0) in script
    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    subprocess.run(["bash", "-n", str(ROOT / "deploy" / "setup-cargo.sh")], check=True)


def _jobs(workflow: str) -> dict[str, str]:
    """The text of each job of a workflow, by its key."""
    body = workflow.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_every_python_job_uses_the_runners_shared_cache() -> None:
    """Every Python job offers pip the shared cache first and caches on GitHub only without it."""
    workflow = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    jobs = {name: text for name, text in _jobs(workflow).items() if "actions/setup-python@" in text}
    assert set(jobs) >= {"verify", "postgres", "storage"}
    for name, text in jobs.items():
        step = text.find("run: bash .github/shared-cache.sh pip")
        assert -1 < step < text.find("actions/setup-python@"), name
        assert "cache: ${{ steps.shared-cache.outputs.pip }}" in text, name
        assert "RUNNER_KIND: ${{ runner.environment }}" in text, name


@pytest.mark.parametrize(
    ("kind", "writable", "pip_output", "pip_dir"),
    [
        ("self-hosted", True, "", "shared"),
        ("self-hosted", False, "pip", None),
        ("github-hosted", True, "pip", None),
    ],
)
def test_the_shared_cache_script_falls_back_to_githubs_cache(
    tmp_path: Path, kind: str, writable: bool, pip_output: str, pip_dir: str | None
) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    shared = tmp_path / "shared"
    if not writable:
        shared.write_text("a file where the folder should be", encoding="utf-8")
    env_file, output_file = tmp_path / "env", tmp_path / "output"
    env_file.touch()
    output_file.touch()
    subprocess.run(
        ["bash", str(ROOT / ".github" / "shared-cache.sh"), "pip"],
        check=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "ZOOMIES_CACHE": str(shared),
            "RUNNER_KIND": kind,
            "GITHUB_ENV": str(env_file),
            "GITHUB_OUTPUT": str(output_file),
        },
    )
    assert output_file.read_text(encoding="utf-8") == f"pip={pip_output}\n"
    expected = f"PIP_CACHE_DIR={shared / 'pip'}\n" if pip_dir else ""
    assert env_file.read_text(encoding="utf-8") == expected
