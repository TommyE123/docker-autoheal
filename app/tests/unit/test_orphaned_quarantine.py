"""
Quarantine entries whose container was removed (issue #491).

Quarantine is stored by recovery ID so it survives recreation, which leaves the entry
of a container removed for good with no container to release it through.
``GET /api/quarantine`` lists every stored key with the container it matches, and
``POST /api/quarantine/release`` releases a key no container matches. A key that a
container, running or stopped, still matches is refused, so a recreated container
keeps its quarantine and is still released automatically once it is stable.
"""

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.errors import get_docker_client
from app.api.models import QuarantineReleaseRequest
from app.api.routes.containers import (
    list_containers,
    list_quarantine,
    release_quarantine_entry,
)
from app.config.config_manager import PersistenceError, config_manager
from app.tests.unit.conftest import after_backoff, make_container, until_stable
from app.tests.unit.test_api_routing import _request

COMPOSE_LABELS = {
    "autoheal": "true",
    "com.docker.compose.project": "stack",
    "com.docker.compose.service": "web",
    "com.docker.compose.container-number": "2",
}
RECOVERY_ID = "compose:stack:web#2"


def compose_container(container_id: str = "c" * 64, **kwargs):
    """A Compose replica with recovery ID ``compose:stack:web#2``."""
    return make_container(
        name="stack-web-2", container_id=container_id, labels=COMPOSE_LABELS, **kwargs
    )


@pytest.fixture
def wired_api(monkeypatch, docker_client, engine):
    """Point the API module's shared state at the fake Docker client/engine."""
    monkeypatch.setattr("app.api.state.docker_client", docker_client)
    monkeypatch.setattr("app.api.state.monitoring_engine", engine)
    return docker_client


async def release(key: str):
    return await release_quarantine_entry(get_docker_client(), QuarantineReleaseRequest(key=key))


async def listing() -> dict[str, str | None]:
    return {e["key"]: e["container_name"] for e in await list_quarantine(get_docker_client())}


def test_compose_fixture_recovery_id():
    _container, info = compose_container()

    assert info["recovery_id"] == RECOVERY_ID


@pytest.mark.asyncio
class TestListQuarantine:
    async def test_empty_when_nothing_is_quarantined(self, wired_api):
        assert await list_quarantine(get_docker_client()) == []

    async def test_docker_is_not_queried_when_nothing_is_quarantined(self, wired_api):
        wired_api.list_containers_error = RuntimeError("must not be called")

        assert await list_quarantine(get_docker_client()) == []

    async def test_first_container_matching_a_key_names_it(self, wired_api):
        for name in ("first", "second"):
            container, info = compose_container(container_id=name * 32)
            info["name"] = name
            wired_api.add_container(container, info)
        config_manager.quarantine_container(RECOVERY_ID)

        assert await listing() == {RECOVERY_ID: "first"}

    async def test_orphaned_key_is_listed_without_a_container(self, wired_api):
        config_manager.quarantine_container(RECOVERY_ID)

        assert await listing() == {RECOVERY_ID: None}

    @pytest.mark.parametrize("form", ["recovery_id", "name", "full_id"])
    async def test_key_of_a_live_container_is_listed_with_its_name(self, wired_api, form):
        container, info = compose_container()
        wired_api.add_container(container, info)
        config_manager.quarantine_container(info[form])

        assert await listing() == {info[form]: "stack-web-2"}

    async def test_stopped_container_key_is_not_orphaned(self, wired_api):
        container, info = compose_container(status="exited", exit_code=1)
        wired_api.add_container(container, info)
        config_manager.quarantine_container(RECOVERY_ID)

        assert await listing() == {RECOVERY_ID: "stack-web-2"}

    async def test_unmatched_key_is_503_when_a_container_is_uninspectable(self, wired_api):
        container, _info = compose_container()
        wired_api.add_container(container, {})
        config_manager.quarantine_container(RECOVERY_ID)

        with pytest.raises(HTTPException) as exc_info:
            await list_quarantine(get_docker_client())

        assert exc_info.value.status_code == 503
        assert exc_info.value.detail == "A container could not be inspected; try again"
        assert config_manager.get_quarantined_containers() == {RECOVERY_ID}

    async def test_matched_keys_are_listed_despite_an_uninspectable_container(self, wired_api):
        unreadable, _info = make_container(name="unreadable", container_id="b" * 64)
        wired_api.add_container(unreadable, {})
        container, info = compose_container()
        wired_api.add_container(container, info)
        config_manager.quarantine_container(RECOVERY_ID)

        assert await listing() == {RECOVERY_ID: "stack-web-2"}

    async def test_container_without_a_name_is_shown_by_its_key(self, wired_api):
        container, info = compose_container()
        info["name"] = None
        wired_api.add_container(container, info)
        config_manager.quarantine_container(RECOVERY_ID)

        assert await listing() == {RECOVERY_ID: RECOVERY_ID}

    async def test_listing_lists_every_key_sorted_and_prunes_nothing(self, wired_api):
        container, info = compose_container()
        wired_api.add_container(container, info)
        for key in ["zz-gone", RECOVERY_ID, "aa-gone"]:
            config_manager.quarantine_container(key)

        entries = await list_quarantine(get_docker_client())

        assert entries == [
            {"key": "aa-gone", "container_name": None},
            {"key": RECOVERY_ID, "container_name": "stack-web-2"},
            {"key": "zz-gone", "container_name": None},
        ]
        assert config_manager.get_quarantined_containers() == {"aa-gone", RECOVERY_ID, "zz-gone"}

    async def test_failed_container_listing_is_an_error(self, wired_api):
        wired_api.list_containers_error = RuntimeError("docker down")
        config_manager.quarantine_container(RECOVERY_ID)

        with pytest.raises(RuntimeError, match="docker down"):
            await list_quarantine(get_docker_client())


