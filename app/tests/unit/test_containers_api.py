"""
Unit tests for the container management endpoints in
``app/api/routes/containers.py``.

Endpoint functions are called directly (matching ``test_events_api.py``)
rather than through an HTTP client: none of them depend on FastAPI's request
parsing in a way that would be missed by calling the coroutine directly, and
this avoids adding a test-only HTTP client dependency the repository does not
already have. ``config_manager`` is isolated per test (see ``conftest.py``),
and the fake Docker client/monitoring engine mean no real Docker daemon is
ever touched.
"""

import logging
import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.errors import get_docker_client
from app.api.models import ContainerSelectionRequest
from app.api.routes.containers import (
    _stable_id_from_info,
    get_container_details,
    list_containers,
    restart_container_manual,
    unquarantine_container,
    update_container_selection,
)
from app.config.config_manager import (
    AutoHealEvent,
    HealthCheckConfig,
    UptimeKumaMapping,
    config_manager,
)
from app.tests.unit.conftest import make_container


@pytest.fixture
def wired_api(monkeypatch, docker_client, engine):
    """Point the API module's shared state at the fake Docker client/engine."""
    monkeypatch.setattr("app.api.state.docker_client", docker_client)
    monkeypatch.setattr("app.api.state.monitoring_engine", engine)
    return docker_client, engine


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (None, None),
        ({}, None),
        ({"name": "web"}, "web"),
        ({"name": "web", "labels": {"monitoring.id": "custom"}}, "custom"),
        (
            {
                "name": "web",
                "labels": {
                    "monitoring.id": "",
                    "com.docker.compose.project": "p",
                    "com.docker.compose.service": "s",
                },
            },
            "p_s",
        ),
        # Both Compose labels are required; one alone falls back to the name
        ({"name": "web", "labels": {"com.docker.compose.project": "p"}}, "web"),
        ({"name": "web", "labels": {"com.docker.compose.service": "s"}}, "web"),
        ({"labels": {"com.docker.compose.project": "p"}}, None),
    ],
)
def test_stable_id_from_info(info, expected):
    assert _stable_id_from_info(info) == expected


