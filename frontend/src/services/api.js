// Like axios, drop trailing slashes so "/api/" + "/status" is not "/api//status".
// A loop rather than a regex, which Sonar flags for backtracking.
function trimTrailingSlashes(url) {
  let end = url.length;
  while (end > 0 && url[end - 1] === "/") end -= 1;
  return url.slice(0, end);
}

const API_BASE_URL = trimTrailingSlashes(
  import.meta.env.VITE_API_URL || "/api",
);

/**
 * Send one request and resolve to `{ data, status }`.
 *
 * A non-2xx status rejects with an `Error` carrying `response: { status,
 * data }`, so callers can read `error.response?.data?.detail`. Network
 * failures reject with fetch's own `TypeError`. The global `fetch` is looked
 * up on every call so the demo build can replace it.
 */
async function request(
  method,
  path,
  { params, body, signal, baseUrl = API_BASE_URL } = {},
) {
  let url = `${baseUrl}${path}`;
  // Like axios, leave out params that are null or undefined.
  const query = new URLSearchParams(
    Object.entries(params ?? {}).filter(([, value]) => value != null),
  ).toString();
  if (query) url += `?${query}`;

  const init = { method, signal, cache: "no-store", headers: {} };
  if (body instanceof FormData) {
    // The browser sets the multipart Content-Type, including the boundary.
    init.body = body;
  } else if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }

  const response = await globalThis.fetch(url, init);
  const text = await response.text();
  let data = text;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    // Not JSON: hand the raw text to the caller.
  }

  if (!response.ok) {
    throw Object.assign(
      new Error(`Request failed with status code ${response.status}`),
      { response: { status: response.status, data } },
    );
  }
  return { data, status: response.status };
}

const api = {
  get: (path, options) => request("GET", path, options),
  post: (path, body, options) => request("POST", path, { ...options, body }),
  put: (path, body, options) => request("PUT", path, { ...options, body }),
  delete: (path, options) => request("DELETE", path, options),
};

// System Status
export const getSystemStatus = ({ signal } = {}) =>
  api.get("/status", { signal });
export const getHealth = () => request("GET", "/health", { baseUrl: "" });

// Containers
export const getContainers = (includeStopped = false, { signal } = {}) =>
  api.get("/containers", {
    params: { include_stopped: includeStopped },
    signal,
  });

export const getContainerDetails = (containerId) =>
  api.get(`/containers/${containerId}`);

export const updateContainerSelection = (containerIds, enabled) =>
  api.post("/containers/select", { container_ids: containerIds, enabled });

export const restartContainer = (containerId) =>
  api.post(`/containers/${containerId}/restart`);

export const unquarantineContainer = (containerId) =>
  api.post(`/containers/${containerId}/unquarantine`);

// Every stored quarantine key, with the name of the container it matches or null.
export const getQuarantine = ({ signal } = {}) =>
  api.get("/quarantine", { signal });

// Release a quarantine key no container matches. The key goes in the body
// because it can contain "#" and ":".
export const releaseQuarantineEntry = (key) =>
  api.post("/quarantine/release", { key });

// Configuration
export const getConfig = () => api.get("/config");
export const updateConfig = (config) => api.put("/config", config);
export const updateMonitorConfig = (config) =>
  api.put("/config/monitor", config);
export const updateRestartConfig = (config) =>
  api.put("/config/restart", config);
export const exportConfig = () => api.get("/config/export");
export const importConfig = (file) => {
  const formData = new FormData();
  formData.append("file", file);
  return api.post("/config/import", formData);
};

// Observability
export const updateObservabilityConfig = (observabilityConfig) =>
  api.put("/config/observability", observabilityConfig);

// Health Checks
export const getHealthChecks = () => api.get("/healthchecks");
export const getHealthCheck = (containerId) =>
  api.get(`/healthchecks/${containerId}`);
export const addHealthCheck = (healthCheck) =>
  api.post("/healthchecks", healthCheck);
export const deleteHealthCheck = (containerId) =>
  api.delete(`/healthchecks/${containerId}`);

// Events
export const getEvents = (
  limit = 50,
  { eventType, container } = {},
  { signal } = {},
) => {
  const params = { limit };
  if (eventType) params.event_type = eventType;
  if (container) params.container = container;
  return api.get("/events", { params, signal });
};
export const clearEvents = () => api.delete("/events");

// Maintenance Mode
export const enableMaintenanceMode = () => api.post("/maintenance/enable");
export const disableMaintenanceMode = () => api.post("/maintenance/disable");
export const getMaintenanceStatus = () => api.get("/maintenance/status");

// Notifications
export const getNotificationsConfig = () => api.get("/notifications/config");
export const updateNotificationsConfig = (config) =>
  api.put("/notifications/config", config);
export const addNotificationService = (service) =>
  api.post("/notifications/services", service);
export const updateNotificationService = (serviceName, service) =>
  api.put(
    `/notifications/services/${encodeURIComponent(serviceName)}`,
    service,
  );
export const deleteNotificationService = (serviceName) =>
  api.delete(`/notifications/services/${encodeURIComponent(serviceName)}`);
export const testNotificationService = (serviceName) =>
  api.post(`/notifications/test/${encodeURIComponent(serviceName)}`);
export const testUnsavedNotificationService = (service) =>
  api.post("/notifications/test", service);

export default api;
