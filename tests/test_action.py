import os
import stat
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]


def load_action():
    return yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))


def run_step(tmp_path, command, project="proj", image_tag="", root=None, sarif_directory=""):
    script = load_action()["runs"]["steps"][0]["run"]
    env = dict(os.environ,
               UOC_COMMAND=command,
               UOC_PROJECT=project,
               UOC_IMAGE_TAG=image_tag,
               UOC_SARIF_DIR=sarif_directory,
               UOC_ROOT=str(root if root is not None else tmp_path))
    return subprocess.run(["bash", "-c", script], cwd=tmp_path, env=env,
                          capture_output=True, text=True)


def fake_cli(tmp_path, fail_on=""):
    log = tmp_path / "calls.log"
    cli = tmp_path / "unity-offline-check"
    cli.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{log}"\n'
        f'[ "$1" = "{fail_on}" ] && exit 1\n'
        "exit 0\n",
        encoding="utf-8",
    )
    cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
    return log


def test_action_is_composite_with_expected_inputs():
    action = load_action()
    assert action["runs"]["using"] == "composite"
    assert set(action["inputs"]) == {"command", "project", "image-tag", "sarif-directory"}
    assert action["inputs"]["command"]["default"] == "all"
    assert action["inputs"]["project"]["default"] == "."
    assert action["inputs"]["image-tag"]["default"] == ""


@pytest.mark.parametrize("command, expected", [
    ("meta", ["meta --assets proj/Assets"]),
    ("shaders", ["shaders --project proj"]),
    ("csharp", ["csharp --project proj"]),
    ("all", ["meta --assets proj/Assets", "shaders --project proj", "csharp --project proj"]),
])
def test_each_command_calls_the_cli_with_supported_flags(tmp_path, command, expected):
    log = fake_cli(tmp_path)
    result = run_step(tmp_path, command)
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == expected


def test_image_tag_is_only_passed_to_csharp(tmp_path):
    log = fake_cli(tmp_path)
    result = run_step(tmp_path, "all", image_tag="ubuntu-2022.3.62f1-base-3")
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "meta --assets proj/Assets",
        "shaders --project proj",
        "csharp --project proj --image-tag ubuntu-2022.3.62f1-base-3",
    ]


def test_all_runs_every_check_and_reports_a_failure(tmp_path):
    log = fake_cli(tmp_path, fail_on="meta")
    result = run_step(tmp_path, "all")
    assert result.returncode == 1
    assert len(log.read_text(encoding="utf-8").splitlines()) == 3


def test_unknown_command_fails(tmp_path):
    log = fake_cli(tmp_path)
    result = run_step(tmp_path, "lint")
    assert result.returncode == 2
    assert "Unknown command 'lint'" in result.stdout
    assert not log.exists()


def test_meta_command_runs_the_real_check(tmp_path):
    assets = tmp_path / "proj" / "Assets"
    assets.mkdir(parents=True)
    (assets / "Player.cs").write_text("public class Player {}", encoding="utf-8")

    result = run_step(tmp_path, "meta", root=ROOT)
    assert result.returncode == 1
    assert "missing .meta: Assets/Player.cs" in result.stdout

    subprocess.run(["python3", str(ROOT / "scripts" / "unity_meta.py"), "--assets", str(assets), "--fix"],
                   check=True, capture_output=True)
    assert run_step(tmp_path, "meta", root=ROOT).returncode == 0

def test_sarif_all_writes_separate_reports_even_when_a_check_fails(tmp_path):
    log = fake_cli(tmp_path, fail_on="meta")
    result = run_step(tmp_path, "all", sarif_directory="report files")
    assert result.returncode == 1
    assert log.read_text(encoding="utf-8").splitlines() == [
        "meta --assets proj/Assets --sarif",
        "shaders --project proj --sarif",
        "csharp --project proj",
    ]
    assert sorted(p.name for p in (tmp_path / "report files").iterdir()) == [
        "meta.sarif", "shaders.sarif",
    ]


def test_sarif_csharp_rejected_without_running_check(tmp_path):
    log = fake_cli(tmp_path)
    result = run_step(tmp_path, "csharp", sarif_directory="reports")
    assert result.returncode == 2
    assert not log.exists()
