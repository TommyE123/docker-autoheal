import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import * as api from "./api";
import defaultApi from "./api";

const fetchMock = vi.fn();

const jsonResponse = (data, status = 200) =>
  new Response(JSON.stringify(data), { status });

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async () => jsonResponse({ ok: true }));
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

const lastCall = () => {
  const [url, init] = fetchMock.mock.calls.at(-1);
  return { url, init };
};

describe("api service", () => {
  it("sends JSON requests with no-store caching under the /api base", async () => {
    await api.updateContainerSelection(["abc123", "def456"], true);
    const { url, init } = lastCall();
    expect(url).toBe("/api/containers/select");
    expect(init).toMatchObject({
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
    });
    expect(JSON.parse(init.body)).toEqual({
      container_ids: ["abc123", "def456"],
      enabled: true,
    });
  });

  it("does not set caching headers on requests", async () => {
    await api.getSystemStatus();
    expect(lastCall().init.headers).toEqual({});
  });

  it("returns the parsed body as data", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ total_containers: 3 }));
    expect((await api.getSystemStatus()).data).toEqual({ total_containers: 3 });
  });

  it("resolves to null data for an empty body and raw text for non-JSON", async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    expect((await api.clearEvents()).data).toBeNull();
    fetchMock.mockResolvedValueOnce(new Response("plain text"));
    expect((await api.getSystemStatus()).data).toBe("plain text");
  });

  it("requests events with only the limit by default", async () => {
    await api.getEvents();
    expect(lastCall().url).toBe("/api/events?limit=50");
  });

  it("passes event_type and container, omitting empty values", async () => {
    await api.getEvents(25, { eventType: "restart", container: "web" });
    expect(lastCall().url).toBe(
      "/api/events?limit=25&event_type=restart&container=web",
    );

    await api.getEvents(100, { eventType: "", container: "" });
    expect(lastCall().url).toBe("/api/events?limit=100");
  });

  it("passes an abort signal through to fetch for the polled requests", async () => {
    const { signal } = new AbortController();

    await api.getEvents(50, {}, { signal });
    expect(lastCall().init.signal).toBe(signal);

    await api.getContainers(true, { signal });
    expect(lastCall().init.signal).toBe(signal);

    await api.getSystemStatus({ signal });
    expect(lastCall().init.signal).toBe(signal);

    await api.getQuarantine({ signal });
    expect(lastCall().init.signal).toBe(signal);
  });

  it("requests containers including stopped ones when asked", async () => {
    await api.getContainers(true);
    expect(lastCall().url).toBe("/api/containers?include_stopped=true");
  });

  it("leaves null and undefined params out of the query string", async () => {
    await defaultApi.get("/events", {
      params: { limit: 5, container: null, event_type: undefined },
    });
    expect(lastCall().url).toBe("/api/events?limit=5");
  });

  it("defaults to excluding stopped containers", async () => {
    await api.getContainers();
    expect(lastCall().url).toBe("/api/containers?include_stopped=false");
  });

  it("calls the health endpoint outside the API base", async () => {
    await api.getHealth();
    expect(lastCall().url).toBe("/health");
  });

  it("sends a config import as multipart form data without a JSON content type", async () => {
    const file = new File(["{}"], "config.json", { type: "application/json" });
    await api.importConfig(file);

    const { url, init } = lastCall();
    expect(url).toBe("/api/config/import");
    expect(init.method).toBe("POST");
    expect(init.body).toBeInstanceOf(FormData);
    expect(init.body.get("file")).toBe(file);
    expect(init.headers).toEqual({});
  });

  it("passes an AbortSignal through to fetch", async () => {
    const { signal } = new AbortController();
    await defaultApi.get("/status", { signal });
    expect(lastCall().init.signal).toBe(signal);
  });
});

describe("api base URL", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it.each(["/custom/", "/custom//", "/custom"])(
    "joins VITE_API_URL %s to the path with a single slash",
    async (base) => {
      vi.stubEnv("VITE_API_URL", base);
      vi.resetModules();
      const fresh = await import("./api");
      await fresh.getSystemStatus();
      expect(lastCall().url).toBe("/custom/status");
    },
  );
});

describe("api error handling", () => {
  it.each([
    [400, { detail: "bad input" }],
    [500, { detail: "boom" }],
  ])(
    "rejects HTTP %i with the status and body on error.response",
    async (status, body) => {
      fetchMock.mockResolvedValueOnce(jsonResponse(body, status));
      await expect(api.getSystemStatus()).rejects.toMatchObject({
        message: `Request failed with status code ${status}`,
        response: { status, data: body },
      });
    },
  );

  it("keeps the raw text as data when an error body is not JSON", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response("Bad Gateway", { status: 502 }),
    );
    await expect(api.getSystemStatus()).rejects.toMatchObject({
      response: { status: 502, data: "Bad Gateway" },
    });
  });

  it("propagates a network error unchanged", async () => {
    const error = new TypeError("Failed to fetch");
    fetchMock.mockRejectedValueOnce(error);
    await expect(api.getSystemStatus()).rejects.toBe(error);
    fetchMock.mockRejectedValueOnce(error);
    await expect(api.getHealth()).rejects.toBe(error);
  });
});

