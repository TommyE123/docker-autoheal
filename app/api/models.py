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
    container_ids: list[str]
    enabled: bool


class ContainerInfo(BaseModel):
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
    key: str


class HealthCheck(BaseModel):
    status: str
    timestamp: str
    docker_connected: bool
    monitoring_active: bool


class SystemStatus(BaseModel):
    monitoring_active: bool
    docker_connected: bool
    total_containers: int
    monitored_containers: int
    quarantined_containers: int
    maintenance_mode: bool
    maintenance_start_time: str | None
    config: AutoHealConfig


class ActionResult(BaseModel):
    status: str
    message: str


class MaintenanceChange(ActionResult):
    maintenance_mode: bool
    maintenance_start_time: str | None = None


class MaintenanceStatus(BaseModel):
    maintenance_mode: bool
    maintenance_start_time: str | None


class EventInfo(BaseModel):
    timestamp: str
    container_id: str
    container_name: str
    event_type: str
    restart_count: int
    status: str
    message: str


class NotificationsConfigInfo(BaseModel):
    enabled: bool
    services: list[NotificationService]
    event_filters: list[str]


class NotificationsConfigUpdate(ActionResult):
    config: NotificationsConfigInfo


class NotificationServiceChange(ActionResult):
    service: NotificationService


class SuccessResult(BaseModel):
    success: bool


class UptimeKumaTestResult(SuccessResult):
    message: str
    monitor_count: int | None = None


class UptimeKumaMonitors(BaseModel):
    monitors: list[dict[str, Any]]


class UptimeKumaEnableResult(UptimeKumaMonitors, SuccessResult):
    auto_mappings: list[UptimeKumaMapping]


class UptimeKumaMappings(BaseModel):
    mappings: list[UptimeKumaMapping]


class UptimeKumaMappingResult(SuccessResult):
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
