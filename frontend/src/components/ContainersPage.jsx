import { useState, useId, useTransition } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Card,
  Table,
  Button,
  Badge,
  Form,
  Spinner,
  Modal,
  Alert,
} from "react-bootstrap";
import { useAlert } from "../hooks/useAlert";
import { containersQuery, quarantineQuery } from "../queries";
import { POLL_INTERVAL_MS } from "../queryClient";
import {
  updateContainerSelection,
  restartContainer,
  unquarantineContainer,
  releaseQuarantineEntry,
  getContainerDetails,
} from "../services/api";

// Effective Uptime Kuma status shared by the badge and the column sort: a
// missing status means not mapped (4), or unknown (6) when a monitor is mapped.
const getUptimeKumaStatus = (container) =>
  container.uptime_kuma_status ?? (container.uptime_kuma_monitor_name ? 6 : 4);

const isMissingSortValue = (value) =>
  value === null || value === undefined || value === "";

// Sortable columns and how to read and compare their values. "number" columns
// compare numerically; the rest compare as case-insensitive text.
const SORT_COLUMNS = {
  name: { label: "Name", value: (container) => container.name, type: "text" },
  id: { label: "ID", value: (container) => container.id, type: "text" },
  image: {
    label: "Image",
    value: (container) => container.image,
    type: "text",
  },
  status: {
    label: "Status",
    value: (container) => container.status,
    type: "text",
  },
  health: {
    label: "Health",
    value: (container) => container.health?.status,
    type: "text",
  },
  kuma: { label: "Kuma Status", value: getUptimeKumaStatus, type: "number" },
  monitored: {
    label: "Monitored",
    value: (container) => (container.monitored ? 1 : 0),
    type: "number",
  },
  restarts: {
    label: "Restarts",
    value: (container) => {
      const count = isMissingSortValue(container.restart_count)
        ? null
        : Number(container.restart_count);
      return Number.isFinite(count) ? count : null;
    },
    type: "number",
  },
};

// Case-insensitive and locale-independent, so ordering is the same in every
// browser and in tests.
const compareText = (left, right) => {
  const a = String(left).toLowerCase();
  const b = String(right).toLowerCase();
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
};

const compareContainers = (a, b, column, direction) => {
  const aValue = column.value(a);
  const bValue = column.value(b);
  const aMissing = isMissingSortValue(aValue);
  const bMissing = isMissingSortValue(bValue);

  // Missing values stay at the bottom in both directions.
  if (aMissing || bMissing) {
    return Number(aMissing) - Number(bMissing) || compareText(a.name, b.name);
  }

  const result =
    column.type === "number"
      ? Number(aValue) - Number(bValue)
      : compareText(aValue, bValue);

  if (result !== 0) {
    return direction === "desc" ? -result : result;
  }
  // Equal values tie-break on name A-Z, keeping the order stable across polls.
  return compareText(a.name, b.name);
};

const sortContainers = (containers, sort) => {
  const column = SORT_COLUMNS[sort.key];
  return [...containers].sort((a, b) =>
    compareContainers(a, b, column, sort.direction),
  );
};

// A sortable column heading. The button keeps the heading keyboard-operable;
// the arrow shows only on the active column.
function SortableHeader({ column, label, sort, onSort }) {
  const active = sort.key === column;
  const asc = sort.direction === "asc";
  const ariaSort = active ? (asc ? "ascending" : "descending") : "none";
  return (
    <th aria-sort={ariaSort}>
      <button
        type="button"
        className="btn btn-link p-0 text-reset fw-semibold text-decoration-none"
        onClick={() => onSort(column)}
      >
        {label}
        {active && (
          <i
            className={`bi ${asc ? "bi-caret-up-fill" : "bi-caret-down-fill"} ms-1 small`}
            aria-hidden="true"
          ></i>
        )}
      </button>
    </th>
  );
}

// A row's action button with its own pending state. onClick receives
// startTransition, so the pending state starts when the action is confirmed
// rather than when the confirmation opens.
function RowActionButton({ icon, onClick, ...props }) {
  const [isPending, startTransition] = useTransition();
  return (
    <Button
      {...props}
      size="sm"
      disabled={isPending}
      onClick={() => onClick(startTransition)}
    >
      {isPending ? (
        <Spinner animation="border" size="sm" />
      ) : (
        <i className={`bi ${icon}`}></i>
      )}
    </Button>
  );
}

