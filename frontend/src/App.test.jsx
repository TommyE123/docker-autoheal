import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";

import { renderWithQueryClient } from "./test/renderWithQueryClient";

vi.mock("./services/api", () => ({
  getSystemStatus: vi.fn(),
  enableMaintenanceMode: vi.fn(),
  disableMaintenanceMode: vi.fn(),
  getContainers: vi.fn().mockResolvedValue({ data: [] }),
  updateContainerSelection: vi.fn(),
  restartContainer: vi.fn(),
  unquarantineContainer: vi.fn(),
  getQuarantine: vi.fn().mockResolvedValue({ data: [] }),
  releaseQuarantineEntry: vi.fn(),
  getContainerDetails: vi.fn(),
}));

import {
  getSystemStatus,
  enableMaintenanceMode,
  disableMaintenanceMode,
} from "./services/api";
import App from "./App";

const activeStatus = {
  total_containers: 2,
  monitored_containers: 1,
  quarantined_containers: 0,
  monitoring_active: true,
  docker_connected: true,
  maintenance_mode: false,
};

beforeEach(() => {
  vi.clearAllMocks();
});

// TanStack Query reads document.visibilityState and listens for
// visibilitychange bubbling up to window.
const setTabVisibility = (state) => {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
  document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
};
const showTab = () => act(() => setTabVisibility("visible"));
const hideTab = () => act(() => setTabVisibility("hidden"));

describe("App", () => {
  it("redirects the root route to /containers and renders the Dashboard once status loads", async () => {
    getSystemStatus.mockResolvedValue({
      data: {
        total_containers: 2,
        monitored_containers: 1,
        quarantined_containers: 0,
        monitoring_active: true,
        docker_connected: true,
        maintenance_mode: false,
      },
    });

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/"]}>
        <App />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Dashboard")).toBeInTheDocument();
    expect(screen.getByText("Docker Autoheal")).toBeInTheDocument();
  });

  it("shows the maintenance modal when the backend reports maintenance mode active", async () => {
    getSystemStatus.mockResolvedValue({
      data: {
        total_containers: 2,
        monitored_containers: 1,
        quarantined_containers: 0,
        monitoring_active: true,
        docker_connected: true,
        maintenance_mode: true,
        maintenance_start_time: new Date().toISOString(),
      },
    });

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText("Maintenance Mode Active"),
    ).toBeInTheDocument();
  });
});