@pytest.mark.asyncio
class TestListContainers:
    async def test_returns_a_full_row_for_each_inspectable_container(self, wired_api, monkeypatch):
        docker_client, engine = wired_api
        web = make_container(
            name="web", container_id="a" * 64, stable_id="web-id", health={"status": "unhealthy"}
        )
        vanished, _ = make_container(name="vanished", container_id="b" * 64)
        other = make_container(name="other", container_id="c" * 64, labels={"tier": "db"})
        job = make_container(
            name="job", container_id="d" * 64, status="exited", stable_id="job-id", exit_code=1
        )
        docker_client.add_container(*web)
        # Listed but no longer inspectable, ahead of rows that must still be returned
        docker_client._containers.append(vanished)
        docker_client.add_container(*other)
        docker_client.add_container(*job)
        inspect = MagicMock(wraps=docker_client.get_container_info)
        monkeypatch.setattr(docker_client, "get_container_info", inspect)

        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config.uptime_kuma_mappings = [
            UptimeKumaMapping(container_id="web-id", monitor_friendly_name="Web Monitor"),
            UptimeKumaMapping(container_id="job-id", monitor_friendly_name="Job Monitor"),
        ]
        config_manager.update_config(config)
        statuses = {"web-id": 1, "job-id": 0}
        engine.uptime_kuma_monitor = MagicMock()
        engine.uptime_kuma_monitor.is_container_mapped.side_effect = statuses.__contains__
        engine.uptime_kuma_monitor.get_container_status.side_effect = statuses.get

        def row(info, **expected):
            copied = ("name", "image", "status", "state", "labels", "health")
            return {
                **{key: info[key] for key in copied},
                "restart_count": 0,
                "quarantined": False,
                **expected,
            }

        rows = [
            row(
                web[1],
                id="a" * 12,
                stable_id="web-id",
                monitored=True,
                uptime_kuma_status=1,
                uptime_kuma_monitor_name="Web Monitor",
            ),
            row(
                other[1],
                id="c" * 12,
                stable_id="other",
                monitored=False,
                uptime_kuma_status=None,
                uptime_kuma_monitor_name=None,
            ),
            row(
                job[1],
                id="d" * 12,
                stable_id="job-id",
                monitored=True,
                uptime_kuma_status=0,
                uptime_kuma_monitor_name="Job Monitor",
            ),
        ]

        everything = await list_containers(get_docker_client(), include_stopped=True)
        running = await list_containers(get_docker_client())

        assert [r.model_dump() for r in everything] == rows
        # Stopped containers are left out unless asked for
        assert [r.model_dump() for r in running] == rows[:2]
        # The listing has only just inspected each container
        assert all(c.kwargs == {"refresh": False} for c in inspect.call_args_list)

    async def test_reports_disabled_status_when_uptime_kuma_is_off(self, wired_api):
        docker_client, _engine = wired_api
        docker_client.add_container(*make_container(name="web"))

        result = await list_containers(get_docker_client())

        assert result[0].uptime_kuma_status == 5

    async def test_reports_unknown_status_when_uptime_kuma_monitor_not_initialized(self, wired_api):
        docker_client, engine = wired_api
        container, info = make_container(name="web")
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)
        # engine's `uptime_kuma_monitor` is still None, mirroring a service
        # that hasn't finished initializing the integration yet.
        assert engine.uptime_kuma_monitor is None

        result = await list_containers(get_docker_client())

        assert result[0].uptime_kuma_status == 4
        assert result[0].uptime_kuma_monitor_name is None

    async def test_reports_unmapped_status_when_uptime_kuma_monitor_has_no_mapping(self, wired_api):
        docker_client, engine = wired_api
        container, info = make_container(name="web")
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)
        engine.uptime_kuma_monitor = MagicMock()
        engine.uptime_kuma_monitor.is_container_mapped.return_value = False

        result = await list_containers(get_docker_client())

        assert result[0].uptime_kuma_status is None
        assert result[0].uptime_kuma_monitor_name is None

    async def test_reports_unmonitored_when_monitoring_engine_is_missing(
        self, wired_api, monkeypatch
    ):
        docker_client, _engine = wired_api
        container, info = make_container(name="web")
        docker_client.add_container(container, info)
        monkeypatch.setattr("app.api.state.monitoring_engine", None)

        result = await list_containers(get_docker_client())

        assert result[0].monitored is False

    async def test_leaves_monitor_name_empty_when_mappings_are_for_other_containers(
        self, wired_api
    ):
        docker_client, engine = wired_api
        container, info = make_container(name="web")
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config.uptime_kuma_mappings = [
            UptimeKumaMapping(container_id="other", monitor_friendly_name="Other Monitor")
        ]
        config_manager.update_config(config)
        engine.uptime_kuma_monitor = MagicMock()
        engine.uptime_kuma_monitor.is_container_mapped.return_value = True
        engine.uptime_kuma_monitor.get_container_status.return_value = 1

        result = await list_containers(get_docker_client())

        assert result[0].uptime_kuma_status == 1
        assert result[0].uptime_kuma_monitor_name is None

    @pytest.mark.parametrize("include_stopped", [True, False])
    async def test_listing_asks_docker_to_raise_instead_of_returning_an_empty_list(
        self, wired_api, monkeypatch, include_stopped
    ):
        docker_client, _engine = wired_api
        listing = MagicMock(return_value=[])
        monkeypatch.setattr(docker_client, "list_containers", listing)

        await list_containers(get_docker_client(), include_stopped=include_stopped)

        listing.assert_called_once_with(all_containers=include_stopped, raise_errors=True)

    async def test_docker_listing_error_propagates(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        monkeypatch.setattr(
            docker_client,
            "list_containers",
            MagicMock(side_effect=RuntimeError("daemon unavailable")),
        )

        with pytest.raises(RuntimeError, match="daemon unavailable"):
            await list_containers(get_docker_client())


@pytest.mark.asyncio
class TestGetContainerDetails:
    async def test_returns_details_for_known_container(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)

        details = await get_container_details(get_docker_client(), "a" * 64)

        assert details["name"] == "web"
        assert details["monitored"] is True
        assert details["quarantined"] is False
        assert details["total_restart_count"] == 0

    async def test_reports_unmonitored_when_monitoring_engine_is_missing(
        self, wired_api, monkeypatch
    ):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        monkeypatch.setattr("app.api.state.monitoring_engine", None)

        details = await get_container_details(get_docker_client(), "a" * 64)

        assert details["monitored"] is False

    async def test_reports_unmonitored_container_and_locally_tracked_restart_counts(
        self, wired_api, monkeypatch
    ):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64, labels={})
        info["restart_count"] = 7  # Docker's own count, which the details replace
        docker_client.add_container(container, info)
        window = config_manager.get_config().restart.max_restarts_window_seconds
        with monkeypatch.context() as past:
            an_old_time = time.time() - window - 1
            past.setattr("app.config.config_manager.time.time", lambda: an_old_time)
            config_manager.record_restart("web")
        config_manager.record_restart("web")
        config_manager.record_restart("web")

        details = await get_container_details(get_docker_client(), "a" * 64)

        assert details["monitored"] is False
        assert details["recent_restart_count"] == 2
        assert details["total_restart_count"] == 3
        assert details["restart_count"] == 3

    @pytest.mark.parametrize("key", ["web", "a" * 64])
    async def test_custom_health_check_is_found_by_name_or_full_id(self, wired_api, key):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        config_manager.add_custom_health_check(
            HealthCheckConfig(container_id=key, check_type="tcp", tcp_port=80)
        )

        details = await get_container_details(get_docker_client(), "a" * 64)

        assert details["custom_health_check"].container_id == key

    async def test_custom_health_check_is_found_by_stable_id(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(
            name="web", container_id="a" * 64, labels={"monitoring.id": "stable"}
        )
        docker_client.add_container(container, info)
        config_manager.add_custom_health_check(
            HealthCheckConfig(container_id="stable", check_type="tcp", tcp_port=80)
        )

        details = await get_container_details(get_docker_client(), "a" * 64)

        assert details["custom_health_check"].container_id == "stable"

    async def test_custom_health_check_lookup_prefers_stable_id_then_name_then_full_id(
        self, wired_api
    ):
        docker_client, _engine = wired_api
        container, info = make_container(
            name="web", container_id="a" * 64, labels={"monitoring.id": "stable"}
        )
        docker_client.add_container(container, info)
        for key in ("a" * 64, "web", "stable"):
            config_manager.add_custom_health_check(
                HealthCheckConfig(container_id=key, check_type="tcp", tcp_port=80)
            )

        for expected in ("stable", "web", "a" * 64):
            details = await get_container_details(get_docker_client(), "a" * 64)
            assert details["custom_health_check"].container_id == expected
            config_manager.remove_custom_health_check(expected)

    async def test_uninspectable_container_returns_500(self, wired_api):
        docker_client, _engine = wired_api
        container, _info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, {})

        with pytest.raises(HTTPException) as exc_info:
            await get_container_details(get_docker_client(), "a" * 64)

        assert exc_info.value.status_code == 500

    @pytest.mark.parametrize("key", ["full_id", "name", "stable_id", "recovery_id"])
    async def test_container_info_missing_identifier_returns_500(self, wired_api, key):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        del info[key]
        docker_client.add_container(container, info)

        with pytest.raises(HTTPException) as exc_info:
            await get_container_details(get_docker_client(), "a" * 64)

        assert exc_info.value.status_code == 500

    async def test_unknown_container_returns_404(self, wired_api):
        with pytest.raises(HTTPException) as exc_info:
            await get_container_details(get_docker_client(), "does-not-exist")

        assert exc_info.value.status_code == 404

    async def test_docker_inspection_error_propagates(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        monkeypatch.setattr(
            docker_client,
            "get_container_info",
            MagicMock(side_effect=RuntimeError("inspection failed")),
        )

        with pytest.raises(RuntimeError, match="inspection failed"):
            await get_container_details(get_docker_client(), "a" * 64)


@pytest.mark.asyncio
class TestUpdateContainerSelection:
    async def test_enabling_adds_stable_id_and_clears_exclusion(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.containers.excluded = ["web"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["a" * 64], enabled=True)
        )

        updated = config_manager.get_config()
        assert "web" in updated.containers.selected
        assert "web" not in updated.containers.excluded

    async def test_enabling_an_already_selected_container_is_idempotent(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.containers.selected = ["web"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["a" * 64], enabled=True)
        )

        assert config_manager.get_config().containers.selected == ["web"]

    async def test_disabling_an_already_excluded_container_is_idempotent(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.containers.excluded = ["web"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["a" * 64], enabled=False)
        )

        assert config_manager.get_config().containers.excluded == ["web"]

    async def test_selecting_an_unresolved_container_twice_keeps_one_entry(self, wired_api):
        config = config_manager.get_config()
        config.containers.selected = ["ghost"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["ghost"], enabled=True)
        )

        assert config_manager.get_config().containers.selected == ["ghost"]

    async def test_excluding_an_unresolved_container_twice_keeps_one_entry(self, wired_api):
        config = config_manager.get_config()
        config.containers.excluded = ["ghost"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["ghost"], enabled=False)
        )

        assert config_manager.get_config().containers.excluded == ["ghost"]

    async def test_disabling_adds_to_excluded_and_clears_selection(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.containers.selected = ["web"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["a" * 64], enabled=False)
        )

        updated = config_manager.get_config()
        assert "web" in updated.containers.excluded
        assert "web" not in updated.containers.selected

    async def test_unresolvable_container_falls_back_to_raw_identifier(self, wired_api):
        # No container registered with this id, so docker_client.get_container()
        # returns None and the endpoint must fall back to storing the raw id.
        config = config_manager.get_config()
        config.containers.excluded = ["ghost-container"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(),
            ContainerSelectionRequest(container_ids=["ghost-container"], enabled=True),
        )

        updated = config_manager.get_config()
        assert "ghost-container" in updated.containers.selected
        assert "ghost-container" not in updated.containers.excluded

    @pytest.mark.parametrize(
        ("enabled", "added_to", "removed_from"),
        [(True, "selected", "excluded"), (False, "excluded", "selected")],
    )
    async def test_resolved_container_logs_which_list_it_moved_between(
        self, wired_api, caplog, enabled, added_to, removed_from
    ):
        docker_client, _engine = wired_api
        cid = "a" * 64
        container, info = make_container(name="web", container_id=cid)
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        setattr(config.containers, removed_from, ["web", cid])
        config_manager.update_config(config)

        with caplog.at_level(logging.DEBUG, logger="app.api.routes.containers"):
            await update_container_selection(
                get_docker_client(), ContainerSelectionRequest(container_ids=[cid], enabled=enabled)
            )

        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert f"Added container 'web' with stable_id 'web' to {added_to} list (ID: {cid})" in (
            messages
        )
        assert f"Removed 'web' from {removed_from} list" in messages
        assert f"Removed '{cid}' from {removed_from} list" in messages

    @pytest.mark.parametrize(("enabled", "added_to"), [(True, "selected"), (False, "excluded")])
    async def test_unresolved_container_logs_which_list_it_was_added_to(
        self, wired_api, caplog, enabled, added_to
    ):
        with caplog.at_level(logging.DEBUG, logger="app.api.routes.containers"):
            await update_container_selection(
                get_docker_client(),
                ContainerSelectionRequest(container_ids=["ghost"], enabled=enabled),
            )

        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert f"Added container ghost to {added_to} list (container not resolved)" in messages

    @pytest.mark.parametrize("enabled", [True, False])
    @pytest.mark.parametrize(
        ("labels", "expected_id"),
        [
            ({"monitoring.id": "custom-id"}, "custom-id"),
            (
                {
                    "com.docker.compose.project": "project",
                    "com.docker.compose.service": "api",
                },
                "project_api",
            ),
        ],
    )
    async def test_nameless_labelled_container_uses_label_stable_id(
        self, wired_api, labels, expected_id, enabled
    ):
        docker_client, _engine = wired_api
        container, info = make_container(name="api-1", container_id="a" * 64, labels=labels)
        del info["name"]
        docker_client.add_container(container, info)

        await update_container_selection(
            get_docker_client(),
            ContainerSelectionRequest(container_ids=["a" * 64], enabled=enabled),
        )

        containers = config_manager.get_config().containers
        stored, other = (
            (containers.selected, containers.excluded)
            if enabled
            else (containers.excluded, containers.selected)
        )
        assert stored == [expected_id]
        assert other == []

    async def test_uninspectable_container_falls_back_to_raw_identifier(self, wired_api):
        docker_client, _engine = wired_api
        container, _info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, {})

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["a" * 64], enabled=True)
        )

        assert config_manager.get_config().containers.selected == ["a" * 64]

    @pytest.mark.parametrize(
        ("labels", "expected_id"),
        [
            ({"monitoring.id": "custom-id"}, "custom-id"),
            (
                {
                    "com.docker.compose.project": "project",
                    "com.docker.compose.service": "api",
                },
                "project_api",
            ),
        ],
    )
    async def test_enabling_uses_label_based_stable_id(self, wired_api, labels, expected_id):
        docker_client, _engine = wired_api
        container, info = make_container(name="api-1", container_id="a" * 64, labels=labels)
        docker_client.add_container(container, info)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["a" * 64], enabled=True)
        )

        assert expected_id in config_manager.get_config().containers.selected

    async def test_disabling_unresolved_container_falls_back_to_identifier(self, wired_api):
        config = config_manager.get_config()
        config.containers.selected = ["ghost-container"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(),
            ContainerSelectionRequest(container_ids=["ghost-container"], enabled=False),
        )

        updated = config_manager.get_config()
        assert "ghost-container" in updated.containers.excluded
        assert "ghost-container" not in updated.containers.selected

    @pytest.mark.parametrize(
        ("labels", "stable_id"),
        [
            (
                {
                    "com.docker.compose.project": "project",
                    "com.docker.compose.service": "api",
                },
                "project_api",
            ),
            ({"monitoring.id": "custom-id"}, "custom-id"),
        ],
    )
    async def test_disabling_labeled_container_clears_selected_stable_id_and_aliases(
        self, wired_api, labels, stable_id
    ):
        docker_client, _engine = wired_api
        container, info = make_container(
            name="api-1",
            container_id="a" * 64,
            labels=labels,
        )
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.containers.selected = [stable_id, "api-1", "a" * 64]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["a" * 64], enabled=False)
        )

        updated = config_manager.get_config()
        assert updated.containers.excluded == [stable_id]
        assert updated.containers.selected == []

    async def test_selection_persistence_error_propagates(self, wired_api, monkeypatch):
        monkeypatch.setattr(
            config_manager,
            "update_config",
            MagicMock(side_effect=RuntimeError("disk error")),
        )

        with pytest.raises(RuntimeError, match="disk error"):
            await update_container_selection(
                get_docker_client(), ContainerSelectionRequest(container_ids=[], enabled=True)
            )