@pytest.mark.asyncio
class TestReleaseQuarantineEntry:
    async def test_releases_an_orphaned_key_with_the_unquarantine_side_effects(
        self, wired_api, mock_notification_manager
    ):
        config_manager.quarantine_container(RECOVERY_ID)
        config_manager.quarantine_container("other")
        config_manager.record_restart(RECOVERY_ID)
        config_manager.record_restart("other")

        result = await release(RECOVERY_ID)

        assert result == {
            "status": "success",
            "message": f"Quarantine entry {RECOVERY_ID} released",
        }
        assert config_manager.get_quarantined_containers() == {"other"}
        assert config_manager.get_total_restart_count(RECOVERY_ID) == 0
        assert config_manager.get_total_restart_count("other") == 1
        events = config_manager.get_events()
        assert [
            (e.event_type, e.container_id, e.container_name, e.restart_count, e.status, e.message)
            for e in events
        ] == [
            (
                "unquarantine",
                RECOVERY_ID,
                RECOVERY_ID,
                0,
                "success",
                "Quarantine entry with no container released by user request",
            )
        ]
        mock_notification_manager.send_event_notification.assert_awaited_once_with(events[0])

    async def test_failed_history_save_still_records_the_event(
        self, wired_api, monkeypatch, caplog
    ):
        config_manager.quarantine_container("gone\nforged")
        monkeypatch.setattr(
            config_manager,
            "clear_restart_history",
            lambda _key: (_ for _ in ()).throw(PersistenceError("disk full")),
        )

        await release("gone\nforged")

        assert config_manager.get_quarantined_containers() == set()
        assert [e.event_type for e in config_manager.get_events()] == ["unquarantine"]
        assert "Could not save restart history clear for container gone\\nforged" in caplog.text
        assert "gone\nforged" not in caplog.text

    async def test_failed_event_save_still_completes_the_release(
        self, wired_api, mock_notification_manager, monkeypatch, caplog
    ):
        config_manager.quarantine_container("gone\nforged")
        monkeypatch.setattr(
            config_manager,
            "_save_events",
            lambda: (_ for _ in ()).throw(PersistenceError("disk full")),
        )

        result = await release("gone\nforged")

        assert result["status"] == "success"
        assert config_manager.get_quarantined_containers() == set()
        events = config_manager.get_events()
        assert [e.event_type for e in events] == ["unquarantine"]
        mock_notification_manager.send_event_notification.assert_awaited_once_with(events[0])
        assert "Could not save release event for container gone\\nforged" in caplog.text
        assert "gone\nforged" not in caplog.text

    async def test_unknown_key_is_404(self, wired_api):
        config_manager.quarantine_container("other")

        with pytest.raises(HTTPException) as exc_info:
            await release(RECOVERY_ID)

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Quarantine entry not found"
        assert config_manager.get_quarantined_containers() == {"other"}
        assert config_manager.get_events() == []

    async def test_key_released_while_inspecting_is_404(self, wired_api, monkeypatch):
        config_manager.quarantine_container(RECOVERY_ID)

        def list_and_release(*_args, **_kwargs):
            config_manager.unquarantine_container(RECOVERY_ID)
            return []

        monkeypatch.setattr(wired_api, "list_containers", list_and_release)

        with pytest.raises(HTTPException) as exc_info:
            await release(RECOVERY_ID)

        assert exc_info.value.status_code == 404
        assert config_manager.get_events() == []

    @pytest.mark.parametrize("form", ["recovery_id", "name", "full_id"])
    @pytest.mark.parametrize("status", ["running", "exited"])
    async def test_key_a_container_matches_is_409_and_kept(
        self, wired_api, mock_notification_manager, form, status
    ):
        container, info = compose_container(status=status)
        wired_api.add_container(container, info)
        config_manager.quarantine_container(info[form])
        config_manager.record_restart(RECOVERY_ID)

        with pytest.raises(HTTPException) as exc_info:
            await release(info[form])

        assert exc_info.value.status_code == 409
        assert "/api/containers/stack-web-2/unquarantine" in exc_info.value.detail
        assert config_manager.get_quarantined_containers() == {info[form]}
        assert config_manager.get_total_restart_count(RECOVERY_ID) == 1
        assert config_manager.get_events() == []
        mock_notification_manager.send_event_notification.assert_not_awaited()

    async def test_uninspectable_container_releases_nothing(self, wired_api):
        container, _info = compose_container()
        wired_api.add_container(container, {})
        config_manager.quarantine_container(RECOVERY_ID)

        with pytest.raises(HTTPException) as exc_info:
            await release(RECOVERY_ID)

        assert exc_info.value.status_code == 503
        assert config_manager.get_quarantined_containers() == {RECOVERY_ID}
        assert config_manager.get_events() == []

    async def test_failed_container_listing_releases_nothing(self, wired_api):
        wired_api.list_containers_error = RuntimeError("docker down")
        config_manager.quarantine_container(RECOVERY_ID)

        with pytest.raises(RuntimeError, match="docker down"):
            await release(RECOVERY_ID)

        assert config_manager.get_quarantined_containers() == {RECOVERY_ID}