describe("api endpoint wrappers", () => {
  const config = { interval_seconds: 30 };

  it.each([
    ["getSystemStatus", () => api.getSystemStatus(), "get", ["/status"]],
    [
      "getContainerDetails",
      () => api.getContainerDetails("abc"),
      "get",
      ["/containers/abc"],
    ],
    [
      "restartContainer",
      () => api.restartContainer("abc"),
      "post",
      ["/containers/abc/restart"],
    ],
    [
      "unquarantineContainer",
      () => api.unquarantineContainer("abc"),
      "post",
      ["/containers/abc/unquarantine"],
    ],
    ["getQuarantine", () => api.getQuarantine(), "get", ["/quarantine"]],
    [
      "releaseQuarantineEntry",
      () => api.releaseQuarantineEntry("compose:stack:web#2"),
      "post",
      ["/quarantine/release", { key: "compose:stack:web#2" }],
    ],
    ["getConfig", () => api.getConfig(), "get", ["/config"]],
    [
      "updateConfig",
      () => api.updateConfig(config),
      "put",
      ["/config", config],
    ],
    [
      "updateMonitorConfig",
      () => api.updateMonitorConfig(config),
      "put",
      ["/config/monitor", config],
    ],
    [
      "updateRestartConfig",
      () => api.updateRestartConfig(config),
      "put",
      ["/config/restart", config],
    ],
    ["exportConfig", () => api.exportConfig(), "get", ["/config/export"]],
    [
      "updateObservabilityConfig",
      () => api.updateObservabilityConfig(config),
      "put",
      ["/config/observability", config],
    ],
    ["getHealthChecks", () => api.getHealthChecks(), "get", ["/healthchecks"]],
    [
      "getHealthCheck",
      () => api.getHealthCheck("abc"),
      "get",
      ["/healthchecks/abc"],
    ],
    [
      "addHealthCheck",
      () => api.addHealthCheck(config),
      "post",
      ["/healthchecks", config],
    ],
    [
      "deleteHealthCheck",
      () => api.deleteHealthCheck("abc"),
      "delete",
      ["/healthchecks/abc"],
    ],
    ["clearEvents", () => api.clearEvents(), "delete", ["/events"]],
    [
      "enableMaintenanceMode",
      () => api.enableMaintenanceMode(),
      "post",
      ["/maintenance/enable"],
    ],
    [
      "disableMaintenanceMode",
      () => api.disableMaintenanceMode(),
      "post",
      ["/maintenance/disable"],
    ],
    [
      "getMaintenanceStatus",
      () => api.getMaintenanceStatus(),
      "get",
      ["/maintenance/status"],
    ],
    [
      "getNotificationsConfig",
      () => api.getNotificationsConfig(),
      "get",
      ["/notifications/config"],
    ],
    [
      "updateNotificationsConfig",
      () => api.updateNotificationsConfig(config),
      "put",
      ["/notifications/config", config],
    ],
    [
      "addNotificationService",
      () => api.addNotificationService(config),
      "post",
      ["/notifications/services", config],
    ],
    [
      "updateNotificationService",
      () => api.updateNotificationService("discord", config),
      "put",
      ["/notifications/services/discord", config],
    ],
    [
      "testNotificationService",
      () => api.testNotificationService("discord"),
      "post",
      ["/notifications/test/discord"],
    ],
    [
      "getContainers",
      () => api.getContainers(true),
      "get",
      ["/containers?include_stopped=true"],
    ],
    [
      "updateContainerSelection",
      () => api.updateContainerSelection(["abc"], true),
      "post",
      ["/containers/select", { container_ids: ["abc"], enabled: true }],
    ],
    [
      "getEvents",
      () => api.getEvents(10, { eventType: "restart" }),
      "get",
      ["/events?limit=10&event_type=restart"],
    ],
    [
      "deleteNotificationService",
      () => api.deleteNotificationService("discord"),
      "delete",
      ["/notifications/services/discord"],
    ],
    [
      "testUnsavedNotificationService",
      () => api.testUnsavedNotificationService(config),
      "post",
      ["/notifications/test", config],
    ],
  ])(
    "%s calls the expected endpoint",
    async (_name, call, method, expected) => {
      await call();
      const { url, init } = lastCall();
      expect(url).toBe(`/api${expected[0]}`);
      expect(init.method).toBe(method.toUpperCase());
      const body = expected[1];
      if (body) {
        expect(JSON.parse(init.body)).toEqual(body);
      } else {
        expect(init.body).toBeUndefined();
      }
    },
  );
});

describe("notification service names in URLs", () => {
  const config = { interval_seconds: 30 };

  it.each([
    [
      "updateNotificationService",
      () => api.updateNotificationService("discord", config),
      "put",
      "/notifications/services/discord",
    ],
    [
      "updateNotificationService with # and ?",
      () => api.updateNotificationService("Discord #1?", config),
      "put",
      "/notifications/services/Discord%20%231%3F",
    ],
    [
      "deleteNotificationService",
      () => api.deleteNotificationService("discord"),
      "delete",
      "/notifications/services/discord",
    ],
    [
      "deleteNotificationService with # and ?",
      () => api.deleteNotificationService("Discord #1?"),
      "delete",
      "/notifications/services/Discord%20%231%3F",
    ],
    [
      "testNotificationService",
      () => api.testNotificationService("discord"),
      "post",
      "/notifications/test/discord",
    ],
    [
      "testNotificationService with # and ?",
      () => api.testNotificationService("Discord #1?"),
      "post",
      "/notifications/test/Discord%20%231%3F",
    ],
  ])("%s sends the encoded name", async (_name, call, method, path) => {
    await call();
    const { url, init } = lastCall();
    expect(url).toBe(`/api${path}`);
    expect(init.method).toBe(method.toUpperCase());
  });
});
