"""
Pydantic request/response models shared across the API routers.

Split out of ``app/api/api.py`` (issue #321) so route modules can depend on
these without importing the whole API module.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict

from app.config.config_manager import (
    AutoHealConfig,  # noqa: TC001 (Pydantic needs this at runtime to build the model schema)
    HealthCheckConfig,  # noqa: TC001 (Pydantic needs this at runtime to build the model schema)
    NotificationService,  # noqa: TC001 (Pydantic needs this at runtime to build the model schema)
    UptimeKumaMapping,  # noqa: TC001 (Pydantic needs this at runtime to build the model schema)
)


class ContainerSelectionRequest(BaseModel):
    """The containers to enable or disable auto-heal for, as ``POST /api/containers/select`` takes them."""

    container_ids: list[str]
    enabled: bool


class ContainerInfo(BaseModel):
    """One container in the ``GET /api/containers`` list."""

    id: str
    stable_id: str | None = None  # Identifier Uptime Kuma mappings are stored under
    name: str
    image: str
    status: str
    state: dict[str, Any]
    labels: dict[str, str]
    health: dict[str, Any] | None
    restart_count: int
    monitored: bool
    quarantined: bool
    uptime_kuma_status: int | None = (
        None  # 0=down, 1=up, 2=pending, 3=maintenance, None=not mapped/disabled
    )
    uptime_kuma_monitor_name: str | None = None


class QuarantineEntry(BaseModel):
    """One stored quarantine key and the container it matches, if any."""

    key: str
    container_name: str | None  # None when no container, running or stopped, matches the key


class QuarantineReleaseRequest(BaseModel):
    """Body of ``POST /api/quarantine/release``: the stored key to release."""

    key: str


class HealthCheck(BaseModel):
    """Autoheal's own health, returned by ``GET /health``."""

    status: str
    timestamp: str
    docker_connected: bool
    monitoring_active: bool


class SystemStatus(BaseModel):
    """Overall Autoheal status, returned by ``GET /api/status``."""

    monitoring_active: bool
    docker_connected: bool
    total_containers: int
    monitored_containers: int
    quarantined_containers: int
    maintenance_mode: bool
    maintenance_start_time: str | None
    config: AutoHealConfig


class ActionResult(BaseModel):
    """Outcome of an action: a ``status`` and a ``message``."""

    status: str
    message: str


class MaintenanceChange(ActionResult):
    """Outcome of enabling or disabling maintenance mode, with the resulting maintenance state."""

    maintenance_mode: bool
    maintenance_start_time: str | None = None


class MaintenanceStatus(BaseModel):
    """Whether maintenance mode is on, returned by ``GET /api/maintenance/status``."""

    maintenance_mode: bool
    maintenance_start_time: str | None


class EventInfo(BaseModel):
    """One event in the ``GET /api/events`` list."""

    timestamp: str
    container_id: str
    container_name: str
    event_type: str
    restart_count: int
    status: str
    message: str


class NotificationsConfigInfo(BaseModel):
    """Notification settings, as ``GET /api/notifications/config`` returns them."""

    enabled: bool
    services: list[NotificationService]
    event_filters: list[str]


class NotificationsConfigUpdate(ActionResult):
    """Outcome of ``PUT /api/notifications/config``, with its ``config``."""

    config: NotificationsConfigInfo


class NotificationServiceChange(ActionResult):
    """Outcome of adding (``POST``) or updating (``PUT``) a notification service, with the ``service``."""

    service: NotificationService


class SuccessResult(BaseModel):
    """A bare ``success`` flag, returned by the Uptime-Kuma mapping delete and disable routes."""

    success: bool


class UptimeKumaTestResult(SuccessResult):
    """Outcome of ``POST /api/uptime-kuma/test-connection``; ``monitor_count`` is set only on success."""

    message: str
    monitor_count: int | None = None


class UptimeKumaMonitors(BaseModel):
    """Uptime-Kuma monitors, returned by ``GET /api/uptime-kuma/monitors``."""

    monitors: list[dict[str, Any]]


class UptimeKumaEnableResult(UptimeKumaMonitors, SuccessResult):
    """Outcome of ``POST /api/uptime-kuma/enable``: the monitors and the ``auto_mappings``."""

    auto_mappings: list[UptimeKumaMapping]


class UptimeKumaMappings(BaseModel):
    """Container-to-monitor mappings, returned by ``GET /api/uptime-kuma/mappings``."""

    mappings: list[UptimeKumaMapping]


class UptimeKumaMappingResult(SuccessResult):
    """Outcome of ``POST /api/uptime-kuma/mappings``, with the ``mapping``."""

    mapping: UptimeKumaMapping


class ContainerDetails(BaseModel):
    """One container as ``GET /api/containers/{container_id}`` returns it.

    The fields are the keys of ``DockerClientWrapper.get_container_info`` plus the monitoring
    state added by the route. ``extra="allow"`` keeps any other key that dict gains, so declaring
    this model can never drop a field the frontend or a script reads.
    """

    model_config = ConfigDict(extra="allow")

    id: str
    full_id: str
    name: str
    stable_id: str
    recovery_id: str
    image: str | None = None
    image_id: str | None = None
    status: str
    state: dict[str, Any]
    labels: dict[str, Any]
    networks: list[str]
    created: Any = None
    started_at: Any = None
    finished_at: Any = None
    exit_code: Any = None
    restart_count: int
    health: dict[str, Any] | None
    restart_policy: dict[str, Any]
    compose_project: str | None = None
    compose_service: str | None = None
    monitored: bool
    quarantined: bool
    recent_restart_count: int
    total_restart_count: int
    custom_health_check: HealthCheckConfig | None
