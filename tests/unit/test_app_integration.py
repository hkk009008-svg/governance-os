"""Checked-in desktop-app adapters all launch the same bounded team server."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
import venv
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _configs() -> dict[str, dict]:
    codex = tomllib.loads((ROOT / ".codex/config.toml").read_text(encoding="utf-8"))[
        "mcp_servers"
    ]["pipeline-team"]
    claude = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]["pipeline-team"]
    agy = json.loads((ROOT / ".agents/plugins/pipeline-team/mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]["pipeline-team"]
    return {"codex": codex, "claude": claude, "agy": agy}


def test_all_three_apps_have_project_scoped_mcp_adapters() -> None:
    configs = _configs()
    assert set(configs) == {"codex", "claude", "agy"}

    for member, config in configs.items():
        assert config["args"] == ["--exec-path=./pipeline", "pipeline-team", "--member", member]
        assert config["command"] == "git"
        assert set(config) <= {"type", "command", "args", "cwd", "env"}
    assert configs["agy"]["cwd"] == "../../.."
    assert (ROOT / ".agents/plugins/pipeline-team" / configs["agy"]["cwd"]).resolve() == ROOT.resolve()


def test_no_app_adapter_contains_absolute_machine_specific_paths() -> None:
    texts = [
        (ROOT / ".codex/config.toml").read_text(encoding="utf-8"),
        (ROOT / ".mcp.json").read_text(encoding="utf-8"),
        (ROOT / ".agents/plugins/pipeline-team/mcp_config.json").read_text(encoding="utf-8"),
    ]
    assert all("/Users/" not in text and "/Volumes/" not in text for text in texts)


def test_worktree_launcher_uses_primary_venv_and_worktree_code(tmp_path: Path) -> None:
    primary, linked = tmp_path / "primary checkout", tmp_path / "linked checkout"
    (primary / "bin").mkdir(parents=True)
    shutil.copy2(ROOT / "bin/pipeline", primary / "bin/pipeline")
    (primary / "pipeline").mkdir()
    (primary / "pipeline/cli.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps([sys.prefix, __file__, os.environ.get('GIT_INDEX_FILE')]))\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=primary, check=True)
    subprocess.run(["git", "add", "bin/pipeline", "pipeline/cli.py"], cwd=primary, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "launcher fixture"], cwd=primary, check=True)
    subprocess.run(["git", "worktree", "add", "--quiet", "--detach", str(linked)],
                   cwd=primary, check=True)
    venv.EnvBuilder(with_pip=False).create(primary / ".venv")
    shell = "/bin/sh"
    if os.name == "nt":
        from team_windows import repository_git
        shell = str(Path(repository_git()).parents[1] / "bin/sh.exe")
    completed = subprocess.run(
        [shell, "bin/pipeline"], cwd=linked, capture_output=True, text=True,
        env={**os.environ, "GIT_INDEX_FILE": "unused-index"}, check=True,
    )
    prefix, script, index = json.loads(completed.stdout)
    assert Path(prefix).resolve() == (primary / ".venv").resolve()
    assert Path(script).resolve() == (linked / "pipeline/cli.py").resolve()
    assert index is None