describe("App error, toast and refresh handling", () => {
  let consoleError;

  beforeEach(() => {
    consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
  });

  afterEach(() => {
    consoleError.mockRestore();
    vi.restoreAllMocks();
  });

  it("logs the failure and renders no dashboard when the status request fails", async () => {
    getSystemStatus.mockRejectedValue(new Error("Network Error"));

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );

    await waitFor(() =>
      expect(consoleError).toHaveBeenCalledWith(
        "Failed to fetch system status:",
        expect.any(Error),
      ),
    );
    await act(async () => {});
    expect(screen.queryByText("Dashboard")).not.toBeInTheDocument();
  });

  it("recovers from a failed status request on the next refresh", async () => {
    getSystemStatus
      .mockRejectedValueOnce(new Error("Network Error"))
      .mockResolvedValue({ data: activeStatus });

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );

    await waitFor(() =>
      expect(consoleError).toHaveBeenCalledWith(
        "Failed to fetch system status:",
        expect.any(Error),
      ),
    );
    await act(async () => {});
    expect(screen.queryByText("Dashboard")).not.toBeInTheDocument();

    showTab();

    expect(await screen.findByText("Dashboard")).toBeInTheDocument();
    expect(getSystemStatus).toHaveBeenCalledTimes(2);
  });

  it("shows an error toast when enabling maintenance mode fails, and closes it", async () => {
    getSystemStatus.mockResolvedValue({ data: activeStatus });
    enableMaintenanceMode.mockRejectedValue(new Error("500"));
    const user = userEvent.setup();

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );

    await user.click(
      await screen.findByRole("button", { name: /Enter Maintenance Mode/ }),
    );

    const message = "Failed to toggle maintenance mode. Please try again.";
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(consoleError).toHaveBeenCalledWith(
      "Failed to toggle maintenance mode:",
      expect.any(Error),
    );

    await user.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(screen.queryByText(message)).not.toBeInTheDocument(),
    );
  });

  it("enables maintenance mode and shows the modal when the enter button is pressed", async () => {
    getSystemStatus
      .mockResolvedValueOnce({ data: activeStatus })
      .mockResolvedValue({
        data: {
          ...activeStatus,
          maintenance_mode: true,
          maintenance_start_time: new Date().toISOString(),
        },
      });
    enableMaintenanceMode.mockResolvedValue({});
    const user = userEvent.setup();

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );

    await user.click(
      await screen.findByRole("button", { name: /Enter Maintenance Mode/ }),
    );

    expect(enableMaintenanceMode).toHaveBeenCalledTimes(1);
    expect(disableMaintenanceMode).not.toHaveBeenCalled();
    expect(
      await screen.findByText("Maintenance Mode Active"),
    ).toBeInTheDocument();
  });

  it("disables maintenance mode and closes the modal when its exit button is pressed", async () => {
    const maintenanceStatus = {
      data: {
        ...activeStatus,
        maintenance_mode: true,
        maintenance_start_time: new Date().toISOString(),
      },
    };
    getSystemStatus
      .mockResolvedValueOnce(maintenanceStatus)
      .mockResolvedValue({ data: activeStatus });
    disableMaintenanceMode.mockResolvedValue({});
    const user = userEvent.setup();

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );

    await user.click(
      await screen.findByRole("button", { name: /Exit Maintenance Mode/ }),
    );

    expect(disableMaintenanceMode).toHaveBeenCalledTimes(1);
    expect(enableMaintenanceMode).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(
        screen.queryByText("Maintenance Mode Active"),
      ).not.toBeInTheDocument(),
    );
  });

  it("refreshes status when the tab becomes visible, but not when it is hidden", async () => {
    getSystemStatus.mockResolvedValue({ data: activeStatus });

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );
    await screen.findByText("Dashboard");

    const callsBefore = getSystemStatus.mock.calls.length;

    hideTab();
    await act(async () => {});
    expect(getSystemStatus).toHaveBeenCalledTimes(callsBefore);

    showTab();
    await waitFor(() =>
      expect(getSystemStatus).toHaveBeenCalledTimes(callsBefore + 1),
    );
  });

  it("polls every 5 seconds, stops while the tab is hidden and closes the modal when maintenance ends", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getSystemStatus
        .mockResolvedValueOnce({
          data: {
            ...activeStatus,
            maintenance_mode: true,
            maintenance_start_time: new Date().toISOString(),
          },
        })
        .mockResolvedValue({ data: activeStatus });

      renderWithQueryClient(
        <MemoryRouter initialEntries={["/containers"]}>
          <App />
        </MemoryRouter>,
      );
      expect(
        await screen.findByText("Maintenance Mode Active"),
      ).toBeInTheDocument();
      expect(getSystemStatus).toHaveBeenCalledTimes(1);

      // The next poll reports maintenance over, so the modal follows it
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      expect(getSystemStatus).toHaveBeenCalledTimes(2);
      await waitFor(() =>
        expect(
          screen.queryByText("Maintenance Mode Active"),
        ).not.toBeInTheDocument(),
      );

      hideTab();
      getSystemStatus.mockClear();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15000);
      });
      expect(getSystemStatus).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the last successful status when a background poll fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getSystemStatus
        .mockResolvedValueOnce({
          data: {
            ...activeStatus,
            maintenance_mode: true,
            maintenance_start_time: new Date().toISOString(),
          },
        })
        .mockRejectedValue(new Error("Network Error"));

      renderWithQueryClient(
        <MemoryRouter initialEntries={["/containers"]}>
          <App />
        </MemoryRouter>,
      );
      expect(
        await screen.findByText("Maintenance Mode Active"),
      ).toBeInTheDocument();

      // The next poll fails, but the last good status stays on screen
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      expect(getSystemStatus).toHaveBeenCalledTimes(2);
      await waitFor(() =>
        expect(consoleError).toHaveBeenCalledWith(
          "Failed to fetch system status:",
          expect.any(Error),
        ),
      );
      expect(screen.getByText("Maintenance Mode Active")).toBeInTheDocument();
      expect(screen.getByText("Service Status")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("refreshes status when the Dashboard refresh button is pressed", async () => {
    getSystemStatus.mockResolvedValue({ data: activeStatus });
    const user = userEvent.setup();

    renderWithQueryClient(
      <MemoryRouter initialEntries={["/containers"]}>
        <App />
      </MemoryRouter>,
    );
    await screen.findByText("Dashboard");
    getSystemStatus.mockClear();

    // The Containers page has its own Refresh button, so use the Dashboard's
    const card = screen.getByText("Service Status").closest(".card");
    await user.click(within(card).getByRole("button", { name: /refresh/i }));

    await waitFor(() => expect(getSystemStatus).toHaveBeenCalledTimes(1));
  });
});
