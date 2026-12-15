"""A release deploys itself: the chart pin in `deploy/` follows the release.

`deploy/kustomization.yaml` on `main` IS the first-party deployment -- ArgoCD
syncs whatever chart version it names. `release.yml` ends by running
`scripts/bump-deploy-pin.sh` and committing the result, so the script is the
only thing that ever rewrites that pin unattended. These tests hold it to the
three properties that matter there: it changes the pin and nothing else, it
never moves a deployment backwards (a hotfix tag on an old line must not
downgrade what runs), and it refuses a file it does not fully understand
instead of guessing.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "bump-deploy-pin.sh"
KUSTOMIZATION = ROOT / "deploy" / "kustomization.yaml"
RELEASE = ROOT / ".github" / "workflows" / "release.yml"

PINNED = """\
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: beherouter
helmCharts:
  - name: beherouter
    repo: oci://ghcr.io/behemotion/charts
    # a comment that mentions version: "9.9.9" must survive untouched
    version: "0.1.10"
    releaseName: beherouter
    valuesFile: values.yaml
"""


def _bump(version: str, file: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), version, str(file)],
        capture_output=True,
        text=True,
        check=False,
    )


def _pin(file: Path) -> str:
    (chart,) = yaml.safe_load(file.read_text())["helmCharts"]
    return chart["version"]


@pytest.fixture
def pinned(tmp_path: Path) -> Path:
    file = tmp_path / "kustomization.yaml"
    file.write_text(PINNED)
    return file


def test_a_newer_chart_moves_the_pin_and_nothing_else(pinned: Path) -> None:
    r = _bump("0.1.11", pinned)

    assert r.returncode == 0, r.stderr
    assert _pin(pinned) == "0.1.11"
    assert pinned.read_text() == PINNED.replace('    version: "0.1.10"', '    version: "0.1.11"')
    assert "0.1.10 -> 0.1.11" in r.stdout


def test_the_same_chart_leaves_the_file_byte_identical(pinned: Path) -> None:
    r = _bump("0.1.10", pinned)

    assert r.returncode == 0, r.stderr
    assert pinned.read_text() == PINNED
    assert "unchanged" in r.stdout


@pytest.mark.parametrize("older", ["0.1.9", "0.0.99"])
def test_an_older_chart_never_downgrades_the_deployment(pinned: Path, older: str) -> None:
    # 0.1.9 < 0.1.10 only when compared as versions, not as strings.
    r = _bump(older, pinned)

    assert r.returncode == 0, r.stderr
    assert pinned.read_text() == PINNED
    assert "skipped" in r.stdout


@pytest.mark.parametrize(
    "version",
    ["", "v0.1.11", "0.1", "0.1.11-rc1", '0.1.11"\n    repo: oci://elsewhere', "0.1.11; id"],
)
def test_anything_but_a_plain_release_version_is_refused(pinned: Path, version: str) -> None:
    r = _bump(version, pinned)

    assert r.returncode == 2
    assert pinned.read_text() == PINNED


@pytest.mark.parametrize(
    "text",
    [
        PINNED.replace('    version: "0.1.10"\n', ""),
        PINNED + '  - name: other\n    version: "1.0.0"\n',
    ],
    ids=["no pin", "two pins"],
)
def test_a_file_without_exactly_one_pin_is_refused(tmp_path: Path, text: str) -> None:
    file = tmp_path / "kustomization.yaml"
    file.write_text(text)

    r = _bump("0.1.11", file)

    assert r.returncode == 2
    assert file.read_text() == text


def test_the_committed_kustomization_is_one_the_script_can_bump(tmp_path: Path) -> None:
    file = tmp_path / "kustomization.yaml"
    file.write_text(KUSTOMIZATION.read_text())

    r = _bump("999.0.0", file)

    assert r.returncode == 0, r.stderr
    assert _pin(file) == "999.0.0"


def test_the_release_ends_by_committing_the_pin_to_main() -> None:
    jobs = yaml.safe_load(RELEASE.read_text())["jobs"]
    deploy = jobs["deploy"]

    # After the chart is published: a pin to a chart that does not exist yet
    # would fail the sync of a healthy deployment.
    assert deploy["needs"] == "chart"
    assert deploy["permissions"] == {"contents": "write"}
    assert any("scripts/bump-deploy-pin.sh" in step.get("run", "") for step in deploy["steps"])
