"""The OrcaSlicer add-on: its manifest, and its entrypoint script run for real against hostile input.

The container image itself cannot be run in this environment, so these tests cover everything around it."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
ADDON = ROOT / "orcaslicer"
ENTRY = ADDON / "ha-entry.sh"


# ---------------------------------------------------------------- manifest and packaging


def test_manifest_is_consistent_and_safe_by_default():
    cfg = yaml.safe_load((ADDON / "config.yaml").read_text())
    assert cfg["slug"] == "orcaslicer" and cfg["slug"] != yaml.safe_load((ROOT / "ad5x_monitor/config.yaml").read_text())["slug"]
    assert cfg["init"] is False                                  # the image has its own s6 init
    assert cfg["stage"] == "experimental" and cfg["boot"] == "manual" and cfg["arch"] == ["amd64"]
    assert cfg["ports"] == {"3001/tcp": 3001} and cfg["webui"].startswith("https://") and "[PORT:3001]" in cfg["webui"]
    assert "ingress" not in cfg and "panel_icon" not in cfg      # no sidebar embedding: it is known to break streaming desktops
    assert {"type": "share", "read_only": False} in cfg["map"] and {"type": "addon_config", "read_only": False} in cfg["map"]
    assert set(cfg["options"]) == set(cfg["schema"]) == {"username", "password"}
    assert cfg["schema"]["password"] == "password" and cfg["options"]["password"] == ""      # no default password
    assert "privileged" not in cfg and "host_network" not in cfg and "devices" not in cfg    # no extra privileges
    tr = yaml.safe_load((ADDON / "translations/en.yaml").read_text())
    assert "# % + = -" in tr["configuration"]["password"]["description"]          # a ' #' in unquoted YAML silently cuts the text off
    assert set(tr["configuration"]) == {"username", "password"} and "3001/tcp" in tr["network"]


def test_image_build_uses_the_published_base_and_the_wrapper():
    build = yaml.safe_load((ADDON / "build.yaml").read_text())["build_from"]
    dockerfile = (ADDON / "Dockerfile").read_text()
    assert build == {"amd64": "lscr.io/linuxserver/orcaslicer:latest"}
    assert "ARG BUILD_FROM=" + build["amd64"] in dockerfile and "FROM ${BUILD_FROM}" in dockerfile
    assert 'ENTRYPOINT ["/ha-entry.sh"]' in dockerfile and "COPY ha-entry.sh /ha-entry.sh" in dockerfile
    assert os.access(ENTRY, os.X_OK) and stat.S_IMODE(ENTRY.stat().st_mode) & 0o111
    assert subprocess.run(["bash", "-n", str(ENTRY)]).returncode == 0
    for f in ADDON.rglob("*"):
        if f.is_file():
            assert not any(s in f.read_text().lower() for s in ("ff-" + "5mp", "parallel" + "-7", "ghost" + "types")), f


def test_docs_state_the_requirements_and_the_risks_honestly():
    docs = (ADDON / "DOCS.md").read_text()
    for needle in ("Password", "3001", "exports", "First start", "experimental", "do not forward port 3001", "Not in the sidebar", "shared memory", "amd64"):
        assert needle in docs or needle.lower() in docs.lower(), needle


# ---------------------------------------------------------------- the entrypoint, run for real


def run_entry(tmp_path, options, args=(), config_exists=True, share_exists=False):
    """Run ha-entry.sh with a fake /init that records what it was started with."""
    opts = tmp_path / "options.json"
    if options is not None:
        opts.write_text(options if isinstance(options, str) else json.dumps(options))
    share, config = tmp_path / "share" / "orcaslicer", tmp_path / "config"
    if config_exists:
        config.mkdir()
    if share_exists:
        share.mkdir(parents=True, mode=0o700)
    init = tmp_path / "fake-init"
    record = tmp_path / "init-record.json"
    init.write_text("#!/bin/bash\nprintf '{\"user\": \"%s\", \"password\": \"%s\", \"args\": \"%s\"}' \"${CUSTOM_USER-UNSET}\" \"${PASSWORD-UNSET}\" \"$*\" > " + str(record) + "\n")
    init.chmod(0o755)
    env = {"PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}", "HA_OPTIONS_FILE": str(opts), "ORCA_SHARE_DIR": str(share),
           "ORCA_CONFIG_DIR": str(config), "ORCA_INIT": str(init)}
    proc = subprocess.run(["bash", str(ENTRY), *args], capture_output=True, text=True, env=env, timeout=30)
    started = json.loads(record.read_text()) if record.exists() else None
    return proc, started, share, config


GOOD = {"username": "orca", "password": "Abc_123.@#%+=-x"}


def test_a_good_start_passes_the_login_to_the_image_prepares_the_folder_and_hides_the_password(tmp_path):
    proc, started, share, config = run_entry(tmp_path, GOOD, args=("--flag", "two words"))
    assert proc.returncode == 0, proc.stderr
    assert started == {"user": "orca", "password": GOOD["password"], "args": "--flag two words"}      # exec'd the image's init with its arguments
    assert stat.S_IMODE(share.stat().st_mode) == 0o1777                                                  # sticky, world-readable
    assert (config / "exports").is_symlink() and (config / "exports").resolve() == share.resolve()
    assert GOOD["password"] not in proc.stdout + proc.stderr and "Starting OrcaSlicer" in proc.stdout     # the password is never printed


@pytest.mark.parametrize("password", ["", "short", "1234567", "has space 1234", "quote'1234567", 'dq"1234567', "dollar$1234567", "back`tick1234", "semi;colon1234",
                                      "new\nline12345", "ünicode12345", "x" * 65, "pipe|1234567", "amp&1234567", "$(reboot)1234", "a/b/c/d/e/f", "tab\t12345678"])
def test_weak_or_dangerous_passwords_never_start_the_slicer(tmp_path, password):
    proc, started, share, config = run_entry(tmp_path, {"username": "orca", "password": password})
    assert proc.returncode == 1 and "Password" in proc.stderr
    if password and len(password) >= 8 and len(password) <= 64:
        assert "not allowed" in proc.stderr                              # says which rule was broken
    elif password:
        assert "characters long" in proc.stderr
    assert started is None and not share.exists()                    # failed before doing anything
    assert password.strip() == "" or password not in proc.stdout + proc.stderr


@pytest.mark.parametrize("username", ["", " ", "a b", "a;b", "a" * 33, "$(id)", "`id`", "ü", "a\nb", "a'b"])
def test_bad_usernames_are_refused(tmp_path, username):
    proc, started, share, _ = run_entry(tmp_path, {"username": username, "password": "Goodpass123"})
    assert proc.returncode == 1 and "Username" in proc.stderr and started is None and not share.exists()


@pytest.mark.parametrize("options", [None, "not json", "[]", "null", '{"username": 7, "password": 8}', '{"username": "orca"}', '{"password": "Goodpass123"}', '{"username": ["orca"], "password": ["x"]}'])
def test_unreadable_or_odd_options_fail_cleanly(tmp_path, options):
    proc, started, share, _ = run_entry(tmp_path, options)
    assert proc.returncode == 1 and proc.stderr.startswith("[orcaslicer-addon] ERROR") and started is None and not share.exists()


def test_injection_through_option_values_cannot_run_anything(tmp_path):
    marker = tmp_path / "pwned"
    proc, started, *_ = run_entry(tmp_path, {"username": f"orca;touch {marker}", "password": f"Goodpass123$(touch {marker})"})
    assert proc.returncode == 1 and started is None and not marker.exists()


def test_existing_folders_and_links_are_handled(tmp_path):
    proc, started, share, config = run_entry(tmp_path, GOOD, share_exists=True)
    assert proc.returncode == 0 and stat.S_IMODE(share.stat().st_mode) == 0o1777                         # an existing private folder is opened up
    (config / "exports").unlink()
    (config / "exports").mkdir()                                                                          # a real folder the user made is left alone
    (config / "exports" / "mine.txt").write_text("keep")
    proc2, *_ = run_entry_again(tmp_path, GOOD)
    assert proc2.returncode == 0 and not (config / "exports").is_symlink() and (config / "exports" / "mine.txt").read_text() == "keep"
    (config / "exports" / "mine.txt").unlink()
    (config / "exports").rmdir()
    os.symlink("/nonexistent", config / "exports")                                                        # a stale link is refreshed
    proc3, *_ = run_entry_again(tmp_path, GOOD)
    assert proc3.returncode == 0 and (config / "exports").resolve() == share.resolve()


def run_entry_again(tmp_path, options):
    """Re-run against the same folders (run_entry creates them, so call the script directly)."""
    init = tmp_path / "fake-init"
    env = {"PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}", "HA_OPTIONS_FILE": str(tmp_path / "options.json"),
           "ORCA_SHARE_DIR": str(tmp_path / "share" / "orcaslicer"), "ORCA_CONFIG_DIR": str(tmp_path / "config"), "ORCA_INIT": str(init)}
    return subprocess.run(["bash", str(ENTRY)], capture_output=True, text=True, env=env, timeout=30), None


def test_a_missing_config_folder_is_not_fatal(tmp_path):
    proc, started, share, config = run_entry(tmp_path, GOOD, config_exists=False)
    assert proc.returncode == 0 and started and share.is_dir() and not config.exists()
