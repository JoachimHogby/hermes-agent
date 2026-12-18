"""Keep source installers and recovery paths aligned with the package graph."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tools.lazy_deps import feature_specs

ROOT = Path(__file__).resolve().parents[1]
PS = (ROOT / "scripts/install.ps1").read_text(encoding="utf-8")


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_desktop_node_versions(shell):
    if not shutil.which(shell):
        pytest.skip(f"{shell} is unavailable")
    if shell == "bash":
        source = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        function = re.search(r"(?ms)^node_satisfies_build\(\).*?^}", source).group()
        command = ["bash", "-c", function + '\nnode_satisfies_build "$1"', "test"]
    else:
        function = re.search(r"(?ms)^function Test-NodeVersionOk .*?^}", PS).group()
        command = [
            "pwsh",
            "-NoProfile",
            "-Command",
            function + "\nif (!(Test-NodeVersionOk '{version}')) { exit 1 }",
        ]

    for version, supported in [
        ("v20.19.1", False),
        ("v22.12.0", False),
        ("v22.13.0", True),
        ("23.1.0", False),
        ("v24.0.0", True),
        ("invalid", False),
    ]:
        args = (
            command + [version]
            if shell == "bash"
            else [s.replace("{version}", version) for s in command]
        )
        result = subprocess.run(args, timeout=15)
        assert result.returncode == (0 if supported else 1), version


def test_node_manifests():
    for path in ["package.json", "apps/desktop/package.json"]:
        assert (
            json.loads((ROOT / path).read_text())["engines"]["node"]
            == "^22.13.0 || >=24.0.0"
        )
    for path in [
        "website/package.json",
        "plugins/platforms/photon/sidecar/package.json",
    ]:
        assert json.loads((ROOT / path).read_text())["engines"]["node"] == ">=22.12.0"


def test_windows_discord_recovery_uses_voice_pins():
    specs = re.search(r'Import = "discord";\s+Spec = @\(([^)]+)\)', PS)
    assert specs
    assert set(re.findall(r'"([^"]+)"', specs[1])) == set(
        feature_specs("platform.discord")
    )


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_failed_node_upgrade_stops_desktop_build(shell, tmp_path):
    """The presence of npm alone must not enable an unsupported build."""
    if not shutil.which(shell):
        pytest.skip(f"{shell} is unavailable")
    if shell == "bash":
        source = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        functions = "\n".join(
            re.search(rf"(?ms)^{name}\(\).*?^}}", source).group()
            for name in ("node_satisfies_build", "install_desktop")
        )
        script = (
            functions
            + """
check_node() { HAS_NODE=false; }
node() { echo v20.19.1; }
npm() { exit 2; }
log_error() { :; }
log_warn() { :; }
log_info() { :; }
INSTALL_DIR=$PWD
install_desktop
"""
        )
        args = ["bash", "-c", script]
    else:
        functions = "\n".join(
            re.search(rf"(?ms)^function {name} .*?^}}", PS).group()
            for name in ("Test-NodeVersionOk", "Install-Desktop")
        )
        script = (
            functions
            + """
function Test-Node { $script:HasNode = $false; return $false }
function node { 'v20.19.1' }
function npm { exit 2 }
function Write-Warn($s) {}
$InstallDir = $PWD
Install-Desktop
if ($script:_StageSkippedReason -like '*Node.js*') { exit 1 }
"""
        )
        args = ["pwsh", "-NoProfile", "-Command", script]
    assert subprocess.run(args, cwd=tmp_path, timeout=15).returncode == 1
