"""meta.json input "producer": the code that wrote a conversion; a merge refuses shards of different producers."""
import json
import shutil
import subprocess

import pytest

from dotaparse import convert, traj


def fake_pkg(root):
    (root / "dotaparse").mkdir(parents=True)
    (root / "dotaparse" / "traj.py").write_text("")
    (root / "pyproject.toml").write_text('[project]\nname = "dotaparse"\nversion = "9.8.7"\n')
    return str(root / "dotaparse" / "traj.py")


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                          capture_output=True, text=True, check=True).stdout.strip()


def test_env_override(tmp_path, monkeypatch):
    monkeypatch.setattr(traj, "__file__", fake_pkg(tmp_path))
    monkeypatch.setenv("DOTAPARSE_COMMIT", "0123456789abcdef0123456789abcdef01234567")
    assert traj.producer() == {"name": "dotaparse", "commit": "0123456789abcdef0123456789abcdef01234567",
                               "version": "9.8.7", "dirty": False}


@pytest.mark.skipif(shutil.which("git") is None, reason="no git")
def test_git_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("DOTAPARSE_COMMIT", raising=False)
    monkeypatch.setattr(traj, "__file__", fake_pkg(tmp_path / "repo"))
    assert traj.producer()["commit"] == "unknown" and traj.producer()["dirty"] is True  # no .git: an archive
    git(tmp_path / "repo", "init", "-q"); git(tmp_path / "repo", "add", "."); git(tmp_path / "repo", "commit", "-qm", "x")
    sha = git(tmp_path / "repo", "rev-parse", "HEAD")
    assert traj.producer() == {"name": "dotaparse", "commit": sha, "version": "9.8.7", "dirty": False}
    (tmp_path / "repo" / "dotaparse" / "traj.py").write_text("# changed\n")
    assert traj.producer()["dirty"] is True
    # a package inside some other repository is not that repository's commit
    monkeypatch.setattr(traj, "__file__", fake_pkg(tmp_path / "repo" / "vendored"))
    assert traj.producer()["commit"] == "unknown"


def shard(d, producer):
    d.mkdir(); (d / "done").write_text("ok")
    (d / "meta.json").write_text(json.dumps({"input": {"episodes_md5": ["x"], "vocab": "v", "producer": producer},
                                             "T": 301, "files": {}}))
    return d


def test_merge_refuses_mixed_producers(tmp_path):
    p = {"name": "dotaparse", "commit": "a" * 40, "version": "0.1.0", "dirty": False}
    a = shard(tmp_path / "a", p); b = shard(tmp_path / "b", {**p, "commit": "b" * 40})
    with pytest.raises(ValueError, match="written by"):
        convert.merge(tmp_path / "out", [a, b])
    c = shard(tmp_path / "c", {**p, "dirty": True})
    with pytest.raises(ValueError, match="written by"):
        convert.merge(tmp_path / "out", [a, c])
