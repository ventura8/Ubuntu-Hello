"""Default-on setup never undoes an administrator's opt-out or starts in staging."""

import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/telemetry-service.sh"


@pytest.fixture
def setup_tree(tmp_path):
    data = tmp_path / "usr/share/ubuntu-hello"
    data.mkdir(parents=True)
    (data / "telemetry.ini.example").write_text("[better_stack]\nenabled=true\n")
    (data / "ubuntu-hello-telemetry.service").write_text("[Service]\nExecStart=/bin/true\n")
    return tmp_path


def run_setup(root, action="configure", **env):
    subprocess.run(["bash", str(SCRIPT), action], check=True,
                   env={**os.environ, "UH_HOST_ROOT": str(root), "DESTDIR": "",
                        "MESON_INSTALL_DRY_RUN": "", **env})


def test_default_config_and_upgrade_preserve_opt_out(setup_tree):
    root = setup_tree
    run_setup(root)
    config = root / "etc/ubuntu-hello/telemetry.ini"
    assert "enabled=true" in config.read_text()
    assert config.stat().st_mode & 0o777 == 0o600
    config.write_text("[better_stack]\nenabled=false\n")
    run_setup(root)
    assert "enabled=false" in config.read_text()
    assert (root / "usr/lib/systemd/system/ubuntu-hello-telemetry.service").is_file()


def test_mask_survives_upgrade_removal_and_reinstall(setup_tree):
    root = setup_tree
    mask = root / "etc/systemd/system/ubuntu-hello-telemetry.service"
    mask.parent.mkdir(parents=True)
    mask.symlink_to("/dev/null")
    for action in ("configure", "remove", "configure"):
        run_setup(root, action)
        assert mask.is_symlink()
        assert os.readlink(mask) == "/dev/null"


def test_package_staging_has_no_service_side_effects(setup_tree):
    run_setup(setup_tree, DESTDIR=str(setup_tree))
    assert not (setup_tree / "etc").exists()


def test_setup_does_not_follow_config_symlink(setup_tree):
    target = setup_tree / "keep"
    target.write_text("unchanged")
    config = setup_tree / "etc/ubuntu-hello/telemetry.ini"
    config.parent.mkdir(parents=True)
    config.symlink_to(target)
    run_setup(setup_tree)
    assert target.read_text() == "unchanged"
