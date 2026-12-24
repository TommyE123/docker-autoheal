import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { screen, waitFor, within, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

vi.mock("../services/api", () => ({
  getContainers: vi.fn(),
  updateContainerSelection: vi.fn(),
  restartContainer: vi.fn(),
  unquarantineContainer: vi.fn(),
  getQuarantine: vi.fn(),
  releaseQuarantineEntry: vi.fn(),
  getContainerDetails: vi.fn(),
}));

import {
  getContainers,
  updateContainerSelection,
  restartContainer,
  unquarantineContainer,
  getQuarantine,
  releaseQuarantineEntry,
  getContainerDetails,
} from "../services/api";
import ContainersPage from "./ContainersPage";
import { renderWithQueryClient } from "../test/renderWithQueryClient";

const containers = [
  {
    id: "abc123",
    name: "web-app",
    image: "nginx:latest",
    status: "running",
    health: null,
    monitored: true,
    quarantined: false,
    restart_count: 0,
    uptime_kuma_status: null,
    uptime_kuma_monitor_name: null,
  },
];

beforeEach(() => {
  // Reset implementations too, so a persistent mockRejectedValue or a queued
  // "once" value from one test cannot reach the next
  vi.resetAllMocks();
  getQuarantine.mockResolvedValue({ data: [] });
});

afterEach(() => {
  // Restore spies such as document.visibilityState and console.error
  vi.restoreAllMocks();
});

describe("ContainersPage", () => {
  it('shows a "no containers" message when none are returned', async () => {
    getContainers.mockResolvedValue({ data: [] });

    renderWithQueryClient(<ContainersPage />);

    expect(await screen.findByText(/no containers found/i)).toBeInTheDocument();
  });

  it("lists fetched containers with their name and status", async () => {
    getContainers.mockResolvedValue({ data: containers });

    renderWithQueryClient(<ContainersPage />);

    expect(await screen.findByText("web-app")).toBeInTheDocument();
    expect(screen.getByText("running")).toBeInTheDocument();
  });

  it("restarts a container after confirming the restart action", async () => {
    const user = userEvent.setup();
    getContainers.mockResolvedValue({ data: containers });
    restartContainer.mockResolvedValue({});

    renderWithQueryClient(<ContainersPage />);

    await screen.findByText("web-app");

    await user.click(screen.getByRole("button", { name: "Restart web-app" }));
    await user.click(screen.getByRole("button", { name: /^confirm$/i }));

    await waitFor(() =>
      expect(restartContainer).toHaveBeenCalledWith("abc123"),
    );
  });

  describe("loading and refresh", () => {
    it("shows a loading indicator until the first fetch resolves", async () => {
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);

      expect(screen.getByText(/loading containers/i)).toBeInTheDocument();
      expect(await screen.findByText("web-app")).toBeInTheDocument();
      expect(screen.queryByText(/loading containers/i)).not.toBeInTheDocument();
    });

    it("shows an error alert when containers fail to load", async () => {
      getContainers.mockRejectedValue(new Error("boom"));

      renderWithQueryClient(<ContainersPage />);

      expect(
        await screen.findByText(/failed to load containers/i),
      ).toBeInTheDocument();
    });

    it("refetches containers when Refresh is clicked", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      getContainers.mockClear();

      await user.click(screen.getByRole("button", { name: /refresh/i }));

      await waitFor(() =>
        expect(getContainers).toHaveBeenCalledWith(true, expect.anything()),
      );
    });

    it("polls every 5 seconds and stops polling on unmount", async () => {
      vi.useFakeTimers();
      try {
        getContainers.mockResolvedValue({ data: containers });

        const { unmount } = renderWithQueryClient(<ContainersPage />);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
        });
        expect(getContainers).toHaveBeenCalledTimes(1);

        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });
        expect(getContainers).toHaveBeenCalledTimes(2);

        unmount();
        await vi.advanceTimersByTimeAsync(10000);
        expect(getContainers).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    });

    // TanStack Query reads document.visibilityState and listens for
    // visibilitychange bubbling up to window.
    const setTabVisibility = (state) => {
      vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
      document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
    };

    it("refetches when the tab becomes visible but not while hidden", async () => {
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      getContainers.mockClear();

      act(() => setTabVisibility("hidden"));
      await act(async () => {});
      expect(getContainers).not.toHaveBeenCalled();

      act(() => setTabVisibility("visible"));
      await waitFor(() => expect(getContainers).toHaveBeenCalledTimes(1));
    });

    it("does not poll while the tab is hidden", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        getContainers.mockResolvedValue({ data: containers });
        renderWithQueryClient(<ContainersPage />);
        await screen.findByText("web-app");

        act(() => setTabVisibility("hidden"));
        getContainers.mockClear();
        await act(async () => {
          await vi.advanceTimersByTimeAsync(15000);
        });
        expect(getContainers).not.toHaveBeenCalled();
      } finally {
        vi.useRealTimers();
      }
    });

    it("shows a dismissible alert when loading fails, then recovers", async () => {
      const user = userEvent.setup();
      vi.spyOn(console, "error").mockImplementation(() => {});
      getContainers.mockRejectedValueOnce(new Error("boom"));
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      expect(
        await screen.findByText("Failed to load containers"),
      ).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: /close alert/i }));
      expect(
        screen.queryByText("Failed to load containers"),
      ).not.toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: /refresh/i }));
      expect(await screen.findByText("web-app")).toBeInTheDocument();
    });

    it("shows a dismissed load-failure alert again after the next failed poll", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        vi.spyOn(console, "error").mockImplementation(() => {});
        getContainers.mockRejectedValue(new Error("boom"));

        renderWithQueryClient(<ContainersPage />);
        await screen.findByText("Failed to load containers");

        await user.click(screen.getByRole("button", { name: /close alert/i }));
        expect(
          screen.queryByText("Failed to load containers"),
        ).not.toBeInTheDocument();

        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });
        expect(
          await screen.findByText("Failed to load containers"),
        ).toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it("keeps the failure alert, not the spinner, while a poll retries after a failed first load", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        vi.spyOn(console, "error").mockImplementation(() => {});
        // The first load fails and every later request stays pending. With no
        // data ever loaded, TanStack Query reports the retry as pending again.
        let calls = 0;
        getContainers.mockImplementation(() => {
          calls += 1;
          return calls === 1
            ? Promise.reject(new Error("boom"))
            : new Promise(() => {});
        });

        renderWithQueryClient(<ContainersPage />);
        await screen.findByText("Failed to load containers");

        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });
        expect(calls).toBe(2);

        expect(
          screen.getByText("Failed to load containers"),
        ).toBeInTheDocument();
        expect(
          screen.queryByText(/loading containers/i),
        ).not.toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it("recovers from a failed first load once a retry succeeds", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        vi.spyOn(console, "error").mockImplementation(() => {});
        let calls = 0;
        getContainers.mockImplementation(() => {
          calls += 1;
          return calls === 1
            ? Promise.reject(new Error("boom"))
            : Promise.resolve({ data: containers });
        });

        renderWithQueryClient(<ContainersPage />);
        await screen.findByText("Failed to load containers");

        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });

        expect(await screen.findByText("web-app")).toBeInTheDocument();
        expect(
          screen.queryByText("Failed to load containers"),
        ).not.toBeInTheDocument();
        expect(
          screen.queryByText(/loading containers/i),
        ).not.toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it("keeps an outstanding load-failure alert when a success alert is dismissed", async () => {
      const user = userEvent.setup();
      vi.spyOn(console, "error").mockImplementation(() => {});
      updateContainerSelection.mockResolvedValue({});
      // Driven by mode rather than call order, so an extra request cannot
      // shift the sequence
      let mode = "ok";
      getContainers.mockImplementation(() => {
        if (mode === "fail") return Promise.reject(new Error("boom"));
        if (mode === "hang") return new Promise(() => {});
        return Promise.resolve({ data: containers });
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      // One failed refresh, then every later request stays pending so the
      // error state (and its timestamp) does not change again.
      mode = "fail";
      await user.click(screen.getByRole("button", { name: /refresh/i }));
      await screen.findByText("Failed to load containers");
      mode = "hang";

      await user.click(screen.getAllByRole("checkbox")[1]);
      await user.click(
        screen.getByRole("button", { name: /enable auto-heal/i }),
      );
      // The success alert takes the slot while the load failure waits behind it
      await screen.findByText(/enabled auto-heal for 1 container/i);

      await user.click(screen.getByRole("button", { name: /close alert/i }));

      expect(
        await screen.findByText("Failed to load containers"),
      ).toBeInTheDocument();
    });
  });

  describe("badges", () => {
    it.each([
      ["running", "success"],
      ["exited", "danger"],
      ["paused", "warning"],
      ["restarting", "info"],
      ["created", "secondary"],
    ])(
      "renders a %s status badge with the %s variant",
      async (status, variant) => {
        getContainers.mockResolvedValue({
          data: [{ ...containers[0], status }],
        });

        renderWithQueryClient(<ContainersPage />);

        expect(await screen.findByText(status)).toHaveClass(`bg-${variant}`);
      },
    );

    it.each([
      ["healthy", "success"],
      ["unhealthy", "danger"],
      ["starting", "warning"],
      ["other", "secondary"],
    ])("renders a %s health badge", async (status, variant) => {
      getContainers.mockResolvedValue({
        data: [{ ...containers[0], health: { status } }],
      });

      renderWithQueryClient(<ContainersPage />);

      expect(await screen.findByText(status)).toHaveClass(`bg-${variant}`);
    });

    it("shows N/A when a container has no health information", async () => {
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);

      expect(await screen.findByText("N/A")).toBeInTheDocument();
    });

    it.each([
      [0, "Down"],
      [1, "Up"],
      [2, "Pending"],
      [3, "Maintenance"],
      [5, "Disabled"],
      [99, "Unknown"],
    ])("maps Uptime Kuma status %s to %s", async (code, text) => {
      getContainers.mockResolvedValue({
        data: [
          {
            ...containers[0],
            uptime_kuma_status: code,
            uptime_kuma_monitor_name: "mon",
          },
        ],
      });

      renderWithQueryClient(<ContainersPage />);

      expect(await screen.findByText(text)).toHaveAttribute("title", "mon");
    });

    it("styles the Disabled Uptime Kuma badge like other disabled badges so it stays visible in dark mode", async () => {
      getContainers.mockResolvedValue({
        data: [
          {
            ...containers[0],
            uptime_kuma_status: 5,
            uptime_kuma_monitor_name: "mon",
          },
        ],
      });

      renderWithQueryClient(<ContainersPage />);

      const badge = await screen.findByText("Disabled");
      expect(badge).toHaveClass("bg-secondary");
      expect(badge).not.toHaveClass("bg-dark");
    });

    it("shows Not Mapped when there is no status and no monitor", async () => {
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);

      expect(await screen.findByText("Not Mapped")).toBeInTheDocument();
    });

    it("shows Unknown when a monitor is mapped but its status is unavailable", async () => {
      getContainers.mockResolvedValue({
        data: [
          {
            ...containers[0],
            uptime_kuma_status: null,
            uptime_kuma_monitor_name: "mon",
          },
        ],
      });

      renderWithQueryClient(<ContainersPage />);

      expect(await screen.findByText("Unknown")).toHaveAttribute(
        "title",
        "mon",
      );
    });

    it("shows Yes only for monitored containers", async () => {
      getContainers.mockResolvedValue({
        data: [
          containers[0],
          { ...containers[0], id: "u1", name: "unwatched", monitored: false },
        ],
      });

      renderWithQueryClient(<ContainersPage />);

      await screen.findByText("unwatched");
      expect(screen.getAllByText("Yes")).toHaveLength(1);
    });

    it("shows the Quarantined badge only for quarantined containers", async () => {
      getContainers.mockResolvedValue({
        data: [
          containers[0],
          {
            ...containers[0],
            id: "q1",
            name: "quarantined-app",
            quarantined: true,
          },
        ],
      });

      renderWithQueryClient(<ContainersPage />);

      await screen.findByText("quarantined-app");
      expect(screen.getAllByText("Quarantined")).toHaveLength(1);
    });
  });

  describe("selection and auto-heal", () => {
    const two = [containers[0], { ...containers[0], id: "def456", name: "db" }];

    it("names the select-all and container selection checkboxes", async () => {
      getContainers.mockResolvedValue({ data: two });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      expect(
        screen.getByRole("checkbox", { name: "Select all containers" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("checkbox", { name: "Select web-app" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("checkbox", { name: "Select db" }),
      ).toBeInTheDocument();
    });

    it("disables the auto-heal buttons until a container is selected", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: two });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      const enable = screen.getByRole("button", { name: /enable auto-heal/i });
      const disable = screen.getByRole("button", {
        name: /disable auto-heal/i,
      });
      expect(enable).toBeDisabled();
      expect(disable).toBeDisabled();

      const [, first] = screen.getAllByRole("checkbox");
      await user.click(first);
      expect(enable).toBeEnabled();
      expect(disable).toBeEnabled();

      await user.click(first);
      expect(enable).toBeDisabled();
    });

    it("selects and clears every container with the header checkbox", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: two });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      const [selectAll, ...rows] = screen.getAllByRole("checkbox");
      await user.click(rows[0]);
      expect(selectAll).not.toBeChecked();
      await user.click(selectAll);
      rows.forEach((box) => expect(box).toBeChecked());
      expect(selectAll).toBeChecked();

      await user.click(selectAll);
      rows.forEach((box) => expect(box).not.toBeChecked());
    });

    it("enables auto-heal for the selected containers and clears the selection", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: two });
      updateContainerSelection.mockResolvedValue({});

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      getContainers.mockClear();

      await user.click(screen.getAllByRole("checkbox")[0]);
      await user.click(
        screen.getByRole("button", { name: /enable auto-heal/i }),
      );

      await waitFor(() =>
        expect(updateContainerSelection).toHaveBeenCalledWith(
          ["abc123", "def456"],
          true,
        ),
      );
      // The list is refetched after the change
      await waitFor(() => expect(getContainers).toHaveBeenCalled());
      expect(
        await screen.findByText(/enabled auto-heal for 2 container/i),
      ).toBeInTheDocument();
      expect(screen.getAllByRole("checkbox")[0]).not.toBeChecked();
    });

    it("disables auto-heal for the selected containers", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: two });
      updateContainerSelection.mockResolvedValue({});

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      getContainers.mockClear();

      await user.click(
        screen.getByRole("checkbox", { name: "Select web-app" }),
      );
      await user.click(
        screen.getByRole("button", { name: /disable auto-heal/i }),
      );

      await waitFor(() =>
        expect(updateContainerSelection).toHaveBeenCalledWith(
          ["abc123"],
          false,
        ),
      );
      expect(
        await screen.findByText(/disabled auto-heal for 1 container/i),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("checkbox", { name: "Select web-app" }),
      ).not.toBeChecked();
      // Refetched without waiting for the next poll
      await waitFor(() => expect(getContainers).toHaveBeenCalled());
    });

    it.each([
      ["enable", /enable auto-heal/i, /failed to enable auto-heal/i],
      ["disable", /disable auto-heal/i, /failed to disable auto-heal/i],
    ])(
      "shows an error and keeps the selection when %s fails",
      async (_, button, message) => {
        const user = userEvent.setup();
        getContainers.mockResolvedValue({ data: two });
        updateContainerSelection.mockRejectedValue(new Error("nope"));

        renderWithQueryClient(<ContainersPage />);
        await screen.findByText("web-app");

        await user.click(screen.getAllByRole("checkbox")[1]);
        await user.click(screen.getByRole("button", { name: button }));

        expect(await screen.findByText(message)).toBeInTheDocument();
        expect(screen.getAllByRole("checkbox")[1]).toBeChecked();
      },
    );
  });

  describe("restart and unquarantine", () => {
    const quarantined = [{ ...containers[0], quarantined: true }];

    it("does not restart when the confirmation is cancelled", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      await user.click(screen.getByRole("button", { name: "Restart web-app" }));
      expect(
        screen.getByRole("dialog", { name: "Restart Container" }),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/restart container "web-app"/i),
      ).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: /^cancel$/i }));

      expect(restartContainer).not.toHaveBeenCalled();
      await waitFor(() =>
        expect(
          screen.queryByRole("button", { name: /^confirm$/i }),
        ).not.toBeInTheDocument(),
      );
    });

    it("closes the confirmation from its close button without restarting", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      await user.click(screen.getByRole("button", { name: "Restart web-app" }));
      const dialog = screen.getByRole("dialog", { name: "Restart Container" });
      await user.click(within(dialog).getByRole("button", { name: /close/i }));

      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
      expect(restartContainer).not.toHaveBeenCalled();
    });

    it("shows a success alert after a restart", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });
      restartContainer.mockResolvedValue({});

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      getContainers.mockClear();

      await user.click(screen.getByRole("button", { name: "Restart web-app" }));
      expect(
        screen.getByRole("dialog", { name: "Restart Container" }),
      ).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));

      expect(
        await screen.findByText(/container "web-app" restarted/i),
      ).toBeInTheDocument();
      // Refetched without waiting for the next poll
      await waitFor(() => expect(getContainers).toHaveBeenCalled());
    });

    it("shows an error alert when a restart fails", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });
      restartContainer.mockRejectedValue(new Error("nope"));

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      await user.click(screen.getByRole("button", { name: "Restart web-app" }));
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));

      expect(
        await screen.findByText(/failed to restart container/i),
      ).toBeInTheDocument();
    });

    it("only offers Unquarantine for quarantined containers", async () => {
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      expect(
        screen.queryByRole("button", { name: "Unquarantine web-app" }),
      ).not.toBeInTheDocument();
    });

    it("removes a container from quarantine after confirming", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: quarantined });
      unquarantineContainer.mockResolvedValue({});

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      getContainers.mockClear();

      await user.click(
        screen.getByRole("button", { name: "Unquarantine web-app" }),
      );
      expect(
        screen.getByRole("dialog", { name: "Remove from Quarantine" }),
      ).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));

      await waitFor(() =>
        expect(unquarantineContainer).toHaveBeenCalledWith("abc123"),
      );
      expect(
        await screen.findByText(/removed from quarantine/i),
      ).toBeInTheDocument();
      // Refetched without waiting for the next poll
      await waitFor(() => expect(getContainers).toHaveBeenCalled());
    });

    it("shows an error alert when unquarantining fails", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: quarantined });
      unquarantineContainer.mockRejectedValue(new Error("nope"));

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      await user.click(
        screen.getByRole("button", { name: "Unquarantine web-app" }),
      );
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));

      expect(
        await screen.findByText(/failed to unquarantine container/i),
      ).toBeInTheDocument();
    });

    it("does not open the details modal when action buttons are clicked", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      await user.click(screen.getByRole("button", { name: "Restart web-app" }));
      await user.click(screen.getAllByRole("checkbox")[1]);

      expect(getContainerDetails).not.toHaveBeenCalled();
    });
  });

  describe("quarantine entries with no container", () => {
    const orphanKey = "compose:stack:web#2";
    const entries = [
      { key: orphanKey, container_name: null },
      { key: "web-app", container_name: "web-app" },
    ];
    const heading = /quarantine entries with no container/i;

    const renderWithEntries = async () => {
      getContainers.mockResolvedValue({ data: containers });
      getQuarantine.mockResolvedValue({ data: entries });
      const rendered = renderWithQueryClient(<ContainersPage />);
      await screen.findByText(heading);
      return rendered;
    };

    const releaseOrphan = async (user) => {
      await user.click(
        screen.getByRole("button", { name: `Release ${orphanKey}` }),
      );
      expect(
        screen.getByRole("dialog", { name: "Release Quarantine Entry" }),
      ).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));
    };

    it("is hidden when every entry matches a container", async () => {
      getContainers.mockResolvedValue({ data: containers });
      getQuarantine.mockResolvedValue({
        data: [{ key: "web-app", container_name: "web-app" }],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      await waitFor(() => expect(getQuarantine).toHaveBeenCalled());

      expect(screen.queryByText(heading)).not.toBeInTheDocument();
    });

    it("warns when the entries cannot be checked, until a check succeeds", async () => {
      const warning = /could not check for quarantine entries/i;
      getContainers.mockResolvedValue({ data: containers });
      getQuarantine.mockRejectedValue(new Error("503"));

      const { queryClient } = renderWithQueryClient(<ContainersPage />);

      expect(await screen.findByText(warning)).toBeInTheDocument();
      expect(await screen.findByText("web-app")).toBeInTheDocument();

      // A retry with no data loaded is pending again; the warning must not flicker.
      let finishRetry;
      getQuarantine.mockReturnValue(
        new Promise((resolve) => {
          finishRetry = resolve;
        }),
      );
      const retry = queryClient.invalidateQueries({ queryKey: ["quarantine"] });
      await waitFor(() =>
        expect(queryClient.getQueryState(["quarantine"]).status).toBe(
          "pending",
        ),
      );
      expect(screen.getByText(warning)).toBeInTheDocument();
      finishRetry({ data: [] });
      await retry;

      getQuarantine.mockResolvedValue({ data: entries });
      await queryClient.invalidateQueries({ queryKey: ["quarantine"] });

      expect(
        await screen.findByRole("heading", { name: heading }),
      ).toBeInTheDocument();
      expect(screen.queryByText(warning)).not.toBeInTheDocument();
    });

    it("lists only the entries no container matches", async () => {
      await renderWithEntries();

      expect(screen.getByText(orphanKey)).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: `Release ${orphanKey}` }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Release web-app" }),
      ).not.toBeInTheDocument();
    });

    it("releases an entry after confirming and refreshes the counts", async () => {
      const user = userEvent.setup();
      releaseQuarantineEntry.mockResolvedValue({});
      const { queryClient } = await renderWithEntries();
      const invalidate = vi.spyOn(queryClient, "invalidateQueries");

      await releaseOrphan(user);

      await waitFor(() =>
        expect(releaseQuarantineEntry).toHaveBeenCalledWith(orphanKey),
      );
      expect(
        await screen.findByText(`Quarantine entry "${orphanKey}" released`),
      ).toBeInTheDocument();
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["quarantine"] });
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["system-status"] });
    });

    it("does not release when the confirmation is cancelled", async () => {
      const user = userEvent.setup();
      await renderWithEntries();

      await user.click(
        screen.getByRole("button", { name: `Release ${orphanKey}` }),
      );
      await user.click(screen.getByRole("button", { name: /^cancel$/i }));

      expect(releaseQuarantineEntry).not.toHaveBeenCalled();
    });

    it("shows why a release was refused and refreshes the entries", async () => {
      const user = userEvent.setup();
      const detail = "Container stack-web-2 matches this quarantine entry";
      releaseQuarantineEntry.mockRejectedValue({
        response: { status: 409, data: { detail } },
      });
      const { queryClient } = await renderWithEntries();
      const invalidate = vi.spyOn(queryClient, "invalidateQueries");

      await releaseOrphan(user);

      expect(await screen.findByText(detail)).toBeInTheDocument();
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["quarantine"] });
    });

    it.each([
      ["a network error", new Error("offline")],
      [
        "a detail that is not text",
        { response: { status: 422, data: { detail: [{ msg: "bad" }] } } },
      ],
    ])("shows a generic error for %s", async (_name, error) => {
      const user = userEvent.setup();
      releaseQuarantineEntry.mockRejectedValue(error);
      await renderWithEntries();

      await releaseOrphan(user);

      expect(
        await screen.findByText("Failed to release quarantine entry"),
      ).toBeInTheDocument();
    });
  });

  describe("container details modal", () => {
    const details = {
      full_id: "abc123full",
      name: "web-app",
      image: "nginx:latest",
      status: "running",
      exit_code: 137,
      restart_count: 2,
      recent_restart_count: 1,
      monitored: true,
      quarantined: false,
      health: { status: "healthy" },
      labels: { autoheal: "true" },
    };

    it("opens the details modal when a row is clicked", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });
      getContainerDetails.mockResolvedValue({ data: details });

      renderWithQueryClient(<ContainersPage />);
      await user.click(await screen.findByText("web-app"));

      await waitFor(() =>
        expect(getContainerDetails).toHaveBeenCalledWith("abc123"),
      );
      const dialog = await screen.findByRole("dialog", {
        name: "Container Details",
      });
      expect(within(dialog).getByText("Container Details")).toBeInTheDocument();
      expect(within(dialog).getByText("abc123full")).toBeInTheDocument();
      expect(within(dialog).getByText("Health Status")).toBeInTheDocument();
      expect(
        within(dialog).getByText(/"autoheal": "true"/),
      ).toBeInTheDocument();
      expect(
        within(dialog).getByText("Exit Code:").nextSibling,
      ).toHaveTextContent("137");
    });

    it("shows the image and restart counts in the row and the details", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [{ ...containers[0], restart_count: 7 }],
      });
      getContainerDetails.mockResolvedValue({
        data: { ...details, restart_count: 8, recent_restart_count: 4 },
      });

      renderWithQueryClient(<ContainersPage />);
      expect(await screen.findByText("nginx:latest")).toBeInTheDocument();
      expect(screen.getByRole("cell", { name: "7" })).toBeInTheDocument();
      await user.click(screen.getByText("web-app"));

      const dialog = await screen.findByRole("dialog");
      const value = (label) => within(dialog).getByText(label).nextSibling;
      expect(value("Image:")).toHaveTextContent("nginx:latest");
      expect(value("Restart Count:")).toHaveTextContent("8");
      expect(value("Recent Restarts:")).toHaveTextContent("4");
    });

    it("omits the health section when the container has no health data", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });
      getContainerDetails.mockResolvedValue({
        data: { ...details, health: null, monitored: false, quarantined: true },
      });

      renderWithQueryClient(<ContainersPage />);
      await user.click(await screen.findByText("web-app"));

      const dialog = await screen.findByRole("dialog");
      expect(
        within(dialog).queryByText("Health Status"),
      ).not.toBeInTheDocument();
      expect(
        within(dialog).getByText("Monitored:").nextSibling,
      ).toHaveTextContent("No");
      expect(
        within(dialog).getByText("Quarantined:").nextSibling,
      ).toHaveTextContent("Yes");
    });

    it("shows an error alert when details fail to load", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });
      getContainerDetails.mockRejectedValue(new Error("nope"));

      renderWithQueryClient(<ContainersPage />);
      await user.click(await screen.findByText("web-app"));

      expect(
        await screen.findByText(/failed to load container details/i),
      ).toBeInTheDocument();
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    it("closes the details modal", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });
      getContainerDetails.mockResolvedValue({ data: details });

      renderWithQueryClient(<ContainersPage />);
      await user.click(await screen.findByText("web-app"));
      const dialog = await screen.findByRole("dialog");

      await user.click(within(dialog).getByRole("button", { name: /close/i }));

      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
    });

    it.each([
      [0, "0"],
      [null, "N/A"],
      [undefined, "N/A"],
    ])("shows exit code %s as %s", async (exitCode, expected) => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({ data: containers });
      getContainerDetails.mockResolvedValue({
        data: { ...details, exit_code: exitCode },
      });

      renderWithQueryClient(<ContainersPage />);
      await user.click(await screen.findByText("web-app"));

      const dialog = await screen.findByRole("dialog", {
        name: "Container Details",
      });
      expect(
        within(dialog).getByText("Exit Code:").nextSibling,
      ).toHaveTextContent(expected);
    });
  });

  describe("alert dismissal", () => {
    const restartWebApp = async (user) => {
      getContainers.mockResolvedValue({ data: containers });
      restartContainer.mockResolvedValue({});
      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");
      await user.click(screen.getByRole("button", { name: "Restart web-app" }));
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));
      await screen.findByText(/container "web-app" restarted/i);
    };

    afterEach(() => {
      vi.useRealTimers();
    });

    it("closes the alert when its close button is clicked", async () => {
      const user = userEvent.setup();
      await restartWebApp(user);

      await user.click(screen.getByRole("button", { name: /close alert/i }));

      expect(
        screen.queryByText(/container "web-app" restarted/i),
      ).not.toBeInTheDocument();
    });

    it("auto-dismisses the alert after 7 seconds", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      await restartWebApp(user);

      act(() => {
        vi.advanceTimersByTime(7001);
      });

      await waitFor(() =>
        expect(
          screen.queryByText(/container "web-app" restarted/i),
        ).not.toBeInTheDocument(),
      );
    });
  });

  describe("pending actions", () => {
    let resolve;
    const pendingRequest = () => new Promise((done) => (resolve = done));

    it.each(["Enable Auto-Heal", "Disable Auto-Heal"])(
      "disables both selection buttons while %s is in flight",
      async (name) => {
        const user = userEvent.setup();
        getContainers.mockResolvedValue({ data: containers });
        updateContainerSelection.mockImplementation(pendingRequest);

        renderWithQueryClient(<ContainersPage />);
        await user.click(await screen.findByLabelText("Select web-app"));
        await user.click(screen.getByRole("button", { name }));

        const enable = screen.getByRole("button", {
          name: /enable auto-heal/i,
        });
        const disable = screen.getByRole("button", {
          name: /disable auto-heal/i,
        });
        expect(enable).toBeDisabled();
        expect(disable).toBeDisabled();
        await user.click(screen.getByRole("button", { name }));
        expect(updateContainerSelection).toHaveBeenCalledTimes(1);

        await act(async () => resolve({}));
        expect(await screen.findByRole("alert")).toBeInTheDocument();
      },
    );

    it.each([
      ["Restart web-app", restartContainer],
      ["Unquarantine web-app", unquarantineContainer],
    ])("disables the %s button while in flight", async (name, request) => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [{ ...containers[0], quarantined: true }],
      });
      request.mockImplementation(pendingRequest);

      renderWithQueryClient(<ContainersPage />);
      const button = await screen.findByRole("button", { name });
      await user.click(button);
      // Opening the confirmation is not pending yet
      expect(request).not.toHaveBeenCalled();
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));

      expect(button).toBeDisabled();
      await user.click(button);
      expect(request).toHaveBeenCalledTimes(1);

      await act(async () => resolve({}));
      expect(button).toBeEnabled();
    });
  });

  describe("sorting", () => {
    const header = (name) => screen.getByRole("columnheader", { name });
    const rowNames = () =>
      screen
        .getAllByRole("row")
        .slice(1)
        .map((row) => within(row).getAllByRole("cell")[1].textContent);

    it("sorts containers by name A-Z by default", async () => {
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "c", name: "web-app" },
          { ...containers[0], id: "a", name: "api" },
          { ...containers[0], id: "b", name: "db" },
        ],
      });

      renderWithQueryClient(<ContainersPage />);

      await screen.findByText("web-app");
      expect(rowNames()).toEqual(["api", "db", "web-app"]);
      expect(header("Name")).toHaveAttribute("aria-sort", "ascending");
      expect(header("Name").querySelector("i")).toHaveClass("bi-caret-up-fill");
    });

    it("toggles sort direction when the active heading is clicked", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "a", name: "api" },
          { ...containers[0], id: "b", name: "db" },
          { ...containers[0], id: "c", name: "web-app" },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("api");

      const name = screen.getByRole("button", { name: "Name" });
      await user.click(name);
      expect(rowNames()).toEqual(["web-app", "db", "api"]);
      expect(header("Name")).toHaveAttribute("aria-sort", "descending");
      expect(header("Name").querySelector("i")).toHaveClass(
        "bi-caret-down-fill",
      );

      await user.click(name);
      expect(rowNames()).toEqual(["api", "db", "web-app"]);
      expect(header("Name")).toHaveAttribute("aria-sort", "ascending");
      expect(header("Name").querySelector("i")).toHaveClass("bi-caret-up-fill");
    });

    it("sorts by a new column ascending and replaces the previous sort", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "c3", name: "alpha" },
          { ...containers[0], id: "A1", name: "beta" },
          { ...containers[0], id: "b2", name: "gamma" },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("alpha");

      await user.click(screen.getByRole("button", { name: "Name" }));
      expect(rowNames()).toEqual(["gamma", "beta", "alpha"]);

      await user.click(screen.getByRole("button", { name: "ID" }));
      expect(rowNames()).toEqual(["beta", "gamma", "alpha"]);
      expect(header("ID")).toHaveAttribute("aria-sort", "ascending");
      expect(header("Name")).toHaveAttribute("aria-sort", "none");
      expect(header("Name").querySelector("i")).toBeNull();
    });

    it("sorts text columns case-insensitively", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "a", name: "one", image: "redis:7" },
          { ...containers[0], id: "b", name: "two", image: "Alpine:3" },
          { ...containers[0], id: "c", name: "three", image: "nginx:latest" },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("one");

      await user.click(screen.getByRole("button", { name: "Image" }));

      expect(rowNames()).toEqual(["two", "three", "one"]);
      expect(header("Image")).toHaveAttribute("aria-sort", "ascending");
    });

    it("sorts the Status column alphabetically", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "a", name: "running-one", status: "running" },
          { ...containers[0], id: "b", name: "exited-one", status: "exited" },
          { ...containers[0], id: "c", name: "created-one", status: "created" },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("running-one");

      await user.click(screen.getByRole("button", { name: "Status" }));

      expect(rowNames()).toEqual(["created-one", "exited-one", "running-one"]);
      expect(header("Status")).toHaveAttribute("aria-sort", "ascending");
    });

    it("sorts Health alphabetically and keeps missing health last", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "a", name: "no-health", health: null },
          {
            ...containers[0],
            id: "b",
            name: "unhealthy-one",
            health: { status: "unhealthy" },
          },
          {
            ...containers[0],
            id: "c",
            name: "healthy-one",
            health: { status: "healthy" },
          },
          {
            ...containers[0],
            id: "d",
            name: "starting-one",
            health: { status: "starting" },
          },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("no-health");

      const health = screen.getByRole("button", { name: "Health" });
      await user.click(health);
      expect(rowNames()).toEqual([
        "healthy-one",
        "starting-one",
        "unhealthy-one",
        "no-health",
      ]);
      expect(header("Health")).toHaveAttribute("aria-sort", "ascending");

      await user.click(health);
      expect(rowNames()).toEqual([
        "unhealthy-one",
        "starting-one",
        "healthy-one",
        "no-health",
      ]);
      expect(header("Health")).toHaveAttribute("aria-sort", "descending");
    });

    it("sorts Kuma Status by its effective status code", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          {
            ...containers[0],
            id: "a",
            name: "container-unknown",
            uptime_kuma_status: null,
            uptime_kuma_monitor_name: "mon",
          },
          {
            ...containers[0],
            id: "b",
            name: "container-up",
            uptime_kuma_status: 1,
            uptime_kuma_monitor_name: "mon",
          },
          {
            ...containers[0],
            id: "c",
            name: "container-not-mapped",
            uptime_kuma_status: null,
            uptime_kuma_monitor_name: null,
          },
          {
            ...containers[0],
            id: "d",
            name: "container-down",
            uptime_kuma_status: 0,
            uptime_kuma_monitor_name: "mon",
          },
          {
            ...containers[0],
            id: "e",
            name: "container-disabled",
            uptime_kuma_status: 5,
            uptime_kuma_monitor_name: "mon",
          },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("container-unknown");

      await user.click(screen.getByRole("button", { name: "Kuma Status" }));

      expect(rowNames()).toEqual([
        "container-down",
        "container-up",
        "container-not-mapped",
        "container-disabled",
        "container-unknown",
      ]);
      expect(header("Kuma Status")).toHaveAttribute("aria-sort", "ascending");
    });

    it("sorts Monitored with unmonitored containers first when ascending", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          {
            ...containers[0],
            id: "a",
            name: "monitored-one",
            monitored: true,
          },
          {
            ...containers[0],
            id: "b",
            name: "unmonitored-one",
            monitored: false,
          },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("monitored-one");

      const monitored = screen.getByRole("button", { name: "Monitored" });
      await user.click(monitored);
      expect(rowNames()).toEqual(["unmonitored-one", "monitored-one"]);
      expect(header("Monitored")).toHaveAttribute("aria-sort", "ascending");

      await user.click(monitored);
      expect(rowNames()).toEqual(["monitored-one", "unmonitored-one"]);
    });

    it("sorts Restarts numerically and keeps missing counts last", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "a", name: "ten", restart_count: 10 },
          { ...containers[0], id: "b", name: "missing", restart_count: null },
          { ...containers[0], id: "c", name: "two", restart_count: 2 },
          { ...containers[0], id: "d", name: "one", restart_count: 1 },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("ten");

      const restarts = screen.getByRole("button", { name: "Restarts" });
      await user.click(restarts);
      expect(rowNames()).toEqual(["one", "two", "ten", "missing"]);
      expect(header("Restarts")).toHaveAttribute("aria-sort", "ascending");

      await user.click(restarts);
      expect(rowNames()).toEqual(["ten", "two", "one", "missing"]);
      expect(header("Restarts")).toHaveAttribute("aria-sort", "descending");
    });

    it("breaks ties on Name A-Z in both directions, including identical names", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "a", name: "zeta", status: "running" },
          { ...containers[0], id: "b", name: "Alpha", status: "running" },
          { ...containers[0], id: "c", name: "alpha", status: "running" },
          { ...containers[0], id: "d", name: "mid", status: "exited" },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("zeta");

      const status = screen.getByRole("button", { name: "Status" });
      await user.click(status);
      expect(rowNames()).toEqual(["mid", "Alpha", "alpha", "zeta"]);

      await user.click(status);
      expect(rowNames()).toEqual(["Alpha", "alpha", "zeta", "mid"]);
    });

    it("orders containers with a missing value by Name A-Z, last in both directions", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "a", name: "zulu", restart_count: null },
          { ...containers[0], id: "b", name: "five", restart_count: 5 },
          { ...containers[0], id: "c", name: "bravo", restart_count: null },
        ],
      });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("zulu");

      const restarts = screen.getByRole("button", { name: "Restarts" });
      await user.click(restarts);
      expect(rowNames()).toEqual(["five", "bravo", "zulu"]);

      await user.click(restarts);
      expect(rowNames()).toEqual(["five", "bravo", "zulu"]);
    });

    it("keeps only the selection and Actions columns non-sortable", async () => {
      getContainers.mockResolvedValue({ data: containers });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      const headers = screen.getAllByRole("columnheader");
      const [selection] = headers;
      expect(selection).not.toHaveAttribute("aria-sort");
      expect(within(selection).queryByRole("button")).not.toBeInTheDocument();

      const actions = header("Actions");
      expect(actions).not.toHaveAttribute("aria-sort");
      expect(within(actions).queryByRole("button")).not.toBeInTheDocument();

      const sortableHeaders = headers.filter((th) =>
        within(th).queryByRole("button"),
      );
      expect(sortableHeaders).toHaveLength(8);
    });

    it("keeps the sort when the list updates through polling", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        getContainers
          .mockResolvedValueOnce({
            data: [
              { ...containers[0], id: "a", name: "alpha" },
              { ...containers[0], id: "b", name: "beta" },
            ],
          })
          .mockResolvedValue({
            data: [
              { ...containers[0], id: "a", name: "alpha" },
              { ...containers[0], id: "c", name: "gamma" },
              { ...containers[0], id: "b", name: "beta" },
            ],
          });

        renderWithQueryClient(<ContainersPage />);
        await screen.findByText("alpha");

        await user.click(screen.getByRole("button", { name: "Name" }));
        expect(rowNames()).toEqual(["beta", "alpha"]);

        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });

        expect(rowNames()).toEqual(["gamma", "beta", "alpha"]);
        expect(header("Name")).toHaveAttribute("aria-sort", "descending");
      } finally {
        vi.useRealTimers();
      }
    });

    it("keeps the sort when the list is refreshed manually", async () => {
      const user = userEvent.setup();
      getContainers
        .mockResolvedValueOnce({
          data: [
            { ...containers[0], id: "a", name: "alpha" },
            { ...containers[0], id: "b", name: "beta" },
          ],
        })
        .mockResolvedValue({
          data: [
            { ...containers[0], id: "a", name: "alpha" },
            { ...containers[0], id: "c", name: "gamma" },
            { ...containers[0], id: "b", name: "beta" },
          ],
        });

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("alpha");

      await user.click(screen.getByRole("button", { name: "Name" }));
      await user.click(screen.getByRole("button", { name: /refresh/i }));

      await screen.findByText("gamma");
      expect(rowNames()).toEqual(["gamma", "beta", "alpha"]);
      expect(header("Name")).toHaveAttribute("aria-sort", "descending");
    });

    it("keeps selection and row actions on the right container after sorting", async () => {
      const user = userEvent.setup();
      getContainers.mockResolvedValue({
        data: [
          { ...containers[0], id: "abc123", name: "web-app" },
          { ...containers[0], id: "def456", name: "db" },
        ],
      });
      updateContainerSelection.mockResolvedValue({});
      restartContainer.mockResolvedValue({});

      renderWithQueryClient(<ContainersPage />);
      await screen.findByText("web-app");

      // Sorting desc puts web-app first; selection still targets its id.
      await user.click(screen.getByRole("button", { name: "Name" }));
      expect(rowNames()).toEqual(["web-app", "db"]);

      await user.click(
        screen.getByRole("checkbox", { name: "Select web-app" }),
      );
      await user.click(
        screen.getByRole("button", { name: /enable auto-heal/i }),
      );
      await waitFor(() =>
        expect(updateContainerSelection).toHaveBeenCalledWith(["abc123"], true),
      );

      // Row actions stay with their row after sorting.
      await user.click(
        within(screen.getAllByRole("row")[2]).getByRole("button", {
          name: "Restart db",
        }),
      );
      await user.click(screen.getByRole("button", { name: /^confirm$/i }));
      await waitFor(() =>
        expect(restartContainer).toHaveBeenCalledWith("def456"),
      );
    });
  });
});
