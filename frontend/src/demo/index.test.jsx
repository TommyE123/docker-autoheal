import { describe, it, expect, afterEach, vi } from "vitest";
import api, { getHealth } from "../services/api";
import { addAnalytics, installMockApi, renderDemo } from "./index.jsx";
import { createDemoState } from "./mockApi.js";

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
  document.body.innerHTML = "";
});

describe("installMockApi", () => {
  it("routes every API request, including the health check, to the demo", async () => {
    installMockApi(createDemoState());
    expect((await api.get("/status")).data.total_containers).toBe(6);
    expect((await getHealth()).data.status).toBe("healthy");
  });
});

describe("addAnalytics", () => {
  it("adds the Cloudflare beacon only when a token is set", () => {
    addAnalytics("");
    addAnalytics(undefined);
    expect(document.querySelector("script")).toBeNull();
    addAnalytics("abc123");
    const script = document.querySelector("script");
    expect(script.src).toBe(
      "https://static.cloudflareinsights.com/beacon.min.js",
    );
    expect(script.defer).toBe(true);
    expect(JSON.parse(script.dataset.cfBeacon)).toEqual({ token: "abc123" });
  });
});

describe("renderDemo", () => {
  it("renders the banner and app under the base path", async () => {
    const root = { render: vi.fn() };
    renderDemo(root, {
      BASE_URL: "/docker-autoheal/",
      VITE_DEMO_VERSION: "v2.7.0",
      VITE_CF_ANALYTICS_TOKEN: "",
    });
    expect(document.title).toBe("Docker Auto-Heal Demo");
    expect((await api.get("/status")).data.total_containers).toBe(6);
    const router = root.render.mock.calls[0][0].props.children;
    expect(router.type.name).toBe("BrowserRouter");
    expect(router.props.basename).toBe("/docker-autoheal");
    expect(router.props.useTransitions).toBe(false);
    const [banner, queryProvider] = router.props.children;
    expect(banner.props).toMatchObject({ version: "v2.7.0" });
    expect(queryProvider.type.name).toBe("QueryClientProvider");
    expect(queryProvider.props.children.type.name).toBe("App");
  });

  it("falls back to the root path and a development label", () => {
    const root = { render: vi.fn() };
    renderDemo(root, {});
    const router = root.render.mock.calls[0][0].props.children;
    expect(router.props.basename).toBe("/");
    expect(router.props.children[0].props.version).toBe("a development build");
  });
});