@pytest.mark.asyncio
class TestRecreation:
    async def test_recreated_container_keeps_its_quarantine_until_stable(self, wired_api, engine):
        config_manager.quarantine_container(RECOVERY_ID)
        assert await listing() == {RECOVERY_ID: None}

        # Recreated with the same identity, under a new Docker ID
        container, info = compose_container(container_id="e" * 64)
        wired_api.add_container(container, info)

        assert await listing() == {RECOVERY_ID: "stack-web-2"}
        with pytest.raises(HTTPException) as exc_info:
            await release(RECOVERY_ID)
        assert exc_info.value.status_code == 409
        assert [c.quarantined for c in await list_containers(get_docker_client())] == [True]

        await until_stable(engine._check_single_container, container)

        assert config_manager.get_quarantined_containers() == set()
        assert [e.event_type for e in config_manager.get_events()] == ["auto_unquarantine"]

    async def test_container_recreated_after_its_entry_is_released_is_not_quarantined(
        self, wired_api, engine
    ):
        config_manager.quarantine_container(RECOVERY_ID)
        await release(RECOVERY_ID)

        container, info = compose_container(container_id="e" * 64, status="exited", exit_code=1)
        wired_api.add_container(container, info)

        assert [c.quarantined for c in await list_containers(get_docker_client(), True)] == [False]
        await after_backoff(engine, engine._check_single_container, container)
        assert wired_api.restart_calls == ["stack-web-2"]


@pytest.mark.asyncio
class TestThroughTheAsgiApp:
    """The routes are registered, and a key with ``#`` and ``:`` survives the JSON body."""

    async def test_list_and_release(self, wired_api, monkeypatch):
        monkeypatch.setattr(
            "app.api.state.notification_manager.send_event_notification", AsyncMock()
        )
        config_manager.quarantine_container(RECOVERY_ID)

        status, body, _ = await _request("GET", "/api/quarantine")
        assert status == 200
        assert json.loads(body) == [{"key": RECOVERY_ID, "container_name": None}]

        status, body, _ = await _request(
            "POST",
            "/api/quarantine/release",
            {"Content-Type": "application/json"},
            body=json.dumps({"key": RECOVERY_ID}).encode(),
        )
        assert status == 200, body
        assert config_manager.get_quarantined_containers() == set()
