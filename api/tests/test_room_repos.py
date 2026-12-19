"""The repositories the room keeps itself (`kobo_api.room_repos`): a room with
no git host still has each agent's files as a repository, held as one row in
its own database. Real git, in a temp folder."""

import subprocess
from pathlib import Path

import pytest

from kobo_api import room_repos
from kobo_api.clients import ClientError
from kobo_api.room_repos import RoomAwareGitHub, RoomRepoStore, repo_name


class _NoHost:
    """The real GitHub client's place: a room-kept repository must never reach it."""

    def __getattr__(self, name):
        raise AssertionError(f"a room-kept repository reached the git host: {name}")


def _room(session_factory, tmp_path: Path, cache: str = "cache", delivered: list | None = None) -> RoomAwareGitHub:
    on_push = (lambda repo, tree: delivered.append((repo, sorted(p.name for p in tree.iterdir() if p.name != ".git")))) \
        if delivered is not None else None
    return RoomAwareGitHub(_NoHost(), RoomRepoStore(session_factory, tmp_path / cache, on_push=on_push))


def test_an_agents_files_are_a_repository_the_room_keeps_in_its_database(session_factory, tmp_path):
    """Create, clone, change, push, read: the whole life of a room-kept
    repository with no git host. A second process (its own cache, the same
    database) sees what the first pushed; a push built on a head the room
    has since moved past is refused, never laid over the newer one; a push
    hands the new tree to whatever runs the agent."""
    delivered: list = []
    room, repo = _room(session_factory, tmp_path, delivered=delivered), repo_name("mochi")
    tree = tmp_path / "compose"
    (tree / "bundle").mkdir(parents=True)
    (tree / "bundle" / "agent.yaml").write_text("name: mochi\n")
    room.create_repo_from_dir(repo, tree)
    assert room.repo_exists(repo) and room.list_root(repo) == ["bundle"]
    first = room.head_sha(repo)

    work = tmp_path / "work"
    room.clone(repo, work)
    (work / "bundle" / "persona.md").write_text("Kind and brief.\n")
    assert room.commit_push(work, "Give it a persona") is True
    assert room.commit_push(work, "Nothing changed") is False
    second = room.head_sha(repo)
    assert second != first and room.includes(repo, second, first)
    assert room.read_file(repo, "bundle/persona.md") == "Kind and brief.\n"
    assert delivered[-1] == (repo, ["bundle"])

    other = _room(session_factory, tmp_path, cache="other-cache")   # another process of the room
    assert other.head_sha(repo) == second and other.read_file(repo, "bundle/persona.md") == "Kind and brief.\n"
    theirs = tmp_path / "theirs"
    other.clone(repo, theirs)
    (theirs / "bundle" / "agent.yaml").write_text("name: mochi\nmodel: new\n")
    assert other.commit_push(theirs, "Change its model") is True

    (work / "bundle" / "persona.md").write_text("Loud.\n")   # built on a head the room has moved past
    with pytest.raises(ClientError):
        room.commit_push(work, "A stale push")
    assert room.room_repos.head(repo) == other.head_sha(repo)

    assert room.find_pr(repo, branch="x") is None and room.latest_run(repo) is None   # it has neither
    room.room_repos.delete(repo)
    assert not other.repo_exists(repo)


def test_a_git_step_that_cannot_see_what_it_just_wrote_is_tried_again(monkeypatch, tmp_path):
    """On a folder shared from the host, a file git has just written is now
    and then not visible for a moment, and its own next step fails ("...with
    nonexistent object"). A commit said again is the same commit, so it is;
    a step that is not safe to repeat, or any other failure, is not."""
    monkeypatch.setattr(room_repos.time, "sleep", lambda _s: None)
    calls: list[str] = []

    def run(argv, **_):
        calls.append(argv[-2] if argv[-1] == "x" else argv[-1])
        fails = len(calls) == 1
        return subprocess.CompletedProcess(argv, 128 if fails else 0, "", "fatal: cannot update ref: nonexistent object c6c" if fails else "")

    monkeypatch.setattr(room_repos.subprocess, "run", run)
    assert room_repos._git(["commit", "-m", "x"], cwd=tmp_path).returncode == 0 and len(calls) == 2

    calls.clear()
    monkeypatch.setattr(room_repos.subprocess, "run",
                        lambda argv, **_: subprocess.CompletedProcess(argv, 128, "", "fatal: nonexistent object c6c"))
    with pytest.raises(ClientError, match="git push failed"):
        room_repos._git(["push", "origin"], cwd=tmp_path)