function ContainersPage() {
  const id = useId();
  const containerDetailsTitleId = `${id}-container-details-title`;
  const confirmationTitleId = `${id}-confirmation-title`;
  const queryClient = useQueryClient();
  const [selectedContainers, setSelectedContainers] = useState(new Set());
  const [sort, setSort] = useState({ key: "name", direction: "asc" });
  const [showModal, setShowModal] = useState(false);
  const [modalContainer, setModalContainer] = useState(null);
  const { alert, showAlert, clearAlert } = useAlert();
  const [isEnabling, startEnabling] = useTransition();
  const [isDisabling, startDisabling] = useTransition();
  const selectionPending = isEnabling || isDisabling;
  const [confirmModal, setConfirmModal] = useState({
    show: false,
    title: "",
    message: "",
    onConfirm: null,
  });

  // Polled every few seconds. Polling pauses while the tab is hidden and the
  // query refetches when it becomes visible again. The query is shared with
  // the Events page filter, so both use one cache entry.
  const containersResult = useQuery({
    ...containersQuery(true), // Include stopped containers
    refetchInterval: POLL_INTERVAL_MS,
  });
  const containers = containersResult.data ?? [];
  // Quarantine entries whose container was removed: no row above can release them.
  const quarantineResult = useQuery({
    ...quarantineQuery(),
    refetchInterval: POLL_INTERVAL_MS,
  });
  const orphanedEntries = (quarantineResult.data ?? []).filter(
    (entry) => entry.container_name === null,
  );
  // Compared by time, as a retry with no data loaded clears isError on every poll.
  const quarantineFailed =
    quarantineResult.errorUpdatedAt > quarantineResult.dataUpdatedAt;
  // Derived on each render so the chosen sort follows polled and refreshed data.
  const sortedContainers = sortContainers(containers, sort);
  const errorUpdatedAt = containersResult.errorUpdatedAt;
  // With no data ever loaded, TanStack Query reports the retry after a failure
  // as pending again and clears the error, though errorUpdatedAt is kept. Treat
  // that retry as still failed, not as a first load, so the page keeps showing
  // the alert instead of flipping back to the spinner on every poll. A remount
  // while the shared query is in that state shows the stale alert until the
  // new request settles, because it looks the same as a poll retry.
  const retryingAfterFailure = containersResult.isPending && errorUpdatedAt > 0;
  const loading = containersResult.isPending && !retryingAfterFailure;

  // A failed poll shows an alert until it is dismissed or a poll succeeds.
  // Dismissal is remembered per failure, so the next failed poll shows it again.
  const [dismissedErrorAt, setDismissedErrorAt] = useState(0);
  const loadError =
    (containersResult.isError || retryingAfterFailure) &&
    errorUpdatedAt !== dismissedErrorAt
      ? { variant: "danger", message: "Failed to load containers" }
      : null;
  const shownAlert = alert ?? loadError;

  const fetchContainers = () =>
    queryClient.invalidateQueries({ queryKey: ["containers"] });

  const showConfirm = (title, message, onConfirm) => {
    setConfirmModal({ show: true, title, message, onConfirm });
  };

  const handleConfirm = () => {
    if (confirmModal.onConfirm) {
      confirmModal.onConfirm();
    }
    setConfirmModal({ show: false, title: "", message: "", onConfirm: null });
  };

  const handleCancelConfirm = () => {
    setConfirmModal({ show: false, title: "", message: "", onConfirm: null });
  };

  const handleSort = (key) => {
    setSort((current) =>
      current.key === key
        ? { key, direction: current.direction === "asc" ? "desc" : "asc" }
        : { key, direction: "asc" },
    );
  };

  const toggleSelection = (containerId) => {
    const newSelection = new Set(selectedContainers);
    if (newSelection.has(containerId)) {
      newSelection.delete(containerId);
    } else {
      newSelection.add(containerId);
    }
    setSelectedContainers(newSelection);
  };

  const toggleSelectAll = () => {
    if (selectedContainers.size === containers.length) {
      setSelectedContainers(new Set());
    } else {
      setSelectedContainers(new Set(containers.map((c) => c.id)));
    }
  };

  const handleEnableAutoheal = () => {
    startEnabling(async () => {
      try {
        await updateContainerSelection(Array.from(selectedContainers), true);
        showAlert(
          "success",
          `Enabled auto-heal for ${selectedContainers.size} container(s)`,
        );
        setSelectedContainers(new Set());
        fetchContainers();
      } catch {
        showAlert("danger", "Failed to enable auto-heal");
      }
    });
  };

  const handleDisableAutoheal = () => {
    startDisabling(async () => {
      try {
        await updateContainerSelection(Array.from(selectedContainers), false);
        showAlert(
          "success",
          `Disabled auto-heal for ${selectedContainers.size} container(s)`,
        );
        setSelectedContainers(new Set());
        fetchContainers();
      } catch {
        showAlert("danger", "Failed to disable auto-heal");
      }
    });
  };

  const handleRestart = (containerId, containerName, startTransition) => {
    showConfirm(
      "Restart Container",
      `Are you sure you want to restart container "${containerName}"?`,
      () =>
        startTransition(async () => {
          try {
            await restartContainer(containerId);
            showAlert("success", `Container "${containerName}" restarted`);
            fetchContainers();
          } catch {
            showAlert("danger", "Failed to restart container");
          }
        }),
    );
  };

  const handleUnquarantine = (containerId, containerName, startTransition) => {
    showConfirm(
      "Remove from Quarantine",
      `Are you sure you want to remove "${containerName}" from quarantine?`,
      () =>
        startTransition(async () => {
          try {
            await unquarantineContainer(containerId);
            showAlert(
              "success",
              `Container "${containerName}" removed from quarantine`,
            );
            fetchContainers();
          } catch {
            showAlert("danger", "Failed to unquarantine container");
          }
        }),
    );
  };

  const handleReleaseEntry = (key, startTransition) => {
    showConfirm(
      "Release Quarantine Entry",
      `Are you sure you want to release the quarantine entry "${key}"? A container later created with this identity will not start out quarantined.`,
      () =>
        startTransition(async () => {
          try {
            await releaseQuarantineEntry(key);
            showAlert("success", `Quarantine entry "${key}" released`);
          } catch (error) {
            // A 409 explains that a container matches the key again.
            const detail = error.response?.data?.detail;
            showAlert(
              "danger",
              typeof detail === "string"
                ? detail
                : "Failed to release quarantine entry",
            );
          }
          // Refreshed either way: a refused entry may now match a container.
          queryClient.invalidateQueries({ queryKey: ["quarantine"] });
          queryClient.invalidateQueries({ queryKey: ["system-status"] });
        }),
    );
  };

  const showContainerDetails = async (containerId) => {
    try {
      const response = await getContainerDetails(containerId);
      setModalContainer(response.data);
      setShowModal(true);
    } catch {
      showAlert("danger", "Failed to load container details");
    }
  };

  const getStatusBadge = (status) => {
    const variants = {
      running: "success",
      exited: "danger",
      paused: "warning",
      restarting: "info",
    };
    return <Badge bg={variants[status] || "secondary"}>{status}</Badge>;
  };

  const getHealthBadge = (health) => {
    if (!health) return <span className="text-muted">N/A</span>;

    const variants = {
      healthy: "success",
      unhealthy: "danger",
      starting: "warning",
    };
    return (
      <Badge bg={variants[health.status] || "secondary"}>{health.status}</Badge>
    );
  };

  const getUptimeKumaStatusBadge = (container) => {
    // Status codes: 0=down, 1=up, 2=pending, 3=maintenance
    const statusConfig = {
      0: { variant: "danger", icon: "bi-x-circle-fill", text: "Down" },
      1: { variant: "success", icon: "bi-check-circle-fill", text: "Up" },
      2: { variant: "warning", icon: "bi-clock-fill", text: "Pending" },
      3: { variant: "info", icon: "bi-tools", text: "Maintenance" },
      4: { variant: "secondary", icon: "bi-link-45deg", text: "Not Mapped" },
      5: { variant: "secondary", icon: "bi-slash-circle", text: "Disabled" },
      6: { variant: "secondary", icon: "bi-question-circle", text: "Unknown" },
    };

    const status = getUptimeKumaStatus(container);

    const config = statusConfig[status] || {
      variant: "secondary",
      icon: "bi-question-circle",
      text: "Unknown",
    };

    return (
      <Badge
        bg={config.variant}
        title={container.uptime_kuma_monitor_name || ""}
      >
        {config.text}
      </Badge>
    );
  };

  if (loading) {
    return (
      <div className="text-center py-5">
        <Spinner animation="border" variant="primary" />
        <div className="mt-2">Loading containers...</div>
      </div>
    );
  }

  return (
    <>
      {shownAlert && (
        <Alert
          // react-bootstrap's Alert hides itself when closed. A separate key
          // per source gives the load failure a fresh Alert after an action
          // alert was closed, instead of reusing the hidden one.
          key={shownAlert === alert ? "action" : "load-error"}
          variant={shownAlert.variant}
          dismissible
          className="alert-floating"
          onClose={() => {
            // Dismiss only the alert on screen: a toast must not also
            // dismiss a load failure that is still outstanding behind it.
            if (alert) clearAlert();
            else setDismissedErrorAt(errorUpdatedAt);
          }}
        >
          {shownAlert.message}
        </Alert>
      )}

      <Card>
        <Card.Header className="d-flex flex-wrap justify-content-between align-items-center gap-2">
          <h5 className="mb-0">
            <i className="bi bi-box me-2"></i>
            Containers
          </h5>
          <div className="d-flex flex-wrap gap-2">
            <Button variant="primary" size="sm" onClick={fetchContainers}>
              <i className="bi bi-arrow-clockwise me-1"></i>
              Refresh
            </Button>
            <Button
              variant="success"
              size="sm"
              onClick={handleEnableAutoheal}
              disabled={selectedContainers.size === 0 || selectionPending}
            >
              {isEnabling ? (
                <Spinner animation="border" size="sm" className="me-1" />
              ) : (
                <i className="bi bi-check-circle me-1"></i>
              )}
              Enable Auto-Heal
            </Button>
            <Button
              variant="warning"
              size="sm"
              onClick={handleDisableAutoheal}
              disabled={selectedContainers.size === 0 || selectionPending}
            >
              {isDisabling ? (
                <Spinner animation="border" size="sm" className="me-1" />
              ) : (
                <i className="bi bi-x-circle me-1"></i>
              )}
              Disable Auto-Heal
            </Button>
          </div>
        </Card.Header>

        <Card.Body className="p-0">
          <Table responsive hover className="mb-0">
            <thead>
              <tr>
                <th style={{ width: "40px" }}>
                  <Form.Check
                    type="checkbox"
                    aria-label="Select all containers"
                    checked={
                      selectedContainers.size === containers.length &&
                      containers.length > 0
                    }
                    onChange={toggleSelectAll}
                  />
                </th>
                {Object.entries(SORT_COLUMNS).map(([key, { label }]) => (
                  <SortableHeader
                    key={key}
                    column={key}
                    label={label}
                    sort={sort}
                    onSort={handleSort}
                  />
                ))}
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {containers.length === 0 ? (
                <tr>
                  <td colSpan="10" className="text-center py-4 text-muted">
                    No containers found
                  </td>
                </tr>
              ) : (
                sortedContainers.map((container) => (
                  <tr
                    key={container.id}
                    style={{ cursor: "pointer" }}
                    onClick={() => showContainerDetails(container.id)}
                  >
                    <td onClick={(e) => e.stopPropagation()}>
                      <Form.Check
                        type="checkbox"
                        aria-label={`Select ${container.name}`}
                        checked={selectedContainers.has(container.id)}
                        onChange={() => toggleSelection(container.id)}
                      />
                    </td>
                    <td>
                      <strong>{container.name}</strong>
                    </td>
                    <td>
                      <code>{container.id}</code>
                    </td>
                    <td className="small">{container.image}</td>
                    <td>{getStatusBadge(container.status)}</td>
                    <td>{getHealthBadge(container.health)}</td>
                    <td>{getUptimeKumaStatusBadge(container)}</td>
                    <td>
                      {container.monitored && <Badge bg="info">Yes</Badge>}
                      {container.quarantined && (
                        <Badge bg="warning" className="ms-1">
                          Quarantined
                        </Badge>
                      )}
                    </td>
                    <td>{container.restart_count}</td>
                    <td onClick={(e) => e.stopPropagation()}>
                      <RowActionButton
                        variant="primary"
                        icon="bi-arrow-clockwise"
                        onClick={(startTransition) =>
                          handleRestart(
                            container.id,
                            container.name,
                            startTransition,
                          )
                        }
                        className="me-1"
                        title="Restart"
                        aria-label={`Restart ${container.name}`}
                      />
                      {container.quarantined && (
                        <RowActionButton
                          variant="success"
                          icon="bi-unlock"
                          onClick={(startTransition) =>
                            handleUnquarantine(
                              container.id,
                              container.name,
                              startTransition,
                            )
                          }
                          title="Unquarantine"
                          aria-label={`Unquarantine ${container.name}`}
                        />
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </Table>
        </Card.Body>
      </Card>

      {quarantineFailed && (
        <Alert variant="warning" className="mt-3">
          Could not check for quarantine entries with no container
        </Alert>
      )}

      {orphanedEntries.length > 0 && (
        <Card className="mt-3">
          <Card.Header>
            <h5 className="mb-0">
              <i className="bi bi-shield-exclamation me-2"></i>
              Quarantine entries with no container
            </h5>
          </Card.Header>
          <Card.Body>
            <p className="text-muted small">
              These containers were removed while quarantined. A container
              recreated with the same identity starts out quarantined, and is
              released automatically once it stays healthy. Release an entry if
              its container is gone for good.
            </p>
            <Table responsive size="sm" className="mb-0">
              <thead>
                <tr>
                  <th>Quarantine key</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {orphanedEntries.map((entry) => (
                  <tr key={entry.key}>
                    <td>
                      <code>{entry.key}</code>
                    </td>
                    <td>
                      <RowActionButton
                        variant="success"
                        icon="bi-unlock"
                        onClick={(startTransition) =>
                          handleReleaseEntry(entry.key, startTransition)
                        }
                        title="Release"
                        aria-label={`Release ${entry.key}`}
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </Table>
          </Card.Body>
        </Card>
      )}

      {/* Container Details Modal */}
      <Modal
        show={showModal}
        onHide={() => setShowModal(false)}
        size="lg"
        aria-labelledby={containerDetailsTitleId}
      >
        <Modal.Header closeButton>
          <Modal.Title id={containerDetailsTitleId}>
            Container Details
          </Modal.Title>
        </Modal.Header>
        <Modal.Body>
          {modalContainer && (
            <div>
              <h6>Basic Information</h6>
              <Table size="sm" bordered>
                <tbody>
                  <tr>
                    <th>ID:</th>
                    <td>
                      <code>{modalContainer.full_id}</code>
                    </td>
                  </tr>
                  <tr>
                    <th>Name:</th>
                    <td>{modalContainer.name}</td>
                  </tr>
                  <tr>
                    <th>Image:</th>
                    <td>{modalContainer.image}</td>
                  </tr>
                  <tr>
                    <th>Status:</th>
                    <td>{getStatusBadge(modalContainer.status)}</td>
                  </tr>
                  <tr>
                    <th>Exit Code:</th>
                    <td>{modalContainer.exit_code ?? "N/A"}</td>
                  </tr>
                  <tr>
                    <th>Restart Count:</th>
                    <td>{modalContainer.restart_count}</td>
                  </tr>
                  <tr>
                    <th>Recent Restarts:</th>
                    <td>{modalContainer.recent_restart_count}</td>
                  </tr>
                </tbody>
              </Table>

              <h6 className="mt-3">Monitoring</h6>
              <Table size="sm" bordered>
                <tbody>
                  <tr>
                    <th>Monitored:</th>
                    <td>{modalContainer.monitored ? "Yes" : "No"}</td>
                  </tr>
                  <tr>
                    <th>Quarantined:</th>
                    <td>{modalContainer.quarantined ? "Yes" : "No"}</td>
                  </tr>
                </tbody>
              </Table>

              {modalContainer.health && (
                <>
                  <h6 className="mt-3">Health Status</h6>
                  <pre className="bg-body-tertiary p-3 rounded">
                    {JSON.stringify(modalContainer.health, null, 2)}
                  </pre>
                </>
              )}

              <h6 className="mt-3">Labels</h6>
              <pre className="bg-body-tertiary p-3 rounded">
                {JSON.stringify(modalContainer.labels, null, 2)}
              </pre>
            </div>
          )}
        </Modal.Body>
      </Modal>

      {/* Confirmation Modal */}
      <Modal
        show={confirmModal.show}
        onHide={handleCancelConfirm}
        centered
        aria-labelledby={confirmationTitleId}
      >
        <Modal.Header closeButton>
          <Modal.Title id={confirmationTitleId}>
            {confirmModal.title}
          </Modal.Title>
        </Modal.Header>
        <Modal.Body>{confirmModal.message}</Modal.Body>
        <Modal.Footer>
          <Button variant="secondary" onClick={handleCancelConfirm}>
            Cancel
          </Button>
          <Button variant="primary" onClick={handleConfirm}>
            Confirm
          </Button>
        </Modal.Footer>
      </Modal>
    </>
  );
}

export default ContainersPage;