@pytest.mark.asyncio
class TestRestartContainerManual:
    async def test_successful_restart(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)

        result = await restart_container_manual(get_docker_client(), "a" * 64)

        assert result["status"] == "success"
        assert docker_client.restart_calls == ["web"]

    async def test_unknown_container_returns_404(self, wired_api):
        with pytest.raises(HTTPException) as exc_info:
            await restart_container_manual(get_docker_client(), "does-not-exist")

        assert exc_info.value.status_code == 404

    async def test_docker_restart_failure_returns_500(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        docker_client.restart_results["web"] = False

        with pytest.raises(HTTPException) as exc_info:
            await restart_container_manual(get_docker_client(), "a" * 64)

        assert exc_info.value.status_code == 500

    async def test_docker_restart_exception_propagates(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        monkeypatch.setattr(
            docker_client,
            "restart_container",
            MagicMock(side_effect=RuntimeError("restart failed")),
        )

        with pytest.raises(RuntimeError, match="restart failed"):
            await restart_container_manual(get_docker_client(), "a" * 64)


@pytest.mark.asyncio
class TestUnquarantineContainer:
    async def test_clears_quarantine_and_restart_history(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        config_manager.quarantine_container("web")
        config_manager.record_restart("web")

        result = await unquarantine_container(get_docker_client(), "a" * 64)

        assert result["status"] == "success"
        assert config_manager.is_quarantined("web") is False
        assert config_manager.get_total_restart_count("web") == 0
        events = config_manager.get_events()
        event = events[-1]
        assert (
            event.event_type,
            event.container_id,
            event.container_name,
            event.restart_count,
            event.status,
            event.message,
        ) == (
            "unquarantine",
            "a" * 64,
            "web (web)",
            0,
            "success",
            "Container un-quarantined by user request",
        )
        # Current events carry a UTC-aware datetime; LegacyAutoHealEvent keeps str.
        assert isinstance(event, AutoHealEvent)
        assert event.timestamp.tzinfo is not None
        assert event.timestamp.utcoffset() == timedelta(0)

    async def test_uninspectable_container_returns_500(self, wired_api):
        docker_client, _engine = wired_api
        container, _info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, {})

        with pytest.raises(HTTPException) as exc_info:
            await unquarantine_container(get_docker_client(), "a" * 64)

        assert exc_info.value.status_code == 500

    @pytest.mark.parametrize("key", ["full_id", "name", "recovery_id"])
    async def test_container_info_missing_identifier_returns_500_and_keeps_quarantine(
        self, wired_api, key
    ):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        del info[key]
        docker_client.add_container(container, info)
        config_manager.quarantine_container("web")

        with pytest.raises(HTTPException) as exc_info:
            await unquarantine_container(get_docker_client(), "a" * 64)

        assert exc_info.value.status_code == 500
        assert config_manager.is_quarantined("web") is True

    async def test_unknown_container_returns_404(self, wired_api):
        with pytest.raises(HTTPException) as exc_info:
            await unquarantine_container(get_docker_client(), "does-not-exist")

        assert exc_info.value.status_code == 404

    async def test_notification_error_propagates(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        monkeypatch.setattr(
            "app.api.state.notification_manager.send_event_notification",
            AsyncMock(side_effect=RuntimeError("notification failed")),
        )

        with pytest.raises(RuntimeError, match="notification failed"):
            await unquarantine_container(get_docker_client(), "a" * 64)


_COMPOSE_WEB = {
    "autoheal": "true",
    "com.docker.compose.project": "stack",
    "com.docker.compose.service": "web",
}
_FULL_ID = "c" * 64
_SHORT_ID = _FULL_ID[:12]


def _compose_web(name: str = "stack-web-1", container_id: str = _FULL_ID, project="stack"):
    """A Compose container whose stable ID, name and Docker IDs all differ."""
    return make_container(
        name=name,
        container_id=container_id,
        labels={**_COMPOSE_WEB, "com.docker.compose.project": project},
    )


@pytest.mark.asyncio
class TestDetailsHideAnUncertainNameKeyedCheck:
    async def test_ambiguous_name_keyed_check_is_not_shown(self, wired_api):
        docker_client, _engine = wired_api
        container, info = _compose_web()
        owner, owner_info = make_container(
            name="other", container_id="d" * 64, stable_id="stack-web-1"
        )
        docker_client.add_container(container, info)
        docker_client.add_container(owner, owner_info)
        config_manager.add_custom_health_check(
            HealthCheckConfig(container_id="stack-web-1", check_type="tcp", tcp_port=80)
        )

        details = await get_container_details(get_docker_client(), _FULL_ID)

        assert details["custom_health_check"] is None

    async def test_name_keyed_check_is_not_shown_when_docker_cannot_be_listed(self, wired_api):
        docker_client, _engine = wired_api
        container, info = _compose_web()
        docker_client.add_container(container, info)
        docker_client.list_containers_error = RuntimeError("daemon unreachable")
        config_manager.add_custom_health_check(
            HealthCheckConfig(container_id="stack-web-1", check_type="tcp", tcp_port=80)
        )

        details = await get_container_details(get_docker_client(), _FULL_ID)

        assert details["custom_health_check"] is None


@pytest.mark.asyncio
class TestSelectionLegacyEntries:
    """Enabling clears every entry naming only this container, or rejects the whole batch."""

    @staticmethod
    def _exclude(*entries):
        config = config_manager.get_config()
        config.containers.excluded = list(entries)
        config_manager.update_config(config)

    @pytest.mark.parametrize(
        ("stored", "requested"), [(_FULL_ID, _SHORT_ID), (_SHORT_ID, _FULL_ID)]
    )
    async def test_enabling_clears_an_exclusion_under_the_other_docker_id(
        self, wired_api, monkeypatch, stored, requested
    ):
        docker_client, engine = wired_api
        container, info = _compose_web()
        docker_client.add_container(container, info)
        # The fake resolves only exact IDs and names; Docker also resolves a short ID
        real_get = docker_client.get_container
        monkeypatch.setattr(
            docker_client,
            "get_container",
            lambda cid: container if cid == _SHORT_ID else real_get(cid),
        )
        self._exclude(stored)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=[requested], enabled=True)
        )

        config = config_manager.get_config()
        assert config.containers.excluded == []
        assert config.containers.selected == ["stack_web"]
        assert engine.should_monitor_container(container, info) is True

    async def test_enabling_clears_every_copy_of_a_duplicated_exclusion(self, wired_api):
        docker_client, engine = wired_api
        container, info = _compose_web()
        docker_client.add_container(container, info)
        self._exclude(_FULL_ID, "other", _FULL_ID)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=[_FULL_ID], enabled=True)
        )

        assert config_manager.get_config().containers.excluded == ["other"]
        assert engine.should_monitor_container(container, info) is True

    async def test_unresolved_container_clears_every_copy_of_its_exclusion(self, wired_api):
        """A container Docker cannot resolve is stored as requested, with no copy left behind."""
        self._exclude("ghost", "other", "ghost")

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=["ghost"], enabled=True)
        )

        config = config_manager.get_config()
        assert config.containers.excluded == ["other"]
        assert config.containers.selected == ["ghost"]

    async def test_bare_service_exclusion_rejects_the_whole_batch(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        blocked, blocked_info = _compose_web()
        free, free_info = make_container(name="free", container_id="e" * 64)
        docker_client.add_container(blocked, blocked_info)
        docker_client.add_container(free, free_info)
        self._exclude("free", "web")
        before = config_manager.get_config().model_dump()
        save = MagicMock(wraps=config_manager.update_config)
        monkeypatch.setitem(vars(config_manager), "update_config", save)

        with pytest.raises(HTTPException) as exc_info:
            await update_container_selection(
                get_docker_client(),
                ContainerSelectionRequest(container_ids=["e" * 64, _FULL_ID], enabled=True),
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.detail.startswith(
            "Nothing was changed: 'stack-web-1' would stay excluded by 'web' in "
            "containers.excluded."
        )
        assert "remove it from containers.excluded" in exc_info.value.detail
        save.assert_not_called()
        assert config_manager.get_config().model_dump() == before

    async def test_bare_service_exclusion_is_not_removed_for_other_projects(self, wired_api):
        """'web' also excludes another project's web service, so it is kept."""
        docker_client, engine = wired_api
        container, info = _compose_web()
        other, other_info = _compose_web("other-web-1", "f" * 64, project="other")
        docker_client.add_container(container, info)
        docker_client.add_container(other, other_info)
        self._exclude("web")

        with pytest.raises(HTTPException):
            await update_container_selection(
                get_docker_client(),
                ContainerSelectionRequest(container_ids=[_FULL_ID], enabled=True),
            )

        assert config_manager.get_config().containers.excluded == ["web"]
        assert engine.should_monitor_container(other, other_info) is False

    @staticmethod
    def _named_like_its_service(docker_client):
        """A Compose container with ``container_name: web`` on service ``web``, plus another
        project's ``web`` service that a bare ``web`` entry also matches."""
        mine, mine_info = make_container(
            name="web",
            container_id=_FULL_ID,
            labels={"com.docker.compose.project": "project", "com.docker.compose.service": "web"},
        )
        other, other_info = _compose_web("other-web-1", "f" * 64, project="other")
        docker_client.add_container(mine, mine_info)
        docker_client.add_container(other, other_info)
        return (mine, mine_info), (other, other_info)

    async def test_name_equal_to_the_service_does_not_clear_a_shared_exclusion(self, wired_api):
        docker_client, engine = wired_api
        (_mine, _), (other, other_info) = self._named_like_its_service(docker_client)
        self._exclude("web")

        with pytest.raises(HTTPException) as exc_info:
            await update_container_selection(
                get_docker_client(),
                ContainerSelectionRequest(container_ids=[_FULL_ID], enabled=True),
            )

        assert exc_info.value.status_code == 409
        assert "'web' would stay excluded by 'web'" in exc_info.value.detail
        assert config_manager.get_config().containers.excluded == ["web"]
        assert engine.should_monitor_container(other, other_info) is False

    async def test_name_equal_to_the_service_does_not_clear_a_shared_selection(self, wired_api):
        docker_client, engine = wired_api
        (mine, mine_info), (other, other_info) = self._named_like_its_service(docker_client)
        config = config_manager.get_config()
        config.containers.selected = ["web"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=[_FULL_ID], enabled=False)
        )

        config = config_manager.get_config()
        assert config.containers.selected == ["web"]
        assert config.containers.excluded == ["project_web"]
        assert engine.should_monitor_container(mine, mine_info) is False
        assert engine.should_monitor_container(other, other_info) is True

    async def test_stable_id_equal_to_the_service_is_still_cleared(self, wired_api):
        """The stable_id is the application's own key, so it is removed even when a
        monitoring.id equals the service name."""
        docker_client, engine = wired_api
        container, info = make_container(
            name="project-web-1",
            container_id=_FULL_ID,
            labels={**_COMPOSE_WEB, "com.docker.compose.project": "project"},
            stable_id="web",
        )
        docker_client.add_container(container, info)
        self._exclude("web")

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=[_FULL_ID], enabled=True)
        )

        assert config_manager.get_config().containers.excluded == []
        assert engine.should_monitor_container(container, info) is True

    @pytest.mark.parametrize("order", ["compose-first", "plain-first"])
    async def test_conflicts_are_checked_against_the_final_batch(self, wired_api, order):
        """A later container in the batch that clears the shared entry (its own stable ID)
        resolves an earlier container's conflict, whatever the request order."""
        docker_client, engine = wired_api
        compose, compose_info = _compose_web()
        plain, plain_info = make_container(name="web", container_id="e" * 64)
        docker_client.add_container(compose, compose_info)
        docker_client.add_container(plain, plain_info)
        self._exclude("web")
        ids = [_FULL_ID, "e" * 64] if order == "compose-first" else ["e" * 64, _FULL_ID]

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=ids, enabled=True)
        )

        assert config_manager.get_config().containers.excluded == []
        assert engine.should_monitor_container(compose, compose_info) is True
        assert engine.should_monitor_container(plain, plain_info) is True

    async def test_disabling_is_not_blocked_by_a_bare_service_selection(self, wired_api):
        """Exclusion wins over selection, so disabling always reaches its state."""
        docker_client, engine = wired_api
        container, info = _compose_web()
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.containers.selected = ["web"]
        config_manager.update_config(config)

        await update_container_selection(
            get_docker_client(), ContainerSelectionRequest(container_ids=[_FULL_ID], enabled=False)
        )

        config = config_manager.get_config()
        assert config.containers.excluded == ["stack_web"]
        assert engine.should_monitor_container(container, info) is False
