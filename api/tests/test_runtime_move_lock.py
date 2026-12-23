"""Moving an agent's runtime in a room that keeps its own repositories
(issue #704). The push writes the new head through a session of its own
(`RoomRepoStore.pushed`), so the request's session must not be holding
SQLite's write lock when the push runs. It used to: `move_agent` changed the
row, then asked who the agent keeps in mind (`people_for`), and that query
flushed the change and opened a write transaction."""

from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from kobo_api import runtime
from kobo_api.kinds import KIND_DIRECTORY
from kobo_api.models import GRANT_ROLE_MANAGE, Agent, AgentUserGrant, Base, RoomRepo

ROOM_RUNTIME = "reg.example/daedalus-runtime:v0.18.0"


def test_a_runtime_move_leaves_the_database_free_for_the_push(tmp_path, monkeypatch):
    # A short busy timeout, so the old behaviour fails fast instead of waiting 5 s.
    engine = create_engine(
        f"sqlite:///{tmp_path}/kobo.db", connect_args={"check_same_thread": False, "timeout": 0.2}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as setup:
        setup.add(Agent(
            name="onigiri", persona="helpful-generalist", model_id="openai/m", kind=KIND_DIRECTORY,
            repo_full_name="room/onigiri", created_by="owner@example.com", memory_on=True,
            built_runtime_image="docker.io/library/daedalus-runtime:bento",
        ))
        setup.add(AgentUserGrant(agent_name="onigiri", email="Helper@Example.com", role=GRANT_ROLE_MANAGE))
        setup.commit()

    pushed: dict = {}

    def push_like_a_room_repo(_github, repo, runtime_image, **kwargs):
        # What `RoomRepoStore.pushed` does: write the new head through its own session.
        with factory() as other:
            other.add(RoomRepo(name=repo, head="new", bundle=b"", updated_at=datetime.now(UTC).replace(tzinfo=None)))
            other.commit()
        pushed.update(kwargs, runtime_image=runtime_image)
        return "new"

    monkeypatch.setattr(runtime, "commit_runtime_image", push_like_a_room_repo)

    session = factory()
    agent = session.query(Agent).filter_by(name="onigiri").one()
    move = runtime.move_agent(object(), agent, ROOM_RUNTIME, room_runtime=ROOM_RUNTIME)
    session.commit()

    assert move.sha == "new"
    assert pushed["runtime_image"] == ROOM_RUNTIME
    assert pushed["people"] == ["helper@example.com", "owner@example.com"]
    with factory() as check:
        row = check.query(Agent).filter_by(name="onigiri").one()
        assert row.built_runtime_image == ROOM_RUNTIME and row.runtime_image is None
        assert check.get(RoomRepo, "room/onigiri").head == "new"
    session.close()
