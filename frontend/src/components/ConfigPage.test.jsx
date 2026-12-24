import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  within,
  waitFor,
  fireEvent,
  act,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";

vi.mock("../services/api", () => ({
  getConfig: vi.fn(),
  updateMonitorConfig: vi.fn(),
  updateRestartConfig: vi.fn(),
  updateObservabilityConfig: vi.fn(),
  exportConfig: vi.fn(),
  importConfig: vi.fn(),
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

import {
  getConfig,
  updateMonitorConfig,
  updateRestartConfig,
  updateObservabilityConfig,
  exportConfig,
  importConfig,
} from "../services/api";
import api from "../services/api";
import ConfigPage from "./ConfigPage";

const config = {
  monitor: {
    interval_seconds: 30,
    label_key: "autoheal",
    label_value: "true",
    include_all: false,
  },
  restart: {
    mode: "on-failure",
    cooldown_seconds: 10,
    max_restarts: 3,
    max_restarts_window_seconds: 300,
    respect_manual_stop: true,
    backoff: { enabled: false, initial_seconds: 5, multiplier: 2 },
  },
  observability: { log_level: "INFO", prometheus_enabled: false },
  uptime_kuma: { enabled: false },
};

// Uptime Kuma form is pre-filled so "Test Connection" is enabled without typing.
const kumaReadyConfig = {
  ...config,
  uptime_kuma: {
    enabled: false,
    server_url: "http://kuma.local",
    api_token: "tok123",
    username: "",
    auto_restart_on_down: true,
  },
};

const kumaEnabledConfig = {
  ...config,
  uptime_kuma: {
    enabled: true,
    server_url: "http://kuma.local",
    api_token: "tok123",
    username: "",
    auto_restart_on_down: true,
  },
};

const containers = [
  {
    id: "d0c4e7aa9912",
    stable_id: "proj_web-app",
    name: "web-app",
    status: "running",
  },
];
const monitors = [{ friendly_name: "web-monitor", status: 1 }];
const mappings = [
  {
    container_id: "proj_web-app",
    monitor_friendly_name: "web-monitor",
    auto_mapped: false,
  },
];

function mockKumaGets({
  monitors: m = [],
  mappings: mp = [],
  containers: c = [],
} = {}) {
  api.get.mockImplementation((url) => {
    if (url === "/uptime-kuma/monitors")
      return Promise.resolve({ data: { monitors: m } });
    if (url === "/uptime-kuma/mappings")
      return Promise.resolve({ data: { mappings: mp } });
    if (url === "/containers") return Promise.resolve({ data: c });
    return Promise.reject(new Error(`Unexpected GET ${url}`));
  });
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("ConfigPage", () => {
  it("renders monitor settings loaded from the API", async () => {
    getConfig.mockResolvedValue({ data: config });

    render(<ConfigPage />);

    expect(await screen.findByText("Monitor Settings")).toBeInTheDocument();
    expect(screen.getByText("Restart Policy")).toBeInTheDocument();
  });

  it("shows a validation modal instead of saving when the restart window is too small", async () => {
    const user = userEvent.setup();
    const invalidConfig = {
      ...config,
      restart: { ...config.restart, max_restarts_window_seconds: 5 },
    };
    getConfig.mockResolvedValue({ data: invalidConfig });

    render(<ConfigPage />);

    await screen.findByText("Monitor Settings");

    await user.click(
      screen.getByRole("button", { name: /save monitor settings/i }),
    );

    expect(
      await screen.findByText(/invalid monitor settings configuration/i),
    ).toBeInTheDocument();
    expect(updateMonitorConfig).not.toHaveBeenCalled();
  });

  it("saves monitor settings when the timing configuration is valid", async () => {
    const user = userEvent.setup();
    getConfig.mockResolvedValue({ data: config });
    updateMonitorConfig.mockResolvedValue({});

    render(<ConfigPage />);

    await screen.findByText("Monitor Settings");

    await user.click(
      screen.getByRole("button", { name: /save monitor settings/i }),
    );

    await waitForCalled(updateMonitorConfig, config.monitor);
  });

  describe("initial load", () => {
    it("shows a loading spinner before the configuration request settles", () => {
      getConfig.mockReturnValue(new Promise(() => {}));

      render(<ConfigPage />);

      expect(screen.getByText(/loading configuration/i)).toBeInTheDocument();
    });

    it("loads the configuration exactly once on mount", async () => {
      getConfig.mockResolvedValue({ data: config });

      render(<ConfigPage />);
      await screen.findByText("Monitor Settings");
      await act(async () => {});

      expect(getConfig).toHaveBeenCalledTimes(1);
    });

    it("keeps the page usable and logs an error when the Uptime Kuma data fails to load", async () => {
      const consoleError = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});
      try {
        getConfig.mockResolvedValue({ data: kumaEnabledConfig });
        api.get.mockRejectedValue(new Error("kuma down"));

        render(<ConfigPage />);

        expect(await screen.findByText("Monitor Settings")).toBeInTheDocument();
        await waitFor(() =>
          expect(consoleError).toHaveBeenCalledWith(
            "Failed to load Uptime Kuma data:",
            expect.any(Error),
          ),
        );
      } finally {
        consoleError.mockRestore();
      }
    });

    it("shows that monitors could not be fetched while still loading mappings", async () => {
      const consoleError = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});
      try {
        getConfig.mockResolvedValue({ data: kumaEnabledConfig });
        mockKumaGets({ mappings, containers });
        const otherGets = api.get.getMockImplementation();
        api.get.mockImplementation((url) =>
          url === "/uptime-kuma/monitors"
            ? Promise.reject(new Error("Request failed with status code 502"))
            : otherGets(url),
        );

        render(<ConfigPage />);

        expect(
          await screen.findByText("could not be fetched"),
        ).toBeInTheDocument();
        const summary = screen.getByText("Monitors:").parentElement;
        await waitFor(() =>
          expect(summary).toHaveTextContent(
            "Monitors: could not be fetched | Mappings: 1",
          ),
        );
        expect(await screen.findByText("web-app")).toBeInTheDocument();
      } finally {
        consoleError.mockRestore();
      }
    });

    it("clears old monitors when a reload fails and restores them when it recovers", async () => {
      const user = userEvent.setup();
      const consoleError = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});
      try {
        getConfig.mockResolvedValue({ data: kumaEnabledConfig });
        updateMonitorConfig.mockResolvedValue({});
        mockKumaGets({ monitors, mappings, containers });
        const workingGets = api.get.getMockImplementation();

        render(<ConfigPage />);
        const listTitle = "Available Uptime-Kuma Monitors";
        expect(await screen.findByText(listTitle)).toBeInTheDocument();

        // Saving settings reloads the Uptime Kuma data.
        const save = screen.getByRole("button", {
          name: /save monitor settings/i,
        });
        api.get.mockImplementation((url) =>
          url === "/uptime-kuma/monitors"
            ? Promise.reject(new Error("Request failed with status code 502"))
            : workingGets(url),
        );
        await user.click(save);

        expect(
          await screen.findByText("could not be fetched"),
        ).toBeInTheDocument();
        expect(screen.queryByText(listTitle)).not.toBeInTheDocument();

        api.get.mockImplementation(workingGets);
        await user.click(
          screen.getByRole("button", { name: /save monitor settings/i }),
        );

        expect(await screen.findByText(listTitle)).toBeInTheDocument();
        expect(
          screen.queryByText("could not be fetched"),
        ).not.toBeInTheDocument();
      } finally {
        consoleError.mockRestore();
      }
    });

    it.each([
      ["failure", (request) => request.reject(new Error("stale failure"))],
      ["success", (request) => request.resolve({ data: { monitors: [] } })],
    ])(
      "ignores a %s from a monitor load that a newer one has replaced",
      async (_outcome, settleOlderRequest) => {
        const user = userEvent.setup();
        getConfig.mockResolvedValue({ data: kumaEnabledConfig });
        updateMonitorConfig.mockResolvedValue({});
        mockKumaGets({ monitors, mappings, containers });
        const workingGets = api.get.getMockImplementation();
        const olderRequest = {};
        const olderResponse = new Promise((resolve, reject) => {
          Object.assign(olderRequest, { resolve, reject });
        });
        let monitorRequests = 0;
        api.get.mockImplementation((url) =>
          url === "/uptime-kuma/monitors" && ++monitorRequests === 1
            ? olderResponse
            : workingGets(url),
        );

        render(<ConfigPage />);
        // Saving settings starts a second load while the first is still pending.
        await user.click(
          await screen.findByRole("button", {
            name: /save monitor settings/i,
          }),
        );
        const listTitle = "Available Uptime-Kuma Monitors";
        expect(await screen.findByText(listTitle)).toBeInTheDocument();

        await act(async () => settleOlderRequest(olderRequest));

        expect(screen.getByText(listTitle)).toBeInTheDocument();
        expect(
          screen.queryByText("could not be fetched"),
        ).not.toBeInTheDocument();
      },
    );

    it("renders the Uptime Kuma section when its endpoints return empty payloads", async () => {
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      api.get.mockImplementation((url) => {
        if (url === "/uptime-kuma/monitors")
          return Promise.resolve({ data: {} });
        if (url === "/uptime-kuma/mappings")
          return Promise.resolve({ data: {} });
        if (url === "/containers") return Promise.resolve({ data: null });
        return Promise.reject(new Error(`Unexpected GET ${url}`));
      });

      render(<ConfigPage />);

      await waitFor(() => expect(api.get).toHaveBeenCalledTimes(3));
      await act(async () => {});

      expect(screen.getByText(/uptime-kuma integration/i)).toBeInTheDocument();
      expect(screen.getByText("Active")).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: /disable integration/i }),
      ).toBeInTheDocument();
    });

    it("shows a failure message when the initial configuration request rejects", async () => {
      getConfig.mockRejectedValue(new Error("network down"));

      render(<ConfigPage />);

      expect(
        await screen.findByText(/failed to load configuration/i),
      ).toBeInTheDocument();
    });

    it("shows a failure message when there is no configuration to display", async () => {
      getConfig.mockResolvedValue({ data: null });

      render(<ConfigPage />);

      expect(
        await screen.findByText(/failed to load configuration/i),
      ).toBeInTheDocument();
    });

    it("shows a failure message instead of crashing when the configuration is missing required sections", async () => {
      getConfig.mockResolvedValue({ data: {} });

      render(<ConfigPage />);

      expect(
        await screen.findByText(/failed to load configuration/i),
      ).toBeInTheDocument();
      expect(screen.queryByText("Monitor Settings")).not.toBeInTheDocument();
    });

    it.each(["monitor", "restart", "observability"])(
      "shows a failure message when the configuration has no %s section",
      async (missingSection) => {
        const partialConfig = { ...config };
        delete partialConfig[missingSection];
        getConfig.mockResolvedValue({ data: partialConfig });

        render(<ConfigPage />);

        expect(
          await screen.findByText(/failed to load configuration/i),
        ).toBeInTheDocument();
        expect(screen.queryByText("Monitor Settings")).not.toBeInTheDocument();
      },
    );
  });

  describe("malformed values inside present sections", () => {
    const withValue = (section, field, value) => ({
      ...config,
      [section]: { ...config[section], [field]: value },
    });

    it.each([
      ["monitor", "interval_seconds", "30"],
      ["restart", "max_restarts", undefined],
      ["observability", "log_level", 5],
    ])(
      "shows a failure message when %s.%s is %j",
      async (section, field, value) => {
        getConfig.mockResolvedValue({
          data: withValue(section, field, value),
        });

        render(<ConfigPage />);

        expect(
          await screen.findByText(/failed to load configuration/i),
        ).toBeInTheDocument();
        expect(screen.queryByText("Monitor Settings")).not.toBeInTheDocument();
      },
    );

    it.each([
      ["a missing backoff object", withValue("restart", "backoff", undefined)],
      [
        "a non-numeric backoff multiplier",
        withValue("restart", "backoff", {
          ...config.restart.backoff,
          multiplier: "2",
        }),
      ],
      ["a non-object section", { ...config, monitor: "oops" }],
      ["an array section", { ...config, restart: [] }],
      ["a null response body", null],
    ])("shows a failure message for %s", async (_label, data) => {
      getConfig.mockResolvedValue({ data });

      render(<ConfigPage />);

      expect(
        await screen.findByText(/failed to load configuration/i),
      ).toBeInTheDocument();
    });

    it.each([null, 300])(
      "still loads when backoff max_seconds is %j",
      async (maxSeconds) => {
        getConfig.mockResolvedValue({
          data: withValue("restart", "backoff", {
            ...config.restart.backoff,
            max_seconds: maxSeconds,
          }),
        });

        render(<ConfigPage />);

        expect(await screen.findByText("Monitor Settings")).toBeInTheDocument();
      },
    );

    it("shows a failure message when backoff max_seconds is not a number", async () => {
      getConfig.mockResolvedValue({
        data: withValue("restart", "backoff", {
          ...config.restart.backoff,
          max_seconds: "300",
        }),
      });

      render(<ConfigPage />);

      expect(
        await screen.findByText(/failed to load configuration/i),
      ).toBeInTheDocument();
    });
  });

  describe("editing settings before saving", () => {
    it("saves the edited monitor interval", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      updateMonitorConfig.mockResolvedValue({});

      render(<ConfigPage />);
      await screen.findByText("Monitor Settings");

      const interval = screen.getAllByRole("spinbutton")[0];
      fireEvent.change(interval, { target: { value: "45" } });
      await user.click(
        screen.getByRole("button", { name: /save monitor settings/i }),
      );

      await waitForCalled(updateMonitorConfig, {
        ...config.monitor,
        interval_seconds: 45,
      });
    });

    it("saves the edited restart mode", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      updateRestartConfig.mockResolvedValue({});

      render(<ConfigPage />);
      await screen.findByText("Restart Policy");

      await user.selectOptions(screen.getAllByRole("combobox")[0], "health");
      await user.click(
        screen.getByRole("button", { name: /save restart policy/i }),
      );

      await waitForCalled(updateRestartConfig, {
        ...config.restart,
        mode: "health",
      });
    });

    it("saves the edited observability settings", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      updateObservabilityConfig.mockResolvedValue({});

      render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      await user.selectOptions(screen.getAllByRole("combobox")[1], "DEBUG");
      await user.click(
        screen
          .getByText(/enable prometheus metrics/i)
          .closest(".form-check")
          .querySelector("input"),
      );
      await user.click(
        screen.getByRole("button", { name: /save observability settings/i }),
      );

      await waitForCalled(updateObservabilityConfig, {
        ...config.observability,
        log_level: "DEBUG",
        prometheus_enabled: true,
      });
    });

    it("uses the edited Uptime Kuma server URL when testing the connection", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockResolvedValue({ data: { success: true, monitor_count: 1 } });

      render(<ConfigPage />);
      const url = await screen.findByPlaceholderText("http://localhost:3001");

      await user.clear(url);
      await user.type(url, "http://other.local");
      await user.click(
        screen.getByRole("button", { name: /test connection/i }),
      );

      await waitFor(() =>
        expect(api.post).toHaveBeenCalledWith(
          "/uptime-kuma/test-connection",
          expect.objectContaining({ server_url: "http://other.local" }),
        ),
      );
    });
  });

  describe("monitor settings", () => {
    it("shows an alert when saving monitor settings fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      updateMonitorConfig.mockRejectedValue(new Error("boom"));

      render(<ConfigPage />);
      await screen.findByText("Monitor Settings");

      await user.click(
        screen.getByRole("button", { name: /save monitor settings/i }),
      );

      expect(
        await screen.findByText(/failed to update monitor configuration/i),
      ).toBeInTheDocument();
    });
  });

  describe("restart policy", () => {
    it("shows an alert when saving the restart policy fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      updateRestartConfig.mockRejectedValue(new Error("boom"));

      render(<ConfigPage />);
      await screen.findByText("Restart Policy");

      await user.click(
        screen.getByRole("button", { name: /save restart policy/i }),
      );

      expect(
        await screen.findByText(/failed to update restart policy/i),
      ).toBeInTheDocument();
      expect(updateRestartConfig).toHaveBeenCalledWith(config.restart);
    });
  });

  describe("observability settings", () => {
    it("shows a success alert and refreshes the configuration when saving succeeds", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      updateObservabilityConfig.mockResolvedValue({});

      render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      await user.click(
        screen.getByRole("button", { name: /save observability settings/i }),
      );

      expect(
        await screen.findByText(
          /settings saved successfully! log level changed to info/i,
        ),
      ).toBeInTheDocument();
      await waitForCalledTimes(getConfig, 2);
    });

    it("shows an alert when saving observability settings fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      updateObservabilityConfig.mockRejectedValue(new Error("boom"));

      render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      await user.click(
        screen.getByRole("button", { name: /save observability settings/i }),
      );

      expect(
        await screen.findByText(
          /failed to update observability settings\. please try again\./i,
        ),
      ).toBeInTheDocument();
    });
  });

  describe("configuration export", () => {
    beforeEach(() => {
      window.URL.createObjectURL = vi.fn(() => "blob:mock-url");
      window.URL.revokeObjectURL = vi.fn();
    });

    it("downloads the exported config and shows a success alert", async () => {
      const user = userEvent.setup();
      const exported = { monitor: { interval_seconds: 99 } };
      getConfig.mockResolvedValue({ data: config });
      exportConfig.mockResolvedValue({ data: exported });
      let download;
      const click = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(function () {
          download = { href: this.href, name: this.download };
        });

      render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      await user.click(
        screen.getByRole("button", { name: /export configuration/i }),
      );

      expect(
        await screen.findByText(/configuration exported successfully/i),
      ).toBeInTheDocument();
      expect(download.href).toBe("blob:mock-url");
      expect(download.name).toMatch(
        /^autoheal-config-\d{4}-\d{2}-\d{2}\.json$/,
      );
      const blob = window.URL.createObjectURL.mock.calls[0][0];
      expect(JSON.parse(await blob.text())).toEqual(exported);
      click.mockRestore();
    });

    it("shows an alert when export fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      exportConfig.mockRejectedValue(new Error("boom"));

      render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      await user.click(
        screen.getByRole("button", { name: /export configuration/i }),
      );

      expect(
        await screen.findByText(/failed to export configuration/i),
      ).toBeInTheDocument();
    });
  });

  describe("configuration import", () => {
    const importFile = new File(["{}"], "config.json", {
      type: "application/json",
    });

    it("imports the chosen file, refreshes the configuration and resets the input", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      importConfig.mockResolvedValue({});

      const { container } = render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      const fileInput = container.querySelector("#importFile");
      await user.upload(fileInput, importFile);

      expect(
        await screen.findByText(/configuration imported successfully/i),
      ).toBeInTheDocument();
      await waitForCalledTimes(getConfig, 2);
      expect(importConfig).toHaveBeenCalledWith(importFile);
      // Reset, so that choosing the same file again imports it again
      expect(fileInput.value).toBe("");
    });

    it("shows an alert when import fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: config });
      importConfig.mockRejectedValue(new Error("boom"));

      const { container } = render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      const fileInput = container.querySelector("#importFile");
      await user.upload(fileInput, importFile);

      expect(
        await screen.findByText(/failed to import configuration/i),
      ).toBeInTheDocument();
    });
  });

  describe("uptime kuma connection test", () => {
    it("shows a success alert when the connection test succeeds", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockResolvedValue({ data: { success: true, monitor_count: 5 } });

      render(<ConfigPage />);
      await screen.findByRole("button", { name: /test connection/i });

      await user.click(
        screen.getByRole("button", { name: /test connection/i }),
      );

      expect(
        await screen.findByText(/connection successful! found 5 monitors\./i),
      ).toBeInTheDocument();
      expect(api.post).toHaveBeenCalledWith(
        "/uptime-kuma/test-connection",
        expect.objectContaining({
          server_url: "http://kuma.local",
          api_token: "tok123",
        }),
      );
    });

    it("shows the server-reported message when the connection is rejected", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockResolvedValue({
        data: { success: false, message: "Invalid API key" },
      });

      render(<ConfigPage />);
      await screen.findByRole("button", { name: /test connection/i });

      await user.click(
        screen.getByRole("button", { name: /test connection/i }),
      );

      expect(await screen.findByText(/invalid api key/i)).toBeInTheDocument();
    });

    it("shows an alert when the connection test request errors", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockRejectedValue(new Error("Network Error"));

      render(<ConfigPage />);
      await screen.findByRole("button", { name: /test connection/i });

      await user.click(
        screen.getByRole("button", { name: /test connection/i }),
      );

      expect(
        await screen.findByText(/connection failed: network error/i),
      ).toBeInTheDocument();
    });

    it("shows the server's detail when the connection test is rejected", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockRejectedValue({
        message: "Request failed with status code 422",
        response: { data: { detail: "uptime_kuma.api_token: enter it again" } },
      });

      render(<ConfigPage />);
      await user.click(
        await screen.findByRole("button", { name: /test connection/i }),
      );

      expect(
        await screen.findByText(
          "Connection failed: uptime_kuma.api_token: enter it again",
        ),
      ).toBeInTheDocument();
    });

    it("falls back to the request error when the detail is not text", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockRejectedValue({
        message: "Request failed with status code 422",
        response: { data: { detail: [{ loc: ["body"], msg: "x" }] } },
      });

      render(<ConfigPage />);
      await user.click(
        await screen.findByRole("button", { name: /test connection/i }),
      );

      expect(
        await screen.findByText(
          "Connection failed: Request failed with status code 422",
        ),
      ).toBeInTheDocument();
    });
  });

  describe("uptime kuma enable", () => {
    it("shows a success alert and refreshes the configuration when enabling succeeds", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockImplementation((url) => {
        if (url === "/uptime-kuma/test-connection") {
          return Promise.resolve({ data: { success: true, monitor_count: 2 } });
        }
        if (url === "/uptime-kuma/enable") {
          return Promise.resolve({
            data: { success: true, monitors, auto_mappings: mappings },
          });
        }
        return Promise.reject(new Error(`Unexpected POST ${url}`));
      });

      render(<ConfigPage />);
      await screen.findByRole("button", { name: /test connection/i });
      await user.click(
        screen.getByRole("button", { name: /test connection/i }),
      );
      await screen.findByRole("button", { name: /enable integration/i });

      await user.click(
        screen.getByRole("button", { name: /enable integration/i }),
      );

      expect(
        await screen.findByText(
          /integration enabled! 1 auto-mappings created\./i,
        ),
      ).toBeInTheDocument();
      await waitForCalledTimes(getConfig, 2);
    });

    it("shows an alert when enabling the integration fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockImplementation((url) => {
        if (url === "/uptime-kuma/test-connection") {
          return Promise.resolve({ data: { success: true, monitor_count: 2 } });
        }
        if (url === "/uptime-kuma/enable") {
          return Promise.reject(new Error("Server error"));
        }
        return Promise.reject(new Error(`Unexpected POST ${url}`));
      });

      render(<ConfigPage />);
      await screen.findByRole("button", { name: /test connection/i });
      await user.click(
        screen.getByRole("button", { name: /test connection/i }),
      );
      await screen.findByRole("button", { name: /enable integration/i });

      await user.click(
        screen.getByRole("button", { name: /enable integration/i }),
      );

      expect(
        await screen.findByText(/failed to enable integration: server error/i),
      ).toBeInTheDocument();
    });

    it("shows the server's detail when enabling is rejected with an error", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockImplementation((url) => {
        if (url === "/uptime-kuma/test-connection") {
          return Promise.resolve({ data: { success: true, monitor_count: 2 } });
        }
        if (url === "/uptime-kuma/enable") {
          return Promise.reject({
            message: "Request failed with status code 422",
            response: { data: { detail: "uptime_kuma.api_token: enter it" } },
          });
        }
        return Promise.reject(new Error(`Unexpected POST ${url}`));
      });

      render(<ConfigPage />);
      await user.click(
        await screen.findByRole("button", { name: /test connection/i }),
      );
      await user.click(
        await screen.findByRole("button", { name: /enable integration/i }),
      );

      expect(
        await screen.findByText(
          "Failed to enable integration: uptime_kuma.api_token: enter it",
        ),
      ).toBeInTheDocument();
    });
  });

  describe("uptime kuma disable", () => {
    it("cancelling the confirmation modal does not disable the integration", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings, containers });

      render(<ConfigPage />);
      await screen.findByText("Active");

      await user.click(
        screen.getByRole("button", { name: /disable integration/i }),
      );
      const dialog = await screen.findByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: /cancel/i }));

      await waitFor(() => {
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      });
      expect(api.post).not.toHaveBeenCalledWith("/uptime-kuma/disable");
    });

    it("shows a success alert and refreshes the configuration when disabling succeeds", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings, containers });
      api.post.mockResolvedValue({});

      render(<ConfigPage />);
      await screen.findByText("Active");

      await user.click(
        screen.getByRole("button", { name: /disable integration/i }),
      );
      const dialog = await screen.findByRole("dialog");
      await user.click(
        within(dialog).getByRole("button", { name: /disable integration/i }),
      );

      expect(
        await screen.findByText(/integration disabled successfully/i),
      ).toBeInTheDocument();
      expect(api.post).toHaveBeenCalledWith("/uptime-kuma/disable");
      await waitForCalledTimes(getConfig, 2);
    });

    it("shows an alert when disabling the integration fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings, containers });
      api.post.mockRejectedValue(new Error("Server error"));

      render(<ConfigPage />);
      await screen.findByText("Active");

      await user.click(
        screen.getByRole("button", { name: /disable integration/i }),
      );
      const dialog = await screen.findByRole("dialog");
      await user.click(
        within(dialog).getByRole("button", { name: /disable integration/i }),
      );

      expect(
        await screen.findByText(/failed to disable integration: server error/i),
      ).toBeInTheDocument();
    });
  });

  describe("uptime kuma mappings", () => {
    it("adds a mapping and refreshes the Uptime Kuma data on success", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings: [], containers });
      api.post.mockResolvedValue({});

      render(<ConfigPage />);
      await screen.findByText("Active");

      const mappingsCard = screen
        .getByText("Container-Monitor Mappings")
        .closest(".card");
      const [containerSelect, monitorSelect] =
        within(mappingsCard).getAllByRole("combobox");
      await user.selectOptions(containerSelect, "d0c4e7aa9912");
      await user.selectOptions(monitorSelect, "web-monitor");
      await user.click(
        within(mappingsCard).getByRole("button", { name: /^add$/i }),
      );

      expect(
        await screen.findByText(/mapping added successfully!/i),
      ).toBeInTheDocument();
      expect(api.post).toHaveBeenCalledWith("/uptime-kuma/mappings", {
        container_id: "d0c4e7aa9912",
        monitor_friendly_name: "web-monitor",
      });
    });

    it("shows an alert when adding a mapping fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings: [], containers });
      api.post.mockRejectedValue(new Error("Server error"));

      render(<ConfigPage />);
      await screen.findByText("Active");

      const mappingsCard = screen
        .getByText("Container-Monitor Mappings")
        .closest(".card");
      const [containerSelect, monitorSelect] =
        within(mappingsCard).getAllByRole("combobox");
      await user.selectOptions(containerSelect, "d0c4e7aa9912");
      await user.selectOptions(monitorSelect, "web-monitor");
      await user.click(
        within(mappingsCard).getByRole("button", { name: /^add$/i }),
      );

      expect(
        await screen.findByText(/failed to add mapping: server error/i),
      ).toBeInTheDocument();
    });

    it("cancelling the delete confirmation modal keeps the mapping", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings, containers });

      render(<ConfigPage />);
      await screen.findByText("Active");

      await user.click(screen.getByRole("button", { name: /^delete$/i }));
      const dialog = await screen.findByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: /cancel/i }));

      await waitFor(() => {
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      });
      expect(api.delete).not.toHaveBeenCalled();
    });

    it("deletes a mapping and refreshes the Uptime Kuma data on success", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings, containers });
      api.delete.mockResolvedValue({});

      render(<ConfigPage />);
      await screen.findByText("Active");

      await user.click(screen.getByRole("button", { name: /^delete$/i }));
      const dialog = await screen.findByRole("dialog");
      await user.click(
        within(dialog).getByRole("button", { name: /delete mapping/i }),
      );

      expect(await screen.findByText(/mapping deleted!/i)).toBeInTheDocument();
      expect(api.delete).toHaveBeenCalledWith(
        "/uptime-kuma/mappings/proj_web-app",
      );
    });

    it("shows an alert when deleting a mapping fails", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaEnabledConfig });
      mockKumaGets({ monitors, mappings, containers });
      api.delete.mockRejectedValue(new Error("Server error"));

      render(<ConfigPage />);
      await screen.findByText("Active");

      await user.click(screen.getByRole("button", { name: /^delete$/i }));
      const dialog = await screen.findByRole("dialog");
      await user.click(
        within(dialog).getByRole("button", { name: /delete mapping/i }),
      );

      expect(
        await screen.findByText(/failed to delete mapping: server error/i),
      ).toBeInTheDocument();
    });
  });

  describe("restart policy validation", () => {
    it("shows a validation modal instead of saving, and closes it again", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({
        data: {
          ...config,
          restart: { ...config.restart, max_restarts_window_seconds: 5 },
        },
      });

      render(<ConfigPage />);
      await screen.findByText("Monitor Settings");

      await user.click(
        screen.getByRole("button", { name: /save restart policy/i }),
      );

      expect(
        await screen.findByText(/invalid restart policy configuration/i),
      ).toBeInTheDocument();
      expect(updateRestartConfig).not.toHaveBeenCalled();

      await user.click(
        screen.getByRole("button", { name: /close and adjust settings/i }),
      );

      await waitFor(() =>
        expect(
          screen.queryByText(/invalid restart policy configuration/i),
        ).not.toBeInTheDocument(),
      );
    });
  });

  describe("edge cases", () => {
    it("ignores an import change event that carries no file", async () => {
      getConfig.mockResolvedValue({ data: config });

      const { container } = render(<ConfigPage />);
      await screen.findByText(/configuration export\/import/i);

      fireEvent.change(container.querySelector("#importFile"), {
        target: { files: [] },
      });

      expect(importConfig).not.toHaveBeenCalled();
    });

    it("shows the server-reported message when enabling is rejected", async () => {
      const user = userEvent.setup();
      getConfig.mockResolvedValue({ data: kumaReadyConfig });
      api.post.mockImplementation((url) => {
        if (url === "/uptime-kuma/test-connection") {
          return Promise.resolve({ data: { success: true, monitor_count: 2 } });
        }
        if (url === "/uptime-kuma/enable") {
          return Promise.resolve({
            data: { success: false, message: "Kuma refused" },
          });
        }
        return Promise.reject(new Error(`Unexpected POST ${url}`));
      });

      render(<ConfigPage />);
      await user.click(
        await screen.findByRole("button", { name: /test connection/i }),
      );
      await user.click(
        await screen.findByRole("button", { name: /enable integration/i }),
      );

      expect(await screen.findByText("Kuma refused")).toBeInTheDocument();
    });

    it.each([
      [
        "a container whose docker id differs from its stable id",
        [{ id: "d0c4e7aa9912", stable_id: "proj_web-app", name: "web-app" }],
        "web-app",
      ],
      ["an unknown container", [], "proj_web-app"],
    ])(
      "names the mapped container in the delete confirmation for %s",
      async (_label, knownContainers, expectedName) => {
        const user = userEvent.setup();
        getConfig.mockResolvedValue({ data: kumaEnabledConfig });
        mockKumaGets({ monitors, mappings, containers: knownContainers });

        render(<ConfigPage />);
        await screen.findByText("Active");

        await user.click(screen.getByRole("button", { name: /^delete$/i }));
        const dialog = await screen.findByRole("dialog");

        expect(within(dialog).getByText(expectedName)).toBeInTheDocument();
      },
    );
  });
});

// Small helpers kept local to this file: waitFor wrappers scoped to a specific
// mock call/call-count instead of arbitrary timing-based waits.
async function waitForCalled(mockFn, ...args) {
  await waitFor(() => expect(mockFn).toHaveBeenCalledWith(...args));
}

async function waitForCalledTimes(mockFn, times) {
  await waitFor(() => expect(mockFn).toHaveBeenCalledTimes(times));
}
