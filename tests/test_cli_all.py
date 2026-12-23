import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def fake_install(tmp_path):
    """Copy the CLI next to fake check scripts that log the arguments they get."""
    shutil.copy(ROOT / "unity-offline-check", tmp_path / "unity-offline-check")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("unity_meta.py", "offline_shader_compile.py"):
        (scripts / name).write_text(
            "import sys\n"
            f"open({str(tmp_path / (name + '.log'))!r}, 'w').write(' '.join(sys.argv[1:]))\n",
            encoding="utf-8",
        )
    csharp = scripts / "offline_unity_compile.sh"
    csharp.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" > "{(tmp_path / "offline_unity_compile.sh.log").as_posix()}"\n',
        encoding="utf-8",
    )
    csharp.chmod(csharp.stat().st_mode | stat.S_IEXEC)


def run_all(tmp_path, *args):
    fake_install(tmp_path)
    proc = subprocess.run(["bash", str(tmp_path / "unity-offline-check"), "all", *args],
                          capture_output=True, text=True)
    logs = {name: (tmp_path / f"{name}.log").read_text(encoding="utf-8").strip()
            for name in ("unity_meta.py", "offline_shader_compile.py", "offline_unity_compile.sh")}
    return proc, logs


def test_all_sends_each_option_only_to_the_check_that_accepts_it(tmp_path):
    proc, logs = run_all(tmp_path, "--project", "proj", "--image-tag", "tag", "--keep",
                         "--cache", "c", "--jobs", "2", "--check-all", "-v")
    assert proc.returncode == 0, proc.stderr
    assert logs["unity_meta.py"] == "--assets proj/Assets"
    assert logs["offline_shader_compile.py"] == "--project proj --jobs 2 --check-all --verbose"
    assert logs["offline_unity_compile.sh"] == "--project proj --image-tag tag --keep --cache c --verbose"


def test_all_without_options_passes_none(tmp_path):
    proc, logs = run_all(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert logs == {"unity_meta.py": "", "offline_shader_compile.py": "", "offline_unity_compile.sh": ""}
    assert "== [1/3] Checking Unity .meta files ==" in proc.stdout


def test_all_quiet_reaches_every_check_and_drops_the_section_headers(tmp_path):
    proc, logs = run_all(tmp_path, "--project", "proj", "-q")
    assert proc.returncode == 0, proc.stderr
    assert logs == {
        "unity_meta.py": "--assets proj/Assets --quiet",
        "offline_shader_compile.py": "--project proj --quiet",
        "offline_unity_compile.sh": "--project proj --quiet",
    }
    assert proc.stdout == ""


def test_all_rejects_quiet_with_verbose_before_running_a_check(tmp_path):
    fake_install(tmp_path)
    proc = subprocess.run(["bash", str(tmp_path / "unity-offline-check"), "all", "--quiet", "--verbose"],
                          capture_output=True, text=True)
    assert proc.returncode == 2
    assert "--quiet and --verbose cannot be used together" in proc.stderr
    assert not list(tmp_path.glob("*.log"))

def test_all_rejects_sarif_before_writing_multiple_reports(tmp_path):
    fake_install(tmp_path)
    proc = subprocess.run(["bash", str(tmp_path / "unity-offline-check"), "all", "--sarif"],
                          capture_output=True, text=True)
    assert proc.returncode == 2
    assert "--sarif requires the meta or shaders subcommand" in proc.stderr
    assert not list(tmp_path.glob("*.log"))
